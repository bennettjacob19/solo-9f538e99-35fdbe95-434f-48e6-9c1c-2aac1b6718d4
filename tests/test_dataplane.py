import unittest

from app.dataplane import (audit_all_sources, audit_mismatch_diagnostics,
                           forward_frame, make_indexes, simulate_replay)


LISTENING = [
    {"source": None, "group": "239.1.1.1", "ports": ["1", "2"]},
    {"source": "10.0.0.1", "group": "239.1.1.1", "ports": ["3"]},
    {"source": None, "group": "239.2.2.2", "ports": ["1", "2", "3"]},
]


class DataPlaneTest(unittest.TestCase):
    def test_sg_priority_over_star_hardware(self):
        rules = [
            {"source": None, "group": "239.1.1.1", "action": "ports", "ports": ["1", "2"]},
            {"source": "10.0.0.1", "group": "239.1.1.1", "action": "ports", "ports": ["3"]},
        ]
        l_idx, h_idx = make_indexes(LISTENING, rules)

        r1 = forward_frame(l_idx, h_idx, "10.0.0.1", "239.1.1.1")
        self.assertEqual(r1["via"], "hardware")
        self.assertEqual(r1["hw_match"], "S,G")
        self.assertEqual(r1["actual_ports"], ["3"])
        self.assertTrue(r1["correct"])

        r2 = forward_frame(l_idx, h_idx, "10.0.0.9", "239.1.1.1")
        self.assertEqual(r2["via"], "hardware")
        self.assertEqual(r2["hw_match"], "*,G")
        self.assertEqual(r2["actual_ports"], ["1", "2"])
        self.assertTrue(r2["correct"])

    def test_miss_goes_cpu_and_matches_listening(self):
        l_idx, h_idx = make_indexes(LISTENING, [])
        r = forward_frame(l_idx, h_idx, "10.0.0.9", "239.1.1.1")
        self.assertEqual(r["via"], "cpu")
        self.assertEqual(r["cpu_reason"], "miss")
        self.assertEqual(r["actual_ports"], ["1", "2"])
        self.assertTrue(r["correct"])

    def test_three_port_group_forced_cpu(self):
        l_idx, h_idx = make_indexes(LISTENING, [])
        r = forward_frame(l_idx, h_idx, "172.16.0.10", "239.2.2.2")
        self.assertEqual(r["via"], "cpu")
        self.assertEqual(r["actual_ports"], ["1", "2", "3"])
        self.assertEqual(r["required_ports"], ["1", "2", "3"])
        self.assertTrue(r["correct"])

    def test_hw_cpu_action_uses_listening_table(self):
        rules = [
            {"source": "10.0.0.1", "group": "239.1.1.1", "action": "cpu", "ports": []},
        ]
        l_idx, h_idx = make_indexes(LISTENING, rules)
        r = forward_frame(l_idx, h_idx, "10.0.0.1", "239.1.1.1")
        self.assertEqual(r["via"], "cpu")
        self.assertEqual(r["cpu_reason"], "hw_action")
        self.assertEqual(r["actual_ports"], ["3"])
        self.assertTrue(r["correct"])

    def test_wrong_hardware_ports_flagged(self):
        rules = [
            {"source": None, "group": "239.1.1.1", "action": "ports", "ports": ["9"]},
        ]
        l_idx, h_idx = make_indexes(LISTENING, rules)
        # Generic source gets wrong hardware egress.
        r = forward_frame(l_idx, h_idx, "8.8.8.8", "239.1.1.1")
        self.assertEqual(r["via"], "hardware")
        self.assertEqual(r["actual_ports"], ["9"])
        self.assertFalse(r["correct"])

    def test_unknown_group_cpu_drops_with_empty_ports(self):
        l_idx, h_idx = make_indexes(LISTENING, [])
        r = forward_frame(l_idx, h_idx, "8.8.4.4", "239.9.9.9")
        self.assertEqual(r["via"], "cpu")
        self.assertEqual(r["actual_ports"], [])
        self.assertEqual(r["required_ports"], [])
        self.assertTrue(r["correct"])

    def test_replay_cpu_total_is_frame_weighted(self):
        flows = [
            {"source": "10.0.0.9", "group": "239.1.1.1", "frames": 100},  # cpu, no rules
            {"source": "1.1.1.1", "group": "239.2.2.2", "frames": 7},      # cpu
        ]
        out = simulate_replay(LISTENING, [], flows)
        self.assertEqual(out["total_frames"], 107)
        self.assertEqual(out["cpu_frames"], 107)
        self.assertEqual(out["hardware_frames"], 0)
        self.assertTrue(out["all_correct"])

        rules = [
            {"source": None, "group": "239.1.1.1", "action": "ports", "ports": ["1", "2"]},
        ]
        out = simulate_replay(LISTENING, rules, flows)
        self.assertEqual(out["cpu_frames"], 7)
        self.assertEqual(out["hardware_frames"], 100)

    def test_audit_catches_bad_star_for_generic_source(self):
        bad_rules = [
            {"source": None, "group": "239.1.1.1", "action": "ports", "ports": ["1"]},
        ]
        audit = audit_all_sources(LISTENING, bad_rules)
        self.assertFalse(audit["all_correct"])
        self.assertGreater(audit["problem_count"], 0)
        # One generic probe per group; the bad (*,G) rule hits the generic
        # class of group 239.1.1.1.
        g1 = next(g for g in audit["groups"] if g["group"] == "239.1.1.1")
        self.assertFalse(g1["generic"]["correct"])
        self.assertEqual(g1["generic"]["actual_ports"], ["1"])
        self.assertEqual(g1["generic"]["required_ports"], ["1", "2"])

    def test_audit_accepts_correct_config(self):
        rules = [
            {"source": None, "group": "239.1.1.1", "action": "ports", "ports": ["1", "2"]},
            {"source": "10.0.0.1", "group": "239.1.1.1", "action": "ports", "ports": ["3"]},
        ]
        audit = audit_all_sources(
            LISTENING, rules, extra_sources=[("10.0.0.77", "239.1.1.1")])
        self.assertTrue(audit["all_correct"], audit["groups"])

    def test_audit_probe_count_is_linear_in_keys_and_groups(self):
        # 500 groups, each with one (*,G) listening entry and one exact
        # (S,G) listening entry -> exact keys 500, generic probes 500.
        listening = []
        rules = []
        for i in range(500):
            g = f"239.{i // 256}.{i % 256}.1"
            listening.append({"source": None, "group": g, "ports": ["1"]})
            listening.append(
                {"source": f"10.0.{i // 256}.{i % 256}", "group": g,
                 "ports": ["2"]})
            # Correct rules mirroring the listening table.
            rules.append({"source": None, "group": g,
                          "action": "ports", "ports": ["1"]})
            rules.append({"source": f"10.0.{i // 256}.{i % 256}",
                          "group": g, "action": "ports", "ports": ["2"]})
        audit = audit_all_sources(listening, rules)
        self.assertTrue(audit["all_correct"])
        self.assertEqual(audit["generic_probe_count"], 500)
        # One exact probe per (S,G) key, not per group x all sources.
        self.assertEqual(audit["exact_probe_count"], 500)
        self.assertEqual(audit["probe_count"], 1000)

    def test_audit_does_not_multiply_sources_across_groups(self):
        # An exact source of group A must not be probed against group B.
        listening = [
            {"source": None, "group": "239.1.1.1", "ports": ["1"]},
            {"source": "10.0.0.1", "group": "239.1.1.1", "ports": ["2"]},
            {"source": None, "group": "239.2.2.2", "ports": ["3"]},
        ]
        audit = audit_all_sources(listening, [])
        g_b = next(g for g in audit["groups"] if g["group"] == "239.2.2.2")
        self.assertEqual([p["source"] for p in g_b["exact"]], [])
        # Group B only gets its single generic probe.
        self.assertEqual(audit["exact_probe_count"], 1)
        self.assertEqual(audit["generic_probe_count"], 2)

    def test_audit_checks_unreplayed_exact_rule_source(self):
        # The exact hardware source is never in the replay traffic, but the
        # audit must still catch its wrong ports.
        listening = [
            {"source": None, "group": "239.1.1.1", "ports": ["1", "2"]},
            {"source": "10.0.0.1", "group": "239.1.1.1", "ports": ["3"]},
        ]
        bad_rules = [
            {"source": "10.0.0.1", "group": "239.1.1.1",
             "action": "ports", "ports": ["9"]},
        ]
        audit = audit_all_sources(
            listening, bad_rules,
            extra_sources=[("172.16.0.9", "239.1.1.1")])
        self.assertFalse(audit["all_correct"])
        g = audit["groups"][0]
        bad_exact = [p for p in g["exact"] if not p["correct"]]
        self.assertEqual([p["source"] for p in bad_exact], ["10.0.0.1"])
        self.assertEqual(bad_exact[0]["actual_ports"], ["9"])
        self.assertEqual(bad_exact[0]["required_ports"], ["3"])

    def test_mismatch_diagnostics_lists_all_exact_one_generic_example(self):
        listening = [
            {"source": None, "group": "239.1.1.1", "ports": ["1"]},
            {"source": "10.0.0.1", "group": "239.1.1.1", "ports": ["2"]},
            {"source": "10.0.0.2", "group": "239.1.1.1", "ports": ["3"]},
        ]
        # Every egress is wrong: both exact sources and the generic class.
        bad_rules = [
            {"source": None, "group": "239.1.1.1",
             "action": "ports", "ports": ["9"]},
            {"source": "10.0.0.1", "group": "239.1.1.1",
             "action": "ports", "ports": ["8"]},
            {"source": "10.0.0.2", "group": "239.1.1.1",
             "action": "ports", "ports": ["7"]},
        ]
        audit = audit_all_sources(listening, bad_rules)
        diagnostics = audit_mismatch_diagnostics(audit)
        self.assertEqual(len(diagnostics), 1)
        diag = diagnostics[0]
        # ALL mismatching exact sources retained.
        self.assertEqual(
            sorted(d["source"] for d in diag["exact_mismatches"]),
            ["10.0.0.1", "10.0.0.2"])
        # Generic class: exactly one example, with both port sets.
        self.assertIsNotNone(diag["generic_mismatch_example"])
        ex = diag["generic_mismatch_example"]
        self.assertEqual(ex["actual_ports"], ["9"])
        self.assertEqual(ex["required_ports"], ["1"])


if __name__ == "__main__":
    unittest.main()
