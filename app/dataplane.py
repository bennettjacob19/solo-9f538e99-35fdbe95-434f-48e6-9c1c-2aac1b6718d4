"""Multicast forwarding data-plane simulation.

Lookup order for both the hardware table and the snooping/listening table is
the same: exact ``(S, G)`` source-and-group match wins over ``(*, G)``
group-only match.

A hardware rule either forwards to an explicit port set (0..2 ports; an empty
set means hardware drop) or punts to the CPU.  A hardware miss also punts.
The CPU always forwards strictly according to the listening table.

Correctness criterion for one frame:

    actual_egress_ports == matched_listening_ports   (set equality)
"""
from __future__ import annotations

import ipaddress

from .netutils import sorted_ports

GENERIC_PROBE = "198.51.100.7"  # TEST-NET-2, used for the "any other source" audit


def _listening_index(listening: list[dict]):
    exact: dict[tuple[str, str], dict] = {}
    star: dict[str, dict] = {}
    for entry in listening or []:
        if entry.get("source"):
            exact[(entry["source"], entry["group"])] = entry
        else:
            star[entry["group"]] = entry
    return exact, star


def _hardware_index(rules: list[dict]):
    exact: dict[tuple[str, str], dict] = {}
    star: dict[str, dict] = {}
    for rule in rules or []:
        if rule.get("source"):
            exact[(rule["source"], rule["group"])] = rule
        else:
            star[rule["group"]] = rule
    return exact, star


def match_listening(index, source: str, group: str):
    exact, star = index
    entry = exact.get((source, group))
    if entry is not None:
        return entry, "S,G"
    entry = star.get(group)
    if entry is not None:
        return entry, "*,G"
    return None, None


def match_hardware(index, source: str, group: str):
    exact, star = index
    rule = exact.get((source, group))
    if rule is not None:
        return rule, "S,G"
    rule = star.get(group)
    if rule is not None:
        return rule, "*,G"
    return None, None


def forward_frame(listening_index, hw_index, source: str, group: str) -> dict:
    """Compute the forwarding outcome of one frame."""
    listen_entry, listen_match = match_listening(listening_index, source, group)
    required = set(listen_entry["ports"]) if listen_entry else set()

    hw_rule, hw_match = match_hardware(hw_index, source, group)

    result = {
        "source": source,
        "group": group,
        "required_ports": sorted_ports(required),
        "listening_match": listen_match,
        "actual_ports": [],
        "via": "cpu",                # "hardware" | "cpu"
        "cpu_reason": None,          # "hw_action" | "miss" | None
        "hw_match": hw_match,
        "hw_action": None,
        "correct": False,
    }

    if hw_rule is not None and hw_rule.get("action") == "ports":
        actual = set(hw_rule.get("ports") or [])
        result["via"] = "hardware"
        result["hw_action"] = "ports"
        result["actual_ports"] = sorted_ports(actual)
    else:
        if hw_rule is not None and hw_rule.get("action") == "cpu":
            result["cpu_reason"] = "hw_action"
            result["hw_action"] = "cpu"
        else:
            result["cpu_reason"] = "miss"
        # CPU forwards per listening table.
        result["actual_ports"] = sorted_ports(required)

    result["correct"] = set(result["actual_ports"]) == required
    return result


def make_indexes(listening: list[dict], rules: list[dict]):
    return _listening_index(listening), _hardware_index(rules)


def simulate_replay(listening: list[dict], rules: list[dict],
                    flows: list[dict]) -> dict:
    """Simulate every replayed flow.

    The forwarding decision is identical for every frame of one flow, so the
    CPU total is the frame-count weighted sum of punted flows.
    """
    l_idx, h_idx = make_indexes(listening, rules)
    rows: list[dict] = []
    total_frames = 0
    cpu_frames = 0
    hw_frames = 0
    all_correct = True

    for flow in flows or []:
        frame = forward_frame(l_idx, h_idx, flow["source"], flow["group"])
        n = int(flow.get("frames", 0))
        row = {**frame, "frames": n}
        row["cpu_frames"] = n if frame["via"] == "cpu" else 0
        total_frames += n
        cpu_frames += row["cpu_frames"]
        hw_frames += 0 if frame["via"] == "cpu" else n
        all_correct = all_correct and frame["correct"]
        rows.append(row)

    return {
        "rows": rows,
        "total_frames": total_frames,
        "cpu_frames": cpu_frames,
        "hardware_frames": hw_frames,
        "all_correct": all_correct,
    }


def _ip_key(ip: str) -> int:
    return int(ipaddress.IPv4Address(ip))


def _unused_source(used: set[str]) -> str:
    """Pick a source that is guaranteed not in ``used`` (so it really takes
    the generic path of the group being probed)."""
    addr = ipaddress.IPv4Address(GENERIC_PROBE)
    for _ in range(4096):
        candidate = str(addr)
        if candidate not in used:
            return candidate
        addr += 1
    # Extremely unlikely fallback.
    return "192.0.2.254"


def _probe(frame_kwargs: dict, l_idx, h_idx, kind: str) -> dict:
    res = forward_frame(l_idx, h_idx, frame_kwargs["source"],
                        frame_kwargs["group"])
    res["probe_kind"] = kind
    return res


def audit_all_sources(listening: list[dict], rules: list[dict],
                      extra_sources: list[str] | None = None) -> dict:
    """Finite, linear check of the "correct for *every* source" requirement.

    Forwarding behaviour for a frame sent to group G can only differ between
    two sources at an exact ``(S, G)`` key that exists in the listening table
    or in the hardware table.  Every other source takes one shared "generic"
    path.  It is therefore sufficient — and necessary — to probe per group G:

      * every source S with an exact ``(S, G)`` listening entry **or** an
        exact ``(S, G)`` hardware rule (a source only replayed, or only exact
        in another group, belongs to the generic class of G and is not
        probed again);
      * one generic source guaranteed not to be any exact source of G.

    Total probe count is bounded by
    ``|exact (S,G) listening keys| + |exact (S,G) rule keys| + |groups|``,
    i.e. linear in the actual source-group keys and the number of groups —
    never the old ``groups × sources`` product.

    Result shape (compact; only mismatch details are persisted)::

        {"all_correct": bool, "problem_count": int,
         "probe_count": int, "exact_probe_count": int,
         "generic_probe_count": int,
         "groups": [{"group", "exact": [frame...], "generic": frame,
                     "problem_count": int, "all_correct": bool}]}
    """
    l_idx, h_idx = make_indexes(listening, rules)
    l_exact, _l_star = l_idx
    h_exact, _h_star = h_idx

    groups = sorted(
        {g for (_s, g) in l_exact} | {g for (_s, g) in h_exact}
        | {e["group"] for e in listening or []}
        | {r["group"] for r in rules or []},
        key=_ip_key,
    )

    # Replayed (S, G) pairs: a replayed source only matters where it actually
    # has traffic.  It is probed exactly once per such group; if the pair is
    # already an exact key it is part of that group's exact probe set anyway.
    replay_pairs: set[tuple[str, str]] = set()
    if extra_sources:
        # Backwards-compatible call: audit_all_sources(listening, rules,
        # extra_sources=[...]) historically only carried sources; callers that
        # know the group pass (source, group) tuples.
        for item in extra_sources:
            if isinstance(item, tuple):
                replay_pairs.add(item)

    group_reports: list[dict] = []
    problem_count = 0
    exact_count = 0
    generic_count = 0

    for group in groups:
        exact_srcs = {s for (s, g) in l_exact if g == group}
        exact_srcs |= {s for (s, g) in h_exact if g == group}
        exact_srcs |= {s for (s, g) in replay_pairs if g == group}

        exact_probes: list[dict] = []
        for src in sorted(exact_srcs, key=_ip_key):
            res = _probe({"source": src, "group": group},
                         l_idx, h_idx, "specific")
            exact_probes.append(res)
            exact_count += 1
            if not res["correct"]:
                problem_count += 1

        generic_src = _unused_source(exact_srcs)
        generic_probe = _probe({"source": generic_src, "group": group},
                               l_idx, h_idx, "generic")
        generic_count += 1
        if not generic_probe["correct"]:
            problem_count += 1

        group_problems = sum(1 for p in exact_probes if not p["correct"])
        group_problems += 0 if generic_probe["correct"] else 1
        group_reports.append({
            "group": group,
            "exact": exact_probes,
            "generic": generic_probe,
            "problem_count": group_problems,
            "all_correct": group_problems == 0,
        })

    return {
        "all_correct": problem_count == 0,
        "problem_count": problem_count,
        "probe_count": exact_count + generic_count,
        "exact_probe_count": exact_count,
        "generic_probe_count": generic_count,
        "groups": group_reports,
    }


def audit_mismatch_diagnostics(audit: dict) -> list[dict]:
    """Persistable, linear-size failure diagnostics from an audit report.

    For each group with mismatches: *all* mismatching exact (S, G) probes are
    kept, while for the generic class ("every other source of this group") at
    most one example is kept.  Every entry carries both the actual and the
    required port sets.
    """
    diagnostics: list[dict] = []
    for report in audit.get("groups", []):
        if report.get("all_correct", True):
            continue
        bad_exact = [
            {
                "source": p["source"],
                "group": p["group"],
                "probe_kind": "specific",
                "via": p["via"],
                "hw_match": p["hw_match"],
                "listening_match": p["listening_match"],
                "actual_ports": p["actual_ports"],
                "required_ports": p["required_ports"],
            }
            for p in report["exact"] if not p["correct"]
        ]
        generic_example = None
        if not report["generic"]["correct"]:
            p = report["generic"]
            generic_example = {
                "source": p["source"],
                "group": p["group"],
                "probe_kind": "generic",
                "via": p["via"],
                "hw_match": p["hw_match"],
                "listening_match": p["listening_match"],
                "actual_ports": p["actual_ports"],
                "required_ports": p["required_ports"],
            }
        diagnostics.append({
            "group": report["group"],
            "exact_mismatches": bad_exact,
            "generic_mismatch_example": generic_example,
        })
    return diagnostics


def audit_summary(audit: dict) -> dict:
    """Small payload-friendly summary (no per-probe rows)."""
    return {
        "all_correct": audit["all_correct"],
        "problem_count": audit["problem_count"],
        "probe_count": audit["probe_count"],
        "exact_probe_count": audit["exact_probe_count"],
        "generic_probe_count": audit["generic_probe_count"],
        "groups_total": len(audit["groups"]),
        "groups_with_problems": sum(
            1 for g in audit["groups"] if not g["all_correct"]),
    }
