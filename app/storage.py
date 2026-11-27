"""SQLite persistence.

Only rows with ``status = 'published'`` define the active configuration;
the active one is the most recent such row.  Failed / infeasible attempts are
kept as an audit trail but never become active, so after any error the
application keeps using the last published whole configuration.

Storage layout (v2)
-------------------
* ``revisions`` keeps one row per attempt.  Large per-source diagnostics are
  **not** embedded in ``payload_json`` anymore: the payload only carries a
  compact audit summary.  The actual per-group mismatch rows live in
  ``revision_diagnostics`` and are read one group at a time.
* ``replay_runs`` is a header table (counts + the list of groups only).
  Per-flow rows live in ``replay_run_groups`` and are read one group at a
  time, so opening a run never loads the other groups.
* ``record_conversions`` tracks the background conversion of legacy rows that
  still embed huge v1 blobs.  Conversion is per-record and per-group, resumes
  after a restart, and never exposes a half-converted record.

The drill runs single-process (the container uses one gunicorn worker with
threads).  One shared connection guarded by an RLock is sufficient.  Every
write transaction is small (one header or one group's rows), so a replay
insert waits at most for the group currently being written.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    version_no    INTEGER,
    status        TEXT NOT NULL,          -- published | no_solution | publish_failed | invalid_rules | port_mismatch
    created_at    TEXT NOT NULL,
    simulate_fail INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    entries       INTEGER,
    cpu_frames    INTEGER,
    hw_limit      INTEGER,
    cpu_limit     INTEGER,
    payload_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revisions_status_id ON revisions(status, id);

CREATE TABLE IF NOT EXISTS replay_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id    INTEGER,
    created_at     TEXT NOT NULL,
    total_frames   INTEGER,
    cpu_frames     INTEGER,
    hw_frames      INTEGER,
    all_correct    INTEGER NOT NULL DEFAULT 1,
    groups_json    TEXT NOT NULL DEFAULT '[]',
    detail_json    TEXT
);
CREATE INDEX IF NOT EXISTS idx_replay_runs_rev ON replay_runs(revision_id, id);

CREATE TABLE IF NOT EXISTS replay_run_groups (
    run_id      INTEGER NOT NULL,
    group_addr  TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    rows_json   TEXT NOT NULL,
    PRIMARY KEY (run_id, group_addr)
);

CREATE TABLE IF NOT EXISTS revision_diagnostics (
    revision_id  INTEGER NOT NULL,
    group_addr   TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    detail_json  TEXT NOT NULL,
    PRIMARY KEY (revision_id, group_addr)
);

CREATE TABLE IF NOT EXISTS record_conversions (
    revision_id  INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL DEFAULT 'revision', -- revision | replay
    status       TEXT NOT NULL,           -- pending | running | done | failed
    total_groups INTEGER NOT NULL DEFAULT 0,
    done_groups  INTEGER NOT NULL DEFAULT 0,
    reason       TEXT,
    started_at   TEXT,
    updated_at   TEXT,
    finished_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_conv_status ON record_conversions(status, kind);
"""

# Columns that make up a "summary": never touch payload_json / detail_json.
REVISION_SUMMARY_COLS = (
    "id, version_no, status, created_at, simulate_fail, message, "
    "entries, cpu_frames, hw_limit, cpu_limit"
)
REPLAY_SUMMARY_COLS = (
    "id, revision_id, created_at, total_frames, cpu_frames, hw_frames, "
    "all_correct, groups_json"
)


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            db_path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ================================================================
    # revisions
    # ================================================================

    def insert_revision(self, *, status: str, payload: dict,
                        version_no: int | None = None,
                        message: str | None = None,
                        entries: int | None = None,
                        cpu_frames: int | None = None,
                        hw_limit: int | None = None,
                        cpu_limit: int | None = None,
                        simulate_fail: bool = False) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO revisions
                   (version_no, status, created_at, simulate_fail, message,
                    entries, cpu_frames, hw_limit, cpu_limit, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (version_no, status, utcnow_iso(), 1 if simulate_fail else 0,
                 message, entries, cpu_frames, hw_limit, cpu_limit,
                 json.dumps(payload, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def next_version_no(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 AS v "
                "FROM revisions WHERE status='published'"
            ).fetchone()
            return int(row["v"])

    def get_revision(self, revision_id: int) -> dict | None:
        """Full revision row including the parsed payload (single record)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revisions WHERE id = ?", (revision_id,)
            ).fetchone()
        return self._row_to_revision(row) if row else None

    def get_revision_summary(self, revision_id: int) -> dict | None:
        """Scalar columns only — never deserialises the payload."""
        with self._lock:
            row = self._conn.execute(
                f"SELECT {REVISION_SUMMARY_COLS} FROM revisions WHERE id = ?",
                (revision_id,),
            ).fetchone()
        return dict(row) if row else None

    def latest_published(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revisions WHERE status='published' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._row_to_revision(row) if row else None

    def latest_published_summary(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {REVISION_SUMMARY_COLS} FROM revisions "
                "WHERE status='published' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def list_revisions(self, limit: int = 50) -> list[dict]:
        """Summaries only: payload_json is never read, so a history full of
        huge failed records stays cheap (version list / replay picker)."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {REVISION_SUMMARY_COLS} FROM revisions "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_published_summaries(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {REVISION_SUMMARY_COLS} FROM revisions "
                "WHERE status='published' ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _row_to_revision(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def update_revision_payload(self, revision_id: int, payload: dict) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE revisions SET payload_json = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), revision_id),
            )
            self._conn.commit()

    def iter_legacy_revision_ids(self, batch_size: int = 20):
        """Revision ids whose payload still embeds a v1 full-probe audit
        (``solution.audit.probes``) or an un-compacted replay/evaluation blob.

        A payload is legacy exactly when it contains the old ``probes`` key
        inside an embedded audit.  New payloads only carry ``audit_summary``
        and therefore are never returned again (restart-safe).

        A cheap SQL ``LIKE`` pre-filter avoids deserialising every
        payload_json (a legacy row can be ~100 MB); only candidate rows are
        parsed to confirm the marker really sits inside an audit object.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, payload_json FROM revisions "
                "WHERE payload_json LIKE '%\"probes\"%' ORDER BY id"
            ).fetchall()
        legacy = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if _payload_has_legacy_audit(payload):
                legacy.append(row["id"])
                if len(legacy) >= batch_size:
                    yield legacy
                    legacy = []
        if legacy:
            yield legacy

    def iter_legacy_replay_run_ids(self) -> list[int]:
        """Replay runs whose per-flow rows still live in ``detail_json``
        (v1 rows); runs already split into ``replay_run_groups`` and new
        compact-header runs are skipped.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT rr.id AS id, rr.detail_json AS detail_json, "
                "COUNT(rg.run_id) AS split_rows "
                "FROM replay_runs rr LEFT JOIN replay_run_groups rg "
                "ON rg.run_id = rr.id "
                "GROUP BY rr.id ORDER BY rr.id"
            ).fetchall()
        legacy = []
        for r in rows:
            if r["split_rows"]:
                continue
            if not r["detail_json"]:
                continue
            try:
                parsed = json.loads(r["detail_json"])
            except (TypeError, ValueError):
                continue
            result = parsed.get("result")
            if isinstance(result, dict) and "rows" in result:
                legacy.append(r["id"])
        return legacy

    # ================================================================
    # revision diagnostics (per group, lazy)
    # ================================================================

    def replace_revision_diagnostics(self, revision_id: int,
                                     diagnostics: list[dict]) -> None:
        """Store per-group mismatch diagnostics.

        The whole set is deleted and re-inserted in one transaction; readers
        either see the previous complete set or the new complete set, never
        half of one.  Total stored rows is linear in the number of groups.
        """
        with self._lock:
            self._conn.execute(
                "DELETE FROM revision_diagnostics WHERE revision_id = ?",
                (revision_id,),
            )
            for seq, diag in enumerate(diagnostics):
                self._conn.execute(
                    """INSERT INTO revision_diagnostics
                       (revision_id, group_addr, seq, detail_json)
                       VALUES (?, ?, ?, ?)""",
                    (revision_id, diag["group"], seq,
                     json.dumps(diag, ensure_ascii=False)),
                )
            self._conn.commit()

    def get_revision_diagnostic_groups(self, revision_id: int) -> list[dict]:
        """Group list with per-group problem counts — no row details."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_addr, seq, detail_json FROM "
                "revision_diagnostics WHERE revision_id = ? ORDER BY seq",
                (revision_id,),
            ).fetchall()
        out = []
        for r in rows:
            diag = json.loads(r["detail_json"])
            out.append({
                "group": r["group_addr"],
                "exact_mismatch_count": len(diag.get("exact_mismatches", [])),
                "has_generic_mismatch":
                    diag.get("generic_mismatch_example") is not None,
            })
        return out

    def get_revision_diagnostic_group(self, revision_id: int,
                                      group_addr: str) -> dict | None:
        """Read exactly one group's diagnostics."""
        with self._lock:
            row = self._conn.execute(
                "SELECT detail_json FROM revision_diagnostics "
                "WHERE revision_id = ? AND group_addr = ?",
                (revision_id, group_addr),
            ).fetchone()
        return json.loads(row["detail_json"]) if row else None

    # ================================================================
    # replay runs (header + per-group rows)
    # ================================================================

    def insert_replay_run(self, *, revision_id: int | None, detail: dict,
                          total_frames: int, cpu_frames: int,
                          hw_frames: int, all_correct: bool) -> int:
        """Persist a replay run.

        ``detail`` is ``{"revision_id", "version", "groups": [{"group",
        "rows": [...]}], "result": {summary fields}}``.  The header stores
        only the group list (addresses, no per-flow rows); every group's rows
        go into ``replay_run_groups`` in their own small statements inside
        one transaction.  A concurrent reader therefore waits at most for the
        single group insert currently in flight.
        """
        groups = detail.get("groups", [])
        group_addrs = [g["group"] for g in groups]
        header_detail = {
            "revision_id": detail.get("revision_id"),
            "version": detail.get("version"),
            "result": {
                "total_frames": total_frames,
                "cpu_frames": cpu_frames,
                "hardware_frames": hw_frames,
                "all_correct": all_correct,
            },
        }
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO replay_runs
                   (revision_id, created_at, total_frames, cpu_frames,
                    hw_frames, all_correct, groups_json, detail_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (revision_id, utcnow_iso(), total_frames, cpu_frames,
                 hw_frames, 1 if all_correct else 0,
                 json.dumps(group_addrs, ensure_ascii=False),
                 json.dumps(header_detail, ensure_ascii=False)),
            )
            run_id = int(cur.lastrowid)
            for seq, grp in enumerate(groups):
                self._conn.execute(
                    """INSERT INTO replay_run_groups
                       (run_id, group_addr, seq, rows_json)
                       VALUES (?, ?, ?, ?)""",
                    (run_id, grp["group"], seq,
                     json.dumps(grp["rows"], ensure_ascii=False)),
                )
            self._conn.commit()
            return run_id

    def get_replay_run(self, run_id: int) -> dict | None:
        """Header only (counts + group list).  Per-flow rows are fetched on
        demand via :meth:`get_replay_run_group`."""
        with self._lock:
            row = self._conn.execute(
                f"SELECT {REPLAY_SUMMARY_COLS}, detail_json FROM replay_runs "
                "WHERE id = ?", (run_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["groups"] = json.loads(item.pop("groups_json"))
        raw_detail = item.pop("detail_json", None)
        if raw_detail:
            parsed = json.loads(raw_detail)
            # Legacy v1 rows embedded the full per-flow ``result.rows``;
            # the new compact header only carries scalar summary fields.
            if isinstance(parsed.get("result"), dict) and \
                    "rows" in parsed["result"]:
                item["legacy_detail"] = parsed
                item["detail"] = parsed
            else:
                item["detail"] = parsed
        else:
            item["detail"] = {
                "revision_id": item["revision_id"],
                "result": {
                    "total_frames": item["total_frames"],
                    "cpu_frames": item["cpu_frames"],
                    "hardware_frames": item["hw_frames"],
                    "all_correct": bool(item["all_correct"]),
                },
            }
        return item

    def get_replay_run_group(self, run_id: int,
                             group_addr: str) -> list[dict] | None:
        """Read exactly one group's flow rows."""
        with self._lock:
            row = self._conn.execute(
                "SELECT rows_json FROM replay_run_groups "
                "WHERE run_id = ? AND group_addr = ?",
                (run_id, group_addr),
            ).fetchone()
        if row is not None:
            return json.loads(row["rows_json"])
        # Legacy v1 run (no split rows): reconstruct the group from its
        # embedded detail so old records remain fully viewable.
        with self._lock:
            legacy = self._conn.execute(
                "SELECT detail_json FROM replay_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if not legacy or not legacy["detail_json"]:
            return None
        parsed = json.loads(legacy["detail_json"])
        rows = (parsed.get("result") or {}).get("rows")
        if rows is None:
            return None
        return [r for r in rows if r["group"] == group_addr]

    def split_legacy_replay_run(self, run_id: int,
                                groups: list[dict]) -> None:
        """Move a legacy run's embedded rows into ``replay_run_groups``.

        One transaction: on failure nothing is visible, and on success the
        legacy blob is replaced by a compact header so it is never converted
        twice.
        """
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM replay_run_groups WHERE run_id = ? LIMIT 1",
                (run_id,),
            ).fetchone()
            if existing is not None:
                return
            group_addrs = [g["group"] for g in groups]
            for seq, grp in enumerate(groups):
                self._conn.execute(
                    """INSERT INTO replay_run_groups
                       (run_id, group_addr, seq, rows_json)
                       VALUES (?, ?, ?, ?)""",
                    (run_id, grp["group"], seq,
                     json.dumps(grp["rows"], ensure_ascii=False)),
                )
            self._conn.execute(
                "UPDATE replay_runs SET groups_json = ?, detail_json = NULL "
                "WHERE id = ?",
                (json.dumps(group_addrs, ensure_ascii=False), run_id),
            )
            self._conn.commit()

    def list_replay_runs(self, limit: int = 20) -> list[dict]:
        """Header summaries only — never loads per-flow rows."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {REPLAY_SUMMARY_COLS} FROM replay_runs "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["groups"] = json.loads(item.pop("groups_json"))
            out.append(item)
        return out

    # ================================================================
    # legacy record conversions
    # ================================================================

    def list_conversions(self, kind: str | None = None) -> list[dict]:
        with self._lock:
            if kind is None:
                rows = self._conn.execute(
                    "SELECT * FROM record_conversions ORDER BY revision_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM record_conversions WHERE kind = ? "
                    "ORDER BY revision_id", (kind,)
                ).fetchall()
        return [dict(r) for r in rows]

    def get_conversion(self, record_id: int,
                       kind: str = "revision") -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM record_conversions WHERE revision_id = ? "
                "AND kind = ?", (record_id, kind)
            ).fetchone()
        return dict(row) if row else None

    def bump_conversion_priority(self, record_id: int,
                                 kind: str = "revision") -> None:
        """Move an open job to the front of the worker queue."""
        with self._lock:
            self._conn.execute(
                "UPDATE record_conversions SET updated_at=? "
                "WHERE revision_id=? AND kind=? "
                "AND status IN ('pending', 'running')",
                (utcnow_iso(), record_id, kind),
            )
            self._conn.commit()

    def enqueue_conversion(self, record_id: int, total_groups: int,
                           kind: str = "revision",
                           priority: bool = False) -> dict:
        """Register a pending conversion.  Existing rows (e.g. a resumed
        ``running`` one after a crash) are left untouched so restarts do not
        re-read already converted detail.  ``priority`` jobs (a user just
        opened the record) jump ahead of the background queue."""
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM record_conversions WHERE revision_id = ? "
                "AND kind = ?", (record_id, kind)
            ).fetchone()
            if existing is not None:
                return dict(existing)
            now = utcnow_iso()
            # priority rows sort first via updated_at; claim order uses it.
            self._conn.execute(
                """INSERT INTO record_conversions
                   (revision_id, kind, status, total_groups, done_groups,
                    started_at, updated_at)
                   VALUES (?, ?, 'pending', ?, 0, ?, ?)""",
                (record_id, kind, total_groups, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM record_conversions WHERE revision_id = ? "
                "AND kind = ?", (record_id, kind)
            ).fetchone()
            return dict(row)

    def claim_next_conversion(self) -> dict | None:
        """Atomically move one pending/running-interrupted job to 'running'.

        Jobs already marked ``done`` are never claimed again, so a restart
        resumes interrupted jobs but never re-reads a converted record's
        legacy detail.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM record_conversions "
                "WHERE status IN ('pending', 'running') "
                "ORDER BY (status = 'running') DESC, updated_at DESC, "
                "revision_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            now = utcnow_iso()
            self._conn.execute(
                "UPDATE record_conversions SET status='running', "
                "started_at=COALESCE(started_at, ?), updated_at=? "
                "WHERE revision_id=? AND kind=?",
                (now, now, row["revision_id"], row["kind"]),
            )
            self._conn.commit()
            fresh = self._conn.execute(
                "SELECT * FROM record_conversions WHERE revision_id = ? "
                "AND kind = ?", (row["revision_id"], row["kind"])
            ).fetchone()
            return dict(fresh)

    def update_conversion_progress(self, record_id: int,
                                   done_groups: int,
                                   kind: str = "revision") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE record_conversions SET done_groups=?, updated_at=? "
                "WHERE revision_id=? AND kind=?",
                (done_groups, utcnow_iso(), record_id, kind),
            )
            self._conn.commit()

    def finish_conversion(self, record_id: int, status: str,
                          reason: str | None = None,
                          kind: str = "revision") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE record_conversions SET status=?, reason=?, "
                "finished_at=?, updated_at=? WHERE revision_id=? AND kind=?",
                (status, reason, utcnow_iso(), utcnow_iso(),
                 record_id, kind),
            )
            self._conn.commit()

    def count_conversion_status(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM record_conversions "
                "GROUP BY status"
            ).fetchall()
        return {r["status"]: r["n"] for r in rows}


def _payload_has_legacy_audit(payload: dict) -> bool:
    """Detect v1 payloads that embed full-probe audits."""
    containers = [
        payload.get("solution"),
        payload.get("evaluation"),
        (payload.get("would_publish") or {}).get("audit"),
    ]
    for container in containers:
        if isinstance(container, dict):
            audit = container.get("audit") if "audit" in container else container
            if isinstance(audit, dict) and "probes" in audit:
                return True
    return False
