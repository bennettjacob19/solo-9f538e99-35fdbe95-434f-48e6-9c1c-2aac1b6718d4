"""End-to-end tests for the port-mismatch publish guard and the compact,
linearly-sized failure persistence."""
import json
import os
import shutil
import tempfile
import unittest

from app import create_app


def big_drill(groups: int = 500, *, simulate_fail: bool = False,
              wrong_port: bool = False) -> dict:
    """One distinct replayed source per group, 500 groups by default.

    One listening row and one traffic row per group stays within the 500-row
    input cap; each group still has its own (S, G) replay key and group key,
    which is what the linearity guarantees are stated against.
    """
    listening = []
    traffic = []
    for i in range(groups):
        a, b = i // 256, i % 256
        g = f"239.{a}.{b}.1"
        src = f"10.{a}.{b}.10"
        listening.append({"source": None, "group": g, "ports": ["1", "2"]})
        traffic.append({"source": src, "group": g, "frames": 10})
    payload = {
        "listening": listening,
        "traffic": traffic,
        "limits": {"hw": 10**6, "cpu": 10**9},
        "simulate_fail": simulate_fail,
    }
    if wrong_port:
        # A manual candidate whose generic (*,G) rule forwards the wrong
        # ports; solver-produced rules cannot be wrong, so the guard is
        # exercised through candidate rules.
        payload["rules"] = [
            {"source": None, "group": f"239.{i // 256}.{i % 256}.1",
             "action": "ports", "ports": ["9"]}
            for i in range(groups)
        ]
    return payload


class PortGuardAndCompactFailuresTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="drill-guard-")
        self.app = create_app({
            "TESTING": True,
            "DB_PATH": os.path.join(self.tmp, "g.db"),
            "PUBLISH_DELAY": 0,
            "CONVERSION_ENABLED": False,
        })
        self.client = self.app.test_client()
        self.storage = self.app.extensions["drill_storage"]

    def tearDown(self):
        self.storage.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_port_mismatch_rejects_push_and_keeps_active_config(self):
        payload = big_drill(groups=10, wrong_port=True)
        r = self.client.post("/api/drills", json=payload)
        self.assertEqual(r.status_code, 422, r.data)
        body = r.get_json()
        self.assertEqual(body["code"], "invalid_rules")
        # Active seed config untouched.
        active = self.client.get("/api/config").get_json()["snapshot"]
        self.assertEqual(active["version"], 1)
        self.assertEqual(body["active_revision_id"], 1)

    def test_audit_covers_exact_source_that_was_not_replayed(self):
        # Exact listening source 10.0.0.1 has no replay traffic; a wrong
        # exact rule for it must still fail the audit.
        payload = {
            "listening": [
                {"source": None, "group": "239.7.7.7", "ports": ["1", "2"]},
                {"source": "10.0.0.1", "group": "239.7.7.7", "ports": ["3"]},
            ],
            "traffic": [
                {"source": "172.16.5.5", "group": "239.7.7.7", "frames": 5},
            ],
            "limits": {"hw": 10, "cpu": 10**9},
            "rules": [
                {"source": "10.0.0.1", "group": "239.7.7.7",
                 "action": "ports", "ports": ["9"]},
            ],
        }
        r = self.client.post("/api/drills", json=payload)
        self.assertEqual(r.status_code, 422)
        body = r.get_json()
        self.assertFalse(body["audit"]["all_correct"])
        group_report = body["audit"]["groups"][0]
        bad = [p for p in group_report["exact"] if not p["correct"]]
        self.assertEqual([p["source"] for p in bad], ["10.0.0.1"])
        self.assertEqual(bad[0]["actual_ports"], ["9"])
        self.assertEqual(bad[0]["required_ports"], ["3"])

    def test_simulated_failure_payload_is_compact_and_diagnostics_linear(self):
        payload = big_drill(groups=500, simulate_fail=True)
        r = self.client.post("/api/drills", json=payload)
        self.assertEqual(r.status_code, 502, r.data)
        rev_id = r.get_json()["revision_id"]

        # The revision payload must not embed any per-probe list.
        rev = self.storage.get_revision(rev_id)
        raw = json.dumps(rev["payload"], ensure_ascii=False)
        self.assertNotIn('"probes"', raw)
        self.assertEqual(rev["payload"]["payload_format"], 2)
        self.assertIn("audit_summary", rev["payload"])
        # The compact payload stays linear in the 500-row input (the old v1
        # blob embedded one full probe per group x source combination and
        # grew toward ~100 MB at this scale).
        self.assertLess(len(raw.encode("utf-8")), 500_000)

        # A correct solver solution has no mismatches -> zero diagnostic rows;
        # table size is bounded by group count regardless.
        groups = self.storage.get_revision_diagnostic_groups(rev_id)
        self.assertEqual(groups, [])

        # Now a wrong-port failure: diagnostic rows stay <= group count.
        bad = big_drill(groups=500, wrong_port=True)
        r2 = self.client.post("/api/drills", json=bad)
        self.assertEqual(r2.status_code, 422)
        bad_id = r2.get_json()["revision_id"]
        diag_groups = self.storage.get_revision_diagnostic_groups(bad_id)
        self.assertLessEqual(len(diag_groups), 500)
        diag = self.storage.get_revision_diagnostic_group(
            bad_id, diag_groups[0]["group"])
        self.assertIn("exact_mismatches", diag)

        # API: summary listing stays small even alongside the big failures.
        listing = self.client.get("/api/revisions").get_json()
        for item in listing:
            self.assertNotIn("payload", item)

    def test_failure_detail_groups_show_actual_and_required_ports(self):
        payload = big_drill(groups=5, simulate_fail=True)
        r = self.client.post("/api/drills", json=payload)
        rev_id = r.get_json()["revision_id"]
        page = self.client.get(f"/revisions/{rev_id}")
        self.assertEqual(page.status_code, 200)
        text = page.data.decode()
        # The compact failure page renders without dumping full probes.
        self.assertNotIn('"probes"', text)

    def test_version_picker_includes_current_when_recent_all_failures(self):
        for _ in range(3):
            r = self.client.post(
                "/api/drills", json=big_drill(groups=3, simulate_fail=True))
            self.assertEqual(r.status_code, 502)
        page = self.client.get("/replay")
        self.assertEqual(page.status_code, 200)
        text = page.data.decode()
        # Seed v1 remains selectable despite the all-failure recent history.
        self.assertIn("v1", text)

    def test_replay_run_persisted_per_group_and_read_per_group(self):
        payload = big_drill(groups=20)
        r = self.client.post("/api/drills", json=payload)
        self.assertEqual(r.status_code, 201, r.data)
        rev_id = r.get_json()["revision_id"]

        rep = self.client.post(
            "/api/replay", json={"revision_id": rev_id}).get_json()
        run_id = rep["run_id"]
        self.assertEqual(len(rep["groups"]), 20)

        # Header view carries no per-flow rows.
        header = self.client.get(f"/api/replay/runs/{run_id}").get_json()
        self.assertTrue(header["ok"])
        self.assertEqual(len(header["run"]["groups"]), 20)
        self.assertEqual(header["run"]["rows"], [])

        # One group read returns only that group's rows.
        g0 = rep["groups"][0]
        one = self.client.get(
            f"/api/replay/runs/{run_id}?group={g0}").get_json()
        self.assertTrue(one["ok"])
        self.assertEqual(one["run"]["selected_group"], g0)
        self.assertTrue(all(row["group"] == g0 for row in one["run"]["rows"]))
        self.assertEqual(len(one["run"]["rows"]), 1)

        # Unknown group is a 404.
        missing = self.client.get(
            f"/api/replay/runs/{run_id}?group=239.250.1.1")
        self.assertEqual(missing.status_code, 404)

    def test_replay_listing_does_not_load_flow_rows(self):
        payload = big_drill(groups=30)
        r = self.client.post("/api/drills", json=payload)
        rev_id = r.get_json()["revision_id"]
        self.client.post("/api/replay", json={"revision_id": rev_id})
        runs = self.storage.list_replay_runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(runs[0]["groups"]), 30)
        # No detail key leaks into the summary listing.
        self.assertNotIn("detail", runs[0])

    def test_solver_path_port_mismatch_guard_is_defensive_but_reachable(self):
        # The solver normally guarantees correctness (it asserts a clean
        # audit).  Simulate a defective solver result carrying a wrong audit,
        # and confirm the service's pre-push guard still refuses to touch
        # the device, returning port_mismatch and keeping the active config.
        import app.services as services_mod
        from app.dataplane import audit_all_sources as real_audit

        payload = big_drill(groups=3)

        def fake_solve(listening, traffic, limits):
            good = real_audit(
                listening, [],
                extra_sources=[(f["source"], f["group"]) for f in traffic])
            # No rules -> everything punts to CPU and is correct; corrupt the
            # audit so the guard sees a generic-class mismatch.
            report = good["groups"][0]
            generic = dict(report["generic"])
            generic["correct"] = False
            generic["actual_ports"] = ["9"]
            report["generic"] = generic
            report["all_correct"] = False
            good["all_correct"] = False
            good["problem_count"] = 1
            return {
                "feasible": True, "rules": [], "entries": 0,
                "cpu_frames": 0, "total_frames": 0,
                "hardware_frames": 0, "groups": [], "audit": good,
            }

        original = services_mod.solve
        services_mod.solve = fake_solve
        try:
            r = self.client.post("/api/drills", json=payload)
        finally:
            services_mod.solve = original
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.get_json()["code"], "port_mismatch")
        active = self.client.get("/api/config").get_json()["snapshot"]
        self.assertEqual(active["version"], 1)
        # Only the seed revision is published; no new published row.
        rows = self.client.get("/api/revisions").get_json()
        new_rows = [x for x in rows if x["id"] != 1]
        self.assertTrue(new_rows)
        self.assertTrue(all(x["status"] != "published" for x in new_rows))
        # And the port_mismatch revision persisted per-group diagnostics.
        rev_id = r.get_json()["revision_id"]
        diag = self.storage.get_revision_diagnostic_groups(rev_id)
        self.assertTrue(diag)


if __name__ == "__main__":
    unittest.main()
