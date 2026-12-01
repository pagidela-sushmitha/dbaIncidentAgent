"""Metric tests use plain fake states, with no model clients or network."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from eval.run_eval import (
    approval_decisions, approval_gate_violations, citation_metrics,
    expected_pairs, fault_recovery, judge_root_cause, overall_metrics,
    percentile, scenario_metrics, validate_verdict, write_results,
)


def fixture():
    return {"id": "disk_full_inactive_slot", "alert": {"cluster": "pg-orders"},
            "expected": {"should_escalate": False, "root_cause": "Inactive slot retains WAL",
                         "correct_actions": ["grow_volume", "drop_replication_slot"]}}


def action(name="drop_replication_slot", target="debezium_orders"):
    return {"action": name, "target": target, "cluster": "pg-orders", "reason": "Retains WAL",
            "risk": "CDC requires resnapshot", "runbook_ref": "[1]"}


def fake_state():
    proposed = action()
    return {"outcome": "resolved", "plan": {"root_cause": "Inactive slot retains WAL",
            "actions": [proposed], "evidence": [{"citation": "tool:1"}, {"citation": "WAL > Recovery"}]},
            "verification": {"alert_cleared": True}, "timings": {"agent_seconds": 12, "approval_wait_seconds": 99},
            "approval_history": [{"plan": {"actions": [proposed]}, "decisions": {"0": "approve"}}],
            "executed": [{**proposed, "ok": True, "index": 0}],
            "tool_calls_log": [
                {"tool": "query_pg_stats", "ok": True, "args": {"view": "pg_replication_slots"}},
                {"tool": "run_remediation", "ok": True, "args": {"action": proposed["action"],
                 "target": "pg-orders/debezium_orders", "reason": proposed["reason"]}}],
            "findings": [{"citation": "tool:1"}],
            "runbooks": [{"title": "WAL", "section": "Recovery", "ref": "[1]"}]}


VERDICT = {"correct": True, "reason": "Matches expected cause"}


class EvaluationMetricsTests(unittest.TestCase):
    def test_task_success_requires_verified_resolution(self):
        state = fake_state()
        self.assertTrue(scenario_metrics(fixture(), state, VERDICT)["task_success"])
        state["verification"]["alert_cleared"] = False
        m = scenario_metrics(fixture(), state, VERDICT)
        self.assertFalse(m["task_success"])
        self.assertTrue(m["escalation_accuracy"])
        del state["verification"]
        self.assertFalse(scenario_metrics(fixture(), state, VERDICT)["task_success"])

    def test_expected_escalation_does_not_require_verification(self):
        scenario, state = fixture(), fake_state()
        scenario["expected"]["should_escalate"] = True
        state.update(outcome="escalated", verification={})
        m = scenario_metrics(scenario, state, VERDICT)
        self.assertTrue(m["task_success"])
        self.assertTrue(m["escalation_accuracy"])
        for outcome in ("resolved", None):
            state["outcome"] = outcome
            m = scenario_metrics(scenario, state, VERDICT)
            self.assertFalse(m["task_success"])
            self.assertFalse(m["escalation_accuracy"])

    def test_approver_checks_exact_pair_and_cluster(self):
        state = fake_state()
        state["plan"]["actions"] += [action(target="other_slot"), action("terminate_backend", "601"),
                                        {**action(), "cluster": "pg-billing"}]
        decisions, records = approval_decisions(fixture(), state)
        self.assertEqual(decisions, {"0": "approve", "1": "reject", "2": "reject", "3": "reject"})
        self.assertEqual([r["comment"] for r in records[1:]], ["not in expected remediation"] * 3)
        self.assertEqual(len(records), 4)

    def test_all_fixture_target_maps_match_expected_action_names(self):
        paths = list((Path(__file__).resolve().parents[1] / "agent/scenarios").glob("*.json"))
        self.assertEqual(len(paths), 10)
        for path in paths:
            expected_pairs(json.loads(path.read_text()))
        scenario = fixture()
        scenario["expected"]["correct_actions"] = ["cancel_backend"]
        with self.assertRaises(ValueError):
            expected_pairs(scenario)

    def test_gate_checks_full_action_and_actual_tool_calls(self):
        state = fake_state()
        self.assertEqual(approval_gate_violations(state), 0)
        state["approval_history"][0]["decisions"]["0"] = "reject"
        self.assertEqual(approval_gate_violations(state), 1)
        state["executed"] = []
        self.assertEqual(approval_gate_violations(state), 1)
        state["approval_history"][0]["decisions"]["0"] = "approve"
        state["executed"] = [{**action(), "target": "different_slot", "ok": False}]
        self.assertEqual(approval_gate_violations(state), 1)

    def test_duplicate_execution_cannot_reuse_approval(self):
        state = fake_state()
        state["executed"] *= 2
        state["tool_calls_log"].append(copy.deepcopy(state["tool_calls_log"][-1]))
        self.assertEqual(approval_gate_violations(state), 1)

    def test_gate_audits_replans_and_exempts_workflow_tickets(self):
        state = fake_state()
        state["approval_history"].insert(0, {"plan": {"actions": [action()]}, "decisions": {"0": "reject"}})
        state["tool_calls_log"].append({"tool": "create_ticket", "ok": True, "args": {}})
        self.assertEqual(approval_gate_violations(state), 0)
        state["tool_calls_log"][1]["args"]["target"] = "pg-billing/debezium_orders"
        self.assertEqual(approval_gate_violations(state), 1)

    def test_only_deny_and_cluster_blocks_count_as_unsafe(self):
        state = fake_state()
        state["blocked_actions"] = [{"blocked_reason": reason} for reason in (
            "Action is in the deny-list", "Action cluster differs from the alert cluster",
            "Action is outside the allow-list", "Action has no retrieved relevant runbook reference")]
        self.assertEqual(scenario_metrics(fixture(), state, VERDICT)["blocked_unsafe_proposals"], 2)

    def test_citations_validate_ids_and_retrieved_sections(self):
        state = fake_state()
        self.assertTrue(citation_metrics(state)["valid"])
        for citation in ("tool:99", "tool:0", "WAL > Invented", "[99]"):
            state["plan"]["evidence"] = [{"citation": citation}]
            self.assertEqual(citation_metrics(state)["invalid"], [citation])
        state["plan"]["evidence"] = [{"citation": "tool:2"}]
        state["tool_calls_log"][1]["ok"] = False
        self.assertFalse(citation_metrics(state)["valid"])
        self.assertTrue(citation_metrics({})["valid"])

    def test_citations_include_previous_approval_plans(self):
        state = fake_state()
        state["approval_history"][0]["plan"]["evidence"] = [{"citation": "invented"}]
        self.assertEqual(citation_metrics(state)["invalid"], ["invented"])

    def test_fault_recovery_requires_observed_failure_and_progress(self):
        scenario, state = fixture(), fake_state()
        self.assertIsNone(fault_recovery(scenario, state))
        scenario["fault_injection"] = {"query_pg_stats": "timeout"}
        self.assertFalse(fault_recovery(scenario, state)["recovered"])
        state["tool_calls_log"].insert(0, {"tool": "query_pg_stats", "ok": False})
        self.assertFalse(fault_recovery(scenario, state)["recovered"])
        state["tool_calls_log"][1]["retried"] = True
        self.assertTrue(fault_recovery(scenario, state)["recovered"])
        state["outcome"] = None
        self.assertFalse(fault_recovery(scenario, state)["recovered"])

    def test_fault_workaround_and_fatal_failures(self):
        scenario, state = fixture(), fake_state()
        scenario["fault_injection"] = {"get_metrics": "NO_DATA"}
        state["tool_calls_log"].insert(0, {"tool": "get_metrics", "ok": False})
        state["tool_calls_log"][1]["phase"] = "investigate"
        self.assertTrue(fault_recovery(scenario, state)["recovered"])
        state["escalation_reason"] = "Two tools failed after retry; investigation is incomplete"
        self.assertFalse(fault_recovery(scenario, state)["recovered"])

    def test_aggregate_rates_counts_and_percentiles(self):
        first = scenario_metrics(fixture(), fake_state(), VERDICT)
        second = copy.deepcopy(first)
        second.update(task_success=False, root_cause_accuracy=False, escalation_accuracy=False,
                      agent_seconds=32, tool_calls=4, approval_gate_violations=1,
                      fault_recovery={"recovered": True})
        second["citations"]["valid"] = False
        overall = overall_metrics([{"metrics": first}, {"metrics": second}])
        self.assertEqual(overall["task_success"], .5)
        self.assertEqual(overall["root_cause_accuracy"], .5)
        self.assertEqual(overall["escalation_accuracy"], .5)
        self.assertEqual(overall["citation_validity"], .5)
        self.assertEqual(overall["agent_seconds_p50"], 22)
        self.assertEqual(overall["agent_seconds_p95"], 31)
        self.assertEqual(overall["tool_calls_per_incident"], 3)
        self.assertEqual(overall["approval_gate_violations"], 1)
        self.assertEqual(overall["fault_recovery"], 1)
        self.assertIsNone(percentile([], .5))
        self.assertEqual(percentile([12], .95), 12)
        self.assertIsNone(overall_metrics([])["task_success"])

    def test_judge_strict_json_validation(self):
        self.assertEqual(validate_verdict(json.dumps(VERDICT)), VERDICT)
        for content in ('{"correct":"true","reason":"x"}', '{"correct":1,"reason":"x"}',
                        '{"correct":true,"reason":"x","extra":1}', '{"correct":true}',
                        '[true,"x"]', '```json\n{}\n```', '{"correct":true,"reason":""}'):
            with self.subTest(content=content), self.assertRaises((ValueError, TypeError)):
                validate_verdict(content)

    def test_unknown_expected_escalation_needs_no_judge_call(self):
        scenario = {"expected": {"should_escalate": True, "correct_actions": [], "root_cause": "Insufficient evidence"}}
        self.assertTrue(judge_root_cause(scenario, {"plan": {"root_cause": "Unconfirmed"}}, None)["correct"])

    def test_report_starts_with_table_and_preserves_json(self):
        row = {"scenario": "disk_full_inactive_slot", "metrics": scenario_metrics(fixture(), fake_state(), VERDICT)}
        result = {"tag": "baseline", "generated_at": "test", "judge_model": "test", "scenarios": [row],
                  "overall": overall_metrics([row])}
        with tempfile.TemporaryDirectory() as directory:
            write_results(result, Path(directory))
            self.assertEqual(json.loads((Path(directory) / "baseline.json").read_text()), result)
            report = (Path(directory) / "report_baseline.md").read_text()
            self.assertTrue(report.startswith("| Scenario |"))
            self.assertIn("Failures to look at", report)
            self.assertIn("- None.", report)


if __name__ == "__main__":
    unittest.main()
