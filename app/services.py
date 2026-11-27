"""Application service: drill submission, publish transaction, replay.

Concurrency model
-----------------
* Publish attempts are serialized by an in-process lock; each successful
  publish is one SQLite row in one transaction.
* A replay never takes the publish lock.  It reads the latest published
  revision **once** at start and simulates the whole round from that complete
  JSON snapshot, so a version switch mid-round cannot mix old/new rules.
* Replay persistence is split into a small header plus one row per group;
  each group write is a short SQLite statement, so a concurrent replay waits
  at most for the single group insert currently in progress (including while
  the legacy-record conversion worker is writing diagnostics).
"""
from __future__ import annotations

import threading

from .dataplane import (audit_all_sources, audit_mismatch_diagnostics,
                        audit_summary, simulate_replay)
from .model import normalize_drill_payload
from .publisher import PublishError, Publisher
from .solver import solve
from .storage import Storage, utcnow_iso


class DrillService:
    def __init__(self, storage: Storage, publisher: Publisher | None = None):
        self.storage = storage
        self.publisher = publisher or Publisher()
        self.publish_lock = threading.Lock()
        self.conversion = None  # wired by the application factory

    # ---------------- active config ----------------

    def active_revision(self) -> dict | None:
        return self.storage.latest_published()

    def active_revision_summary(self) -> dict | None:
        return self.storage.latest_published_summary()

    def active_snapshot(self) -> dict | None:
        rev = self.storage.latest_published()
        return rev["payload"] if rev else None

    def snapshot_for(self, revision_id: int | None) -> tuple[dict, dict | None]:
        """Return (snapshot, revision_row) for an id or the active one."""
        if revision_id is None:
            rev = self.storage.latest_published()
        else:
            rev = self.storage.get_revision(int(revision_id))
            if rev is None or rev["status"] != "published":
                return None, None
        if rev is None:
            return None, None
        return rev["payload"], rev

    # ---------------- drill + publish ----------------

    def submit_drill(self, raw_payload: dict) -> dict:
        # ValidationError propagates to the route layer (HTTP 400).
        normalized = normalize_drill_payload(raw_payload)
        listening = normalized["listening"]
        traffic = normalized["traffic"]
        limits = normalized["limits"]
        simulate_fail = normalized["simulate_fail"]

        with self.publish_lock:
            # Optional operator-supplied candidate rules (advanced API).
            if normalized["rules"] is not None:
                candidate = self._check_manual_rules(
                    listening, traffic, limits, normalized["rules"])
                if not candidate["valid"]:
                    rev_id = self._insert_failure_revision(
                        status="invalid_rules",
                        normalized=normalized, solution=candidate.get("solution"),
                        snapshot=None, simulate_fail=simulate_fail,
                        limits=limits, rules=normalized["rules"],
                        message=candidate["message"],
                        entries=len(normalized["rules"]),
                        cpu_frames=candidate["evaluation"]["cpu_frames"],
                        audit=candidate["audit"],
                    )
                    active = self.storage.latest_published()
                    return {"ok": False, "code": "invalid_rules",
                            "revision_id": rev_id,
                            "active_revision_id": active["id"] if active else None,
                            **candidate}
                solution = {
                    "feasible": True,
                    "rules": normalized["rules"],
                    "entries": len(normalized["rules"]),
                    "cpu_frames": candidate["evaluation"]["cpu_frames"],
                    "total_frames": candidate["evaluation"]["total_frames"],
                    "hardware_frames": candidate["evaluation"]["hardware_frames"],
                    "groups": [],
                    "audit": candidate["audit"],
                    "manual": True,
                }
            else:
                solution = solve(listening, traffic, limits)

            if not solution["feasible"]:
                rev_id = self._insert_failure_revision(
                    status="no_solution",
                    normalized=normalized, solution=solution, snapshot=None,
                    simulate_fail=simulate_fail, limits=limits, rules=[],
                    message=solution["reason"],
                    entries=None,
                    cpu_frames=solution.get("min_cpu_within_hw"),
                )
                active = self.storage.latest_published()
                return {
                    "ok": False, "code": "no_solution",
                    "revision_id": rev_id,
                    "message": solution["reason"],
                    "solution": solution,
                    "active_revision_id": active["id"] if active else None,
                }

            # Port-correctness guard *before* touching the device: any
            # mismatch between actual egress ports and listening ports (for
            # exact (S,G) sources that were never replayed too, and for the
            # generic source class of every group) rejects the push.  The
            # previously published configuration stays in place.
            audit = solution.get("audit") or audit_all_sources(
                listening, solution["rules"],
                extra_sources=[(f["source"], f["group"]) for f in traffic])
            if not audit["all_correct"]:
                message = self._port_mismatch_message(audit)
                rev_id = self._insert_failure_revision(
                    status="port_mismatch",
                    normalized=normalized, solution=solution,
                    snapshot=self._would_publish_snapshot(
                        listening, traffic, limits, solution),
                    simulate_fail=simulate_fail, limits=limits,
                    rules=solution["rules"], message=message,
                    entries=solution["entries"],
                    cpu_frames=solution["cpu_frames"],
                )
                active = self.storage.latest_published()
                return {
                    "ok": False, "code": "port_mismatch",
                    "revision_id": rev_id, "message": message,
                    "solution": solution,
                    "active_revision_id": active["id"] if active else None,
                }

            snapshot = self._would_publish_snapshot(
                listening, traffic, limits, solution)

            try:
                push_info = self.publisher.push(
                    snapshot, simulate_fail=simulate_fail)
            except PublishError as exc:
                message = str(exc)
                rev_id = self._insert_failure_revision(
                    status="publish_failed",
                    normalized=normalized, solution=solution,
                    snapshot=snapshot, simulate_fail=simulate_fail,
                    limits=limits, rules=solution["rules"], message=message,
                    entries=solution["entries"],
                    cpu_frames=solution["cpu_frames"],
                )
                active = self.storage.latest_published()
                return {
                    "ok": False, "code": "publish_failed",
                    "revision_id": rev_id,
                    "message": message,
                    "solution": solution,
                    "active_revision_id": active["id"] if active else None,
                }

            version_no = self.storage.next_version_no()
            snapshot["version"] = version_no
            snapshot["publish"] = push_info
            rev_id = self.storage.insert_revision(
                status="published", version_no=version_no,
                message=f"已发布版本 v{version_no}",
                entries=solution["entries"],
                cpu_frames=solution["cpu_frames"],
                hw_limit=limits["hw"], cpu_limit=limits["cpu"],
                simulate_fail=simulate_fail,
                payload=snapshot,
            )
            return {
                "ok": True, "code": "published",
                "revision_id": rev_id, "version": version_no,
                "snapshot": snapshot,
            }

    # ---------------- failure persistence (compact, linear) ----------------

    def _would_publish_snapshot(self, listening, traffic, limits,
                                solution) -> dict:
        return {
            "published_at": utcnow_iso(),
            "listening": listening,
            "traffic": traffic,
            "limits": limits,
            "rules": solution["rules"],
            "solver": {
                "entries": solution["entries"],
                "cpu_frames": solution["cpu_frames"],
                "total_frames": solution.get("total_frames"),
                "hardware_frames": solution.get("hardware_frames"),
                "groups": solution.get("groups", []),
                "manual": solution.get("manual", False),
            },
        }

    def _insert_failure_revision(self, *, status, normalized, solution,
                                 snapshot, simulate_fail, limits, rules,
                                 message, entries, cpu_frames,
                                 audit=None) -> int:
        """Persist a failed attempt without embedding per-source probes.

        The payload keeps a constant-size ``audit_summary``; the per-group
        mismatch diagnostics (all mismatching exact sources per group, one
        generic example otherwise) go to ``revision_diagnostics`` whose row
        count is the number of affected groups — linear in the input.
        """
        if audit is None:
            audit = (solution or {}).get("audit")
        diagnostics = audit_mismatch_diagnostics(audit) if audit else []
        summary = audit_summary(audit) if audit else None
        compact_solution = self._compact_solution(solution)
        payload = {
            "input": normalized,
            "solution": compact_solution,
            "audit_summary": summary,
            "payload_format": 2,
        }
        if snapshot is not None:
            payload["would_publish"] = snapshot
        rev_id = self.storage.insert_revision(
            status=status, simulate_fail=simulate_fail, message=message,
            entries=entries, cpu_frames=cpu_frames,
            hw_limit=limits["hw"], cpu_limit=limits["cpu"],
            payload=payload,
        )
        if diagnostics:
            self.storage.replace_revision_diagnostics(rev_id, diagnostics)
        return rev_id

    @staticmethod
    def _compact_solution(solution: dict | None) -> dict | None:
        if not solution:
            return solution
        compact = dict(solution)
        audit = compact.get("audit")
        if isinstance(audit, dict):
            compact["audit"] = audit_summary(audit)
        return compact

    @staticmethod
    def _port_mismatch_message(audit: dict) -> str:
        parts = [f"下发前端口核对发现 {audit['problem_count']} 个错配探针"
                 f"（共核对 {audit['probe_count']} 个，覆盖 "
                 f"{len(audit['groups'])} 个组），已拒绝下发，"
                 f"继续使用原已发布配置。"]
        for report in audit["groups"]:
            if report["all_correct"]:
                continue
            bad = [p for p in report["exact"] if not p["correct"]]
            for p in bad:
                parts.append(
                    f"组 {p['group']} 精确源 {p['source']}：实际端口 "
                    f"{p['actual_ports'] or '∅'} ≠ 应到 "
                    f"{p['required_ports'] or '∅'}。")
            g = report["generic"]
            if not g["correct"]:
                parts.append(
                    f"组 {g['group']} 其余源（以 {g['source']} 为例）："
                    f"实际端口 {g['actual_ports'] or '∅'} ≠ 应到 "
                    f"{g['required_ports'] or '∅'}。")
        return "".join(parts)

    @staticmethod
    def _check_manual_rules(listening, traffic, limits, rules) -> dict:
        evaluation = simulate_replay(listening, rules, traffic)
        audit = audit_all_sources(
            listening, rules,
            extra_sources=[(f["source"], f["group"]) for f in traffic])
        problems = []
        if len(rules) > limits["hw"]:
            problems.append(
                f"硬件表项 {len(rules)} 条超过上限 {limits['hw']}")
        if evaluation["cpu_frames"] > limits["cpu"]:
            problems.append(
                f"回放 CPU 帧 {evaluation['cpu_frames']} 超过上限 "
                f"{limits['cpu']}")
        if not evaluation["all_correct"]:
            bad = [r for r in evaluation["rows"] if not r["correct"]]
            problems.append(
                f"{len(bad)} 条回放流的实际端口与监听端口不完全一致")
        if not audit["all_correct"]:
            problems.append(
                f"全源审计发现 {audit['problem_count']} 个错误探针"
                f"（核对 {audit['probe_count']} 个探针，覆盖 "
                f"{len(audit['groups'])} 个组；含未回放的精确源）")
        return {
            "valid": not problems,
            "message": "；".join(problems) if problems else "候选规则校验通过",
            "evaluation": evaluation,
            "audit": audit,
        }

    # ---------------- replay / trial ----------------

    def run_replay(self, revision_id: int | None = None,
                   override_flows: list[dict] | None = None) -> dict:
        snapshot, rev = self.snapshot_for(revision_id)
        if snapshot is None:
            return {"ok": False, "code": "no_published_config",
                    "message": "SQLite 中还没有已发布配置"}

        # Whole-config snapshot fixed at round start.
        flows = override_flows if override_flows is not None else snapshot.get("traffic", [])
        result = simulate_replay(
            snapshot.get("listening", []), snapshot.get("rules", []), flows)

        # Group the per-flow rows so persistence and later reads are per
        # group (one small row each).  Group order follows first appearance;
        # row content is identical to simulate_replay's output.
        grouped: dict[str, list] = {}
        group_order: list[str] = []
        for row in result["rows"]:
            g = row["group"]
            if g not in grouped:
                grouped[g] = []
                group_order.append(g)
            grouped[g].append(row)
        groups_payload = [{"group": g, "rows": grouped[g]}
                          for g in group_order]

        run_id = self.storage.insert_replay_run(
            revision_id=rev["id"], detail={
                "revision_id": rev["id"],
                "version": snapshot.get("version"),
                "groups": groups_payload,
                "result": {
                    "total_frames": result["total_frames"],
                    "cpu_frames": result["cpu_frames"],
                    "hardware_frames": result["hardware_frames"],
                    "all_correct": result["all_correct"],
                },
            },
            total_frames=result["total_frames"],
            cpu_frames=result["cpu_frames"],
            hw_frames=result["hardware_frames"],
            all_correct=result["all_correct"],
        )
        return {
            "ok": True, "run_id": run_id,
            "revision_id": rev["id"],
            "version": snapshot.get("version"),
            "hw_limit": snapshot.get("limits", {}).get("hw"),
            "cpu_limit": snapshot.get("limits", {}).get("cpu"),
            "entries": len(snapshot.get("rules", [])),
            "groups": group_order,
            **result,
        }

    def get_replay_run_view(self, run_id: int,
                            group_addr: str | None = None) -> dict | None:
        """Assemble a run view.  Only the selected group's flow rows are
        loaded; without a selection just the header and group list return."""
        run = self.storage.get_replay_run(run_id)
        if run is None:
            return None
        view = {
            "id": run["id"],
            "revision_id": run["revision_id"],
            "created_at": run["created_at"],
            "total_frames": run["total_frames"],
            "cpu_frames": run["cpu_frames"],
            "hw_frames": run["hw_frames"],
            "all_correct": bool(run["all_correct"]),
            "groups": run.get("groups", []),
            "detail": run.get("detail", {}),
            "legacy": "legacy_detail" in run,
            "selected_group": None,
            "rows": [],
        }
        if group_addr is not None:
            rows = self.storage.get_replay_run_group(run_id, group_addr)
            if rows is None:
                return None
            view["selected_group"] = group_addr
            view["rows"] = rows
        return view

    def trial_send(self, source: str, group: str,
                   revision_id: int | None = None) -> dict:
        snapshot, rev = self.snapshot_for(revision_id)
        if snapshot is None:
            return {"ok": False, "code": "no_published_config",
                    "message": "SQLite 中还没有已发布配置"}
        from .dataplane import make_indexes, forward_frame
        l_idx, h_idx = make_indexes(
            snapshot.get("listening", []), snapshot.get("rules", []))
        frame = forward_frame(l_idx, h_idx, source, group)
        return {"ok": True, "revision_id": rev["id"],
                "version": snapshot.get("version"), "frame": frame}

    def evaluate_payload(self, payload: dict) -> dict:
        """Stateless evaluation of arbitrary listening/rules/flows."""
        normalized = normalize_drill_payload(payload)
        rules = normalized["rules"]
        if rules is None:
            solution = solve(
                normalized["listening"], normalized["traffic"],
                normalized["limits"])
            if not solution["feasible"]:
                return {"ok": False, "solution": solution}
            rules = solution["rules"]
        evaluation = simulate_replay(
            normalized["listening"], rules, normalized["traffic"])
        audit = audit_all_sources(
            normalized["listening"], rules,
            extra_sources=[(f["source"], f["group"])
                           for f in normalized["traffic"]])
        within = {
            "hw": len(rules) <= normalized["limits"]["hw"],
            "cpu": evaluation["cpu_frames"] <= normalized["limits"]["cpu"],
            "correct": evaluation["all_correct"] and audit["all_correct"],
        }
        return {
            "ok": all(within.values()),
            "rules": rules,
            "evaluation": evaluation,
            "audit": audit,
            "limits": normalized["limits"],
            "within": within,
        }

    # ---------------- failure-record views ----------------

    def get_failure_record_view(self, revision_id: int) -> dict | None:
        """Summary + conversion state + per-group diagnostic index.

        The full payload of a still-legacy record is deliberately not parsed
        here: while conversion is pending/running the page shows the original
        failure reason (a scalar column) and progress only.
        """
        summary = self.storage.get_revision_summary(revision_id)
        if summary is None:
            return None
        conversion = self.storage.get_conversion(
            revision_id, kind="revision")
        groups = self.storage.get_revision_diagnostic_groups(revision_id)
        view = {
            "summary": summary,
            "conversion": conversion,
            "diagnostic_groups": groups,
            "payload": None,
        }
        # Diagnostics are only exposed once conversion finished (or for v2
        # records that never needed converting).  An interrupted conversion
        # therefore never leaks a half-written diagnostic set.
        if conversion is None or conversion["status"] == "done":
            rev = self.storage.get_revision(revision_id)
            view["payload"] = rev["payload"] if rev else None
        return view

    def get_failure_group_detail(self, revision_id: int,
                                 group_addr: str) -> dict | None:
        """Read exactly one group's mismatch diagnostics.

        Returns ``None`` while a conversion is still pending/running/failed
        so an interrupted or in-flight conversion can never expose partial
        per-group diagnostics.
        """
        conversion = self.storage.get_conversion(
            revision_id, kind="revision")
        if conversion is not None and conversion["status"] in (
                "pending", "running", "failed"):
            return None
        return self.storage.get_revision_diagnostic_group(
            revision_id, group_addr)
