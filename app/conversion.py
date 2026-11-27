"""Background conversion of legacy (v1) records into the compact v2 layout.

Two kinds of legacy records exist on an upgraded SQLite volume:

* **failed revisions** whose ``payload_json`` embeds a full
  ``audit.probes`` list (the source of the ~100 MB detail blobs);
* **replay runs** whose per-flow rows all live in ``replay_runs.detail_json``.

The conversion runs in a daemon thread:

* jobs are claimed one at a time from ``record_conversions``, so only one
  record is ever in flight and every SQLite transaction stays small;
* progress is committed per group, hence a replay insert only waits for the
  single group write currently holding the storage lock;
* diagnostics of a revision become visible only when the whole record is
  ``done`` (the service layer hides partial rows), so an interrupted
  conversion never shows half a diagnostic;
* on restart, ``done`` jobs are never claimed again and their legacy detail
  is never re-read; interrupted ``running`` jobs are resumed.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

from .dataplane import audit_all_sources, audit_mismatch_diagnostics, audit_summary
from .storage import _payload_has_legacy_audit


class ConversionService:
    def __init__(self, storage, *, enabled: bool = True,
                 idle_delay: float = 0.05):
        self.storage = storage
        self.enabled = enabled
        self.idle_delay = idle_delay
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._scan_lock = threading.Lock()

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if not self.enabled:
            return
        self.scan_legacy()
        self._thread = threading.Thread(
            target=self._run, name="record-conversion", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self.storage.claim_next_conversion()
            except sqlite3.ProgrammingError:
                # Storage closed during process/test teardown: stop quietly.
                return
            if job is None:
                # New legacy records may appear after an upgrade; re-scan
                # periodically while the process is alive.
                try:
                    self.scan_legacy()
                except sqlite3.ProgrammingError:
                    return
                self._stop.wait(self.idle_delay)
                continue
            try:
                if job["kind"] == "revision":
                    self._convert_revision(job["revision_id"], job)
                else:
                    self._convert_replay(job["revision_id"], job)
            except sqlite3.ProgrammingError:
                return
            except Exception as exc:  # pragma: no cover - defensive
                self.storage.finish_conversion(
                    job["revision_id"], "failed", reason=str(exc),
                    kind=job["kind"])

    # ---------------- discovery / enqueue ----------------

    def scan_legacy(self) -> dict:
        """Find every still-legacy record and enqueue missing jobs.

        Already converted records are excluded by the storage queries (their
        v1 markers are gone), so restarting never re-reads their old detail.
        """
        with self._scan_lock:
            queued = {"revision": 0, "replay": 0}
            for batch in self.storage.iter_legacy_revision_ids():
                for rev_id in batch:
                    existing = self.storage.get_conversion(
                        rev_id, kind="revision")
                    if existing is None:
                        groups = self._legacy_revision_groups(rev_id)
                        self.storage.enqueue_conversion(
                            rev_id, len(groups), kind="revision")
                        queued["revision"] += 1
            for run_id in self.storage.iter_legacy_replay_run_ids():
                existing = self.storage.get_conversion(
                    run_id, kind="replay")
                if existing is None:
                    groups = self._legacy_replay_groups(run_id)
                    self.storage.enqueue_conversion(
                        run_id, len(groups), kind="replay")
                    queued["replay"] += 1
            return queued

    def request_revision_conversion(self, revision_id: int) -> dict | None:
        """User opened an old failure record: enqueue (if needed) and move
        the job to the front of the queue.  Safe to call repeatedly; returns
        ``None`` for records that are not legacy (nothing to convert)."""
        existing = self.storage.get_conversion(
            revision_id, kind="revision")
        if existing is not None:
            if existing["status"] in ("pending", "running"):
                self.storage.bump_conversion_priority(
                    revision_id, kind="revision")
            return existing
        # Only enqueue when the payload really still embeds a v1 audit.
        rev = self.storage.get_revision(revision_id)
        if rev is None or not _payload_has_legacy_audit(rev["payload"]):
            return None
        groups = self._legacy_revision_groups(revision_id)
        return self.storage.enqueue_conversion(
            revision_id, len(groups), kind="revision", priority=True)

    # ---------------- revision conversion ----------------

    def _legacy_revision_groups(self, revision_id: int) -> list[str]:
        rev = self.storage.get_revision(revision_id)
        if rev is None:
            return []
        groups: set[str] = set()
        payload = rev["payload"]
        listening = ((payload.get("input") or {}).get("listening")) or []
        solution = payload.get("solution") or {}
        rules = solution.get("rules") or (
            (payload.get("would_publish") or {}).get("rules")) or []
        for e in listening:
            groups.add(e["group"])
        for r in rules:
            groups.add(r["group"])
        return sorted(groups)

    def _extract_audit_inputs(self, payload: dict):
        input_data = payload.get("input") or {}
        listening = input_data.get("listening") or []
        solution = payload.get("solution") or {}
        rules = solution.get("rules")
        if rules is None:
            rules = (payload.get("would_publish") or {}).get("rules") or []
        traffic = input_data.get("traffic") or []
        return listening, rules, traffic

    def _convert_revision(self, revision_id: int, job: dict) -> None:
        rev = self.storage.get_revision(revision_id)
        if rev is None:
            self.storage.finish_conversion(
                revision_id, "failed", reason="修订不存在", kind="revision")
            return
        payload = rev["payload"]
        listening, rules, traffic = self._extract_audit_inputs(payload)

        # Re-run the audit with the linear v2 implementation.  Exact
        # listening / rule sources are probed even when never replayed.
        audit = audit_all_sources(
            listening, rules,
            extra_sources=[(f["source"], f["group"]) for f in traffic])
        diagnostics = audit_mismatch_diagnostics(audit)
        summary = audit_summary(audit)

        # Per-group progress; diagnostics stay hidden until 'done'.
        total = max(1, len(audit["groups"]))
        for idx, _report in enumerate(audit["groups"], start=1):
            if self._stop.is_set():
                return  # leave status='running'; restart resumes the job
            self.storage.update_conversion_progress(
                revision_id, idx, kind="revision")
            if idx % 16 == 0:
                time.sleep(0)  # yield to replay/request threads

        compact = _compact_payload(payload, summary)

        # Visibility switch: diagnostics + compact payload land in one
        # transaction boundary (two short statements under one lock), so a
        # reader never sees partial per-group diagnostics.
        self.storage.replace_revision_diagnostics(revision_id, diagnostics)
        self.storage.update_revision_payload(revision_id, compact)
        self.storage.update_conversion_progress(
            revision_id, total, kind="revision")
        self.storage.finish_conversion(revision_id, "done", kind="revision")

    # ---------------- replay conversion ----------------

    def _legacy_replay_groups(self, run_id: int) -> list[str]:
        run = self.storage.get_replay_run(run_id)
        if not run or not run.get("legacy_detail"):
            return []
        rows = (run["legacy_detail"].get("result") or {}).get("rows") or []
        seen: list[str] = []
        for row in rows:
            if row["group"] not in seen:
                seen.append(row["group"])
        return seen

    def _convert_replay(self, run_id: int, job: dict) -> None:
        run = self.storage.get_replay_run(run_id)
        if not run or not run.get("legacy_detail"):
            self.storage.finish_conversion(
                run_id, "done", kind="replay")
            return
        rows = (run["legacy_detail"].get("result") or {}).get("rows") or []
        grouped: dict[str, list] = {}
        order: list[str] = []
        for row in rows:
            if row["group"] not in grouped:
                grouped[row["group"]] = []
                order.append(row["group"])
            grouped[row["group"]].append(row)

        total = max(1, len(order))
        for idx, _g in enumerate(order, start=1):
            if self._stop.is_set():
                return
            self.storage.update_conversion_progress(
                run_id, idx, kind="replay")

        groups = [{"group": g, "rows": grouped[g]} for g in order]
        # One transaction; the old blob is dropped in the same step, so the
        # run is either fully split or fully untouched.
        self.storage.split_legacy_replay_run(run_id, groups)
        self.storage.update_conversion_progress(
            run_id, total, kind="replay")
        self.storage.finish_conversion(run_id, "done", kind="replay")


def _compact_payload(payload: dict, audit_summary_data: dict) -> dict:
    """Return a v2 payload: full-probe ``audit.probes`` blobs are replaced by
    the constant-size audit summary; the input/solution structure otherwise
    stays intact (rule lists etc. are themselves bounded by the 500-row
    input limit)."""
    compact = json.loads(json.dumps(payload, ensure_ascii=False))

    def _strip(container):
        if not isinstance(container, dict):
            return
        audit = container.get("audit")
        if isinstance(audit, dict) and "probes" in audit:
            container["audit"] = dict(audit_summary_data)
        elif "probes" in container:
            container.clear()
            container.update(audit_summary_data)

    _strip(compact.get("solution"))
    _strip(compact.get("evaluation"))
    _strip(compact.get("would_publish"))
    compact["audit_summary"] = audit_summary_data
    compact["payload_format"] = 2
    return compact
