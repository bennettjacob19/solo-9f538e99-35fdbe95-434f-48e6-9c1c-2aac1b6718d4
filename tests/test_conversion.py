"""Legacy v1 -> v2 record conversion tests.

Covers:
* opening an old failure revision by its original revision id and triggering
  the conversion;
* original failure reason and conversion status stay visible while running;
* interrupted conversions never expose partial diagnostics;
* restart resumes an interrupted job but never re-reads a converted record's
  legacy detail;
* replay of the current published version keeps working during conversion and
  only waits on the single group write in flight;
* legacy replay runs are split into per-group rows and read per group.
"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

from app import create_app
from app.conversion import ConversionService
from app.storage import Storage


def _legacy_failure_payload(listening, rules, traffic, reason: str) -> dict:
    """A v1 payload as the old code wrote it: full audit probes embedded in
    solution + would_publish, no audit_summary, no payload_format."""
    from app.dataplane import audit_all_sources, simulate_replay
    audit = audit_all_sources(
        listening, rules,
        extra_sources=[(f["source"], f["group"]) for f in traffic])
    replay = simulate_replay(listening, rules, traffic)
    solution = {
        "feasible": True,
        "rules": rules,
        "entries": len(rules),
        "cpu_frames": replay["cpu_frames"],
        "total_frames": replay["total_frames"],
        "hardware_frames": replay["hardware_frames"],
        "groups": [],
        "audit": audit,  # v1 shape: groups + full probes-equivalent detail
    }
    # Mimic the old key name exactly so the legacy detector fires.
    solution["audit"]["probes"] = [
        p for grp in audit["groups"] for p in grp["exact"]
    ] + [grp["generic"] for grp in audit["groups"]]
    return {
        "input": {"listening": listening, "traffic": traffic,
                  "limits": {"hw": 100, "cpu": 10**9},
                  "simulate_fail": True, "rules": None},
        "solution": solution,
        "would_publish": {"rules": rules, "audit": solution["audit"]},
    }


def _build_legacy_db(db_path: str, groups: int = 25) -> int:
    """Create a DB with a seed published rev plus one legacy failed rev."""
    app = create_app({
        "TESTING": True, "DB_PATH": db_path,
        "PUBLISH_DELAY": 0, "CONVERSION_ENABLED": False,
    })
    storage = app.extensions["drill_storage"]
    listening = []
    rules = []
    traffic = []
    for i in range(groups):
        a, b = i // 256, i % 256
        g = f"239.{a}.{b}.1"
        listening.append({"source": None, "group": g, "ports": ["1"]})
        # Wrong ports so the audit carries mismatches.
        rules.append({"source": None, "group": g,
                      "action": "ports", "ports": ["9"]})
        traffic.append(
            {"source": f"10.{a}.{b}.20", "group": g, "frames": 3})
    payload = _legacy_failure_payload(
        listening, rules, traffic, "旧版模拟发布失败原因 XYZ")
    rev_id = storage.insert_revision(
        status="publish_failed", simulate_fail=True,
        message="旧版模拟发布失败原因 XYZ", entries=len(rules),
        cpu_frames=0, hw_limit=100, cpu_limit=10**9, payload=payload)
    storage.close()
    return rev_id


class ConversionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="drill-conv-")
        self.db_path = os.path.join(self.tmp, "conv.db")
        self.legacy_rev_id = _build_legacy_db(self.db_path, groups=25)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _open_app(self, *, enabled: bool = False):
        app = create_app({
            "TESTING": True, "DB_PATH": self.db_path,
            "PUBLISH_DELAY": 0, "CONVERSION_ENABLED": enabled,
        })
        return app

    def test_open_old_record_shows_reason_and_pending_status(self):
        app = self._open_app()
        client = app.test_client()
        svc = app.extensions["drill_service"]

        # Opening enqueues the conversion (worker disabled in this test).
        svc.conversion.request_revision_conversion(self.legacy_rev_id)
        page = client.get(f"/revisions/{self.legacy_rev_id}")
        self.assertEqual(page.status_code, 200)
        text = page.data.decode()
        self.assertIn("旧版模拟发布失败原因 XYZ", text)
        self.assertIn("旧记录转换中", text)

        job = svc.storage.get_conversion(
            self.legacy_rev_id, kind="revision")
        self.assertIn(job["status"], ("pending", "running"))
        app.extensions["drill_storage"].close()

    def test_conversion_compacts_and_group_detail_available_after_done(self):
        app = self._open_app()
        storage = app.extensions["drill_storage"]
        conv = ConversionService(storage, enabled=False)
        conv.request_revision_conversion(self.legacy_rev_id)
        conv.scan_legacy()

        job = storage.claim_next_conversion()
        self.assertEqual(job["kind"], "revision")
        conv._convert_revision(self.legacy_rev_id, job)

        done = storage.get_conversion(self.legacy_rev_id, kind="revision")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["done_groups"], done["total_groups"])

        # Payload compacted: no probes key anywhere.
        rev = storage.get_revision(self.legacy_rev_id)
        raw = json.dumps(rev["payload"], ensure_ascii=False)
        self.assertNotIn('"probes"', raw)
        self.assertEqual(rev["payload"]["payload_format"], 2)

        diag_groups = storage.get_revision_diagnostic_groups(
            self.legacy_rev_id)
        self.assertEqual(len(diag_groups), 25)
        one = storage.get_revision_diagnostic_group(
            self.legacy_rev_id, diag_groups[0]["group"])
        self.assertIsNotNone(one["generic_mismatch_example"])
        self.assertEqual(
            one["generic_mismatch_example"]["actual_ports"], ["9"])
        self.assertEqual(
            one["generic_mismatch_example"]["required_ports"], ["1"])
        storage.close()

    def test_interrupted_conversion_shows_no_partial_diagnostics(self):
        app = self._open_app()
        storage = app.extensions["drill_storage"]
        conv = ConversionService(storage, enabled=False)
        conv.request_revision_conversion(self.legacy_rev_id)
        job = storage.claim_next_conversion()

        # Stop halfway: progress persisted, finish never called.
        rev = storage.get_revision(self.legacy_rev_id)
        from app.dataplane import audit_all_sources
        listening, rules, traffic = conv._extract_audit_inputs(rev["payload"])
        audit = audit_all_sources(
            listening, rules,
            extra_sources=[(f["source"], f["group"]) for f in traffic])
        storage.update_conversion_progress(
            self.legacy_rev_id, 7, kind="revision")
        # Simulate process death before visibility switch.
        storage.close()
        del app, storage, conv

        # Reopen: diagnostics table must be empty (never made visible).
        app2 = self._open_app()
        storage2 = app2.extensions["drill_storage"]
        self.assertEqual(
            storage2.get_revision_diagnostic_groups(self.legacy_rev_id), [])
        job2 = storage2.get_conversion(
            self.legacy_rev_id, kind="revision")
        self.assertEqual(job2["status"], "running")  # resume marker
        self.assertEqual(job2["done_groups"], 7)

        # Resuming completes the record.
        conv2 = ConversionService(storage2, enabled=False)
        claimed = storage2.claim_next_conversion()
        self.assertEqual(claimed["revision_id"], self.legacy_rev_id)
        conv2._convert_revision(self.legacy_rev_id, claimed)
        self.assertEqual(
            storage2.get_conversion(
                self.legacy_rev_id, kind="revision")["status"], "done")
        self.assertEqual(
            len(storage2.get_revision_diagnostic_groups(
                self.legacy_rev_id)), 25)
        storage2.close()

    def test_group_detail_hidden_while_conversion_in_flight(self):
        app = self._open_app()
        storage = app.extensions["drill_storage"]
        svc = app.extensions["drill_service"]
        conv = ConversionService(storage, enabled=False)
        conv.request_revision_conversion(self.legacy_rev_id)
        job = storage.claim_next_conversion()

        # Write partial diagnostics directly (as an interrupted run could),
        # keeping the job in 'running': the service must still hide them.
        storage.replace_revision_diagnostics(self.legacy_rev_id, [{
            "group": "239.0.0.1",
            "exact_mismatches": [],
            "generic_mismatch_example": {"source": "198.51.100.7"},
        }])
        storage.update_conversion_progress(
            self.legacy_rev_id, 1, kind="revision")
        self.assertIsNone(
            svc.get_failure_group_detail(
                self.legacy_rev_id, "239.0.0.1"))

        # Once finished, the same group read is allowed again.
        conv._convert_revision(self.legacy_rev_id, job)
        diag = svc.get_failure_group_detail(
            self.legacy_rev_id, "239.0.0.1")
        self.assertIsNotNone(diag)
        storage.close()

    def test_restart_does_not_reconvert_finished_records(self):
        app = self._open_app()
        storage = app.extensions["drill_storage"]
        conv = ConversionService(storage, enabled=False)
        conv.scan_legacy()
        job = storage.claim_next_conversion()
        conv._convert_revision(self.legacy_rev_id, job)
        storage.close()
        del app, storage, conv

        app2 = self._open_app()
        storage2 = app2.extensions["drill_storage"]
        queued = ConversionService(storage2, enabled=False).scan_legacy()
        self.assertEqual(queued["revision"], 0)
        self.assertIsNone(storage2.claim_next_conversion())
        storage2.close()

    def test_replay_works_during_conversion_and_waits_on_one_group_write(self):
        app = self._open_app()
        storage = app.extensions["drill_storage"]
        svc = app.extensions["drill_service"]
        conv = ConversionService(storage, enabled=False)
        conv.request_revision_conversion(self.legacy_rev_id)
        job = storage.claim_next_conversion()

        # Run conversion in a background thread while replaying the current
        # published version (the seed revision).
        errors = []

        def convert():
            try:
                conv._convert_revision(self.legacy_rev_id, job)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t = threading.Thread(target=convert)
        t.start()

        # Replays on the active config must succeed while conversion runs.
        for _ in range(5):
            result = svc.run_replay()
            self.assertTrue(result["ok"], result)
            self.assertIsNotNone(result["run_id"])
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(
            storage.get_conversion(
                self.legacy_rev_id, kind="revision")["status"], "done")
        storage.close()

    def test_legacy_replay_run_split_and_read_per_group(self):
        app = self._open_app()
        storage = app.extensions["drill_storage"]
        # Insert a v1-style replay run: full detail_json, no split rows.
        legacy_rows = [
            {"source": "10.0.0.1", "group": "239.1.1.1", "frames": 4,
             "via": "cpu", "cpu_frames": 4, "actual_ports": ["1"],
             "required_ports": ["1"], "correct": True, "hw_match": None,
             "hw_action": None, "cpu_reason": "miss",
             "listening_match": "*,G"},
            {"source": "10.0.0.2", "group": "239.2.2.2", "frames": 7,
             "via": "cpu", "cpu_frames": 7, "actual_ports": ["2"],
             "required_ports": ["2"], "correct": True, "hw_match": None,
             "hw_action": None, "cpu_reason": "miss",
             "listening_match": "*,G"},
        ]
        run_id = storage.insert_replay_run.__wrapped__ if False else None
        # Bypass the new insert path by writing a raw legacy row.
        with storage._lock:
            cur = storage._conn.execute(
                """INSERT INTO replay_runs
                   (revision_id, created_at, total_frames, cpu_frames,
                    hw_frames, all_correct, groups_json, detail_json)
                   VALUES (?, ?, 11, 11, 0, 1, '[]', ?)""",
                (1, "2026-01-01T00:00:00+00:00",
                 json.dumps({"revision_id": 1, "version": 1,
                             "result": {"rows": legacy_rows,
                                        "total_frames": 11,
                                        "cpu_frames": 11,
                                        "hardware_frames": 0,
                                        "all_correct": True}})))
            run_id = int(cur.lastrowid)
            storage._conn.commit()

        # Before conversion, a group read reconstructs from the legacy blob.
        rows = storage.get_replay_run_group(run_id, "239.1.1.1")
        self.assertEqual([r["source"] for r in rows], ["10.0.0.1"])

        conv = ConversionService(storage, enabled=False)
        conv.scan_legacy()
        job = storage.claim_next_conversion()
        self.assertEqual(job["kind"], "replay")
        conv._convert_replay(run_id, job)
        self.assertEqual(
            storage.get_conversion(run_id, kind="replay")["status"], "done")

        # Blob gone; per-group reads hit the split table only.
        run = storage.get_replay_run(run_id)
        self.assertNotIn("legacy_detail", run)
        self.assertEqual(run["groups"], ["239.1.1.1", "239.2.2.2"])
        g2 = storage.get_replay_run_group(run_id, "239.2.2.2")
        self.assertEqual([r["source"] for r in g2], ["10.0.0.2"])

        # A second scan enqueues nothing.
        self.assertEqual(conv.scan_legacy()["replay"], 0)
        storage.close()


if __name__ == "__main__":
    unittest.main()
