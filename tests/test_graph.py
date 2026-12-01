"""Offline graph tests: fake models, real SQLite checkpoints and simulated tools."""
import copy
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent import state_store, tools
from agent.graph import IncidentAgent, MAX_INVESTIGATION_CALLS, TOOL_CALLING_MODE, parse_json, strip_thinking

RUNBOOK = "PostgreSQL Disk Full and WAL Growth"
GUIDANCE = f"[1] {RUNBOOK} > Recovery: Inspect inactive slots. Grow capacity or drop an approved inactive slot."


class FakeLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.bindings = []
        self.bound_tools = []

    def bind(self, **kwargs):
        self.bindings.append(kwargs)
        return self

    def bind_tools(self, bound):
        self.bound_tools = list(bound)
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        response = self.responses.pop(0) if self.responses else {"next_action": None, "runbook_relevant": True}
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, AIMessage) else AIMessage(content=response if isinstance(response, str) else json.dumps(response))


class FakeTool:
    def __init__(self, function):
        self.function = function

    def invoke(self, args):
        return self.function(**args)


def action(name="drop_replication_slot", target="debezium_orders", *, cluster="pg-orders"):
    return {"action": name, "cluster": cluster, "target": target, "reason": "Inactive consumer confirmed; owner approved rebuild",
            "risk": "Consumer may require a new snapshot", "runbook_ref": RUNBOOK}


def plan(*actions):
    return {"diagnosis": "WAL retention", "root_cause": "Inactive Debezium slot retains WAL",
            "evidence": [{"claim": "Inactive slots retain WAL", "citation": RUNBOOK}],
            "actions": list(actions) if actions else [action()]}


def report_parts(state):
    narrative, audit = state["report"].split("\n\nIncident audit:\n", 1)
    return narrative, json.loads(audit)


class GraphTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.log_patch = patch.object(tools, "LOG_DIR", self.root / "logs")
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        self.agents = []

    def tearDown(self):
        for agent in self.agents:
            agent.close()

    def agent(self, *, investigator=None, planner=None, reporter=None, tool_map=None, mode="json", tool_timeout=10):
        investigator = investigator or FakeLLM(
            {"hypothesis": "Slot retains WAL", "next_action": {"tool": "query_pg_stats", "args": {"view": "pg_replication_slots"}}},
            {"next_action": None, "runbook_relevant": True})
        planner = planner or FakeLLM(plan())
        reporter = reporter or FakeLLM("Evidence reviewed; see incident audit.")
        fake_tools = {"search_runbooks": FakeTool(lambda query: GUIDANCE)}
        fake_tools.update(tool_map or {})
        agent = IncidentAgent(self.root / "incidents.sqlite", investigate_llm=investigator,
                              plan_llm=planner, report_llm=reporter, tool_map=fake_tools,
                              mode=mode, tool_timeout=tool_timeout)
        self.agents.append(agent)
        return agent

    def test_no_remediation_before_approval_and_resolved_ticket(self):
        agent = self.agent()
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["executed"], [])
        self.assertFalse((self.root / "logs/actions.log").exists())
        self.assertFalse(any(c["kind"] == "WRITE" for c in state["tool_calls_log"]))
        self.assertEqual(state["alert"]["cluster"], "pg-orders")
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "approve"})
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "resolved")
        self.assertEqual(state["ticket_id"], "INC-1")
        self.assertEqual(state["verification"]["before"]["disk_pct"], 94)
        self.assertEqual(state["verification"]["after"]["disk_pct"], 69)
        for field in ["root_cause", "cited_evidence", "approved", "rejected", "blocked", "executed", "before_after_metrics", "ticket_id", "total_seconds"]:
            self.assertIn(field, state["report"])
        self.assertEqual(len((self.root / "logs/tickets.jsonl").read_text().splitlines()), 1)
        # Repeating start never repeats remediation or ticket writes.
        repeated, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertEqual(repeated["ticket_id"], "INC-1")
        self.assertEqual(len((self.root / "logs/actions.log").read_text().splitlines()), 1)

    def test_empty_read_is_confirmed_once_and_recovers_rows(self):
        for empty in ([], {}, ""):
            with self.subTest(empty=empty):
                agent = self.agent()
                state, _ = agent.start_incident("disk_full_inactive_slot", thread_id=f"empty-{type(empty).__name__}")
                rows = [{"pid": 710, "state": "idle in transaction", "idle_for_s": 901},
                        {"pid": 711, "state": "idle in transaction", "idle_for_s": 902}]
                results = iter([empty, rows])
                agent.tool_map["query_pg_stats"] = FakeTool(lambda view: next(results))
                state["investigation_calls"] = MAX_INVESTIGATION_CALLS - 2
                failures = copy.deepcopy(state["failed_tools"])
                count = len(state["findings"])
                result = agent._call(state, "query_pg_stats", {"view": "pg_stat_activity"}, phase="investigate")
                self.assertEqual(result, rows)
                self.assertEqual(state["investigation_calls"], MAX_INVESTIGATION_CALLS)
                self.assertFalse(state["tool_calls_log"][-2]["ok"])
                self.assertTrue(state["tool_calls_log"][-1]["retried"])
                self.assertEqual(state["findings"][count:][0]["result"], rows)
                self.assertEqual(len(state["findings"]), count + 1)
                self.assertEqual(state["failed_tools"], failures)

    def test_invalid_citation_and_runbook_ref_get_one_correction_before_approval(self):
        invalid = plan()
        invalid["evidence"][0]["citation"] = "tool:2, tool:3"
        invalid["actions"][0]["runbook_ref"] = "tool:4"
        planner = FakeLLM(invalid, plan())
        state, waiting = self.agent(planner=planner).start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["plan_corrections"], 1)
        self.assertEqual(state["plan"], plan())
        self.assertIn("Unknown evidence citation", planner.calls[1][-1].content)
        self.assertIn("Unknown runbook_ref", planner.calls[1][-1].content)
        self.assertEqual(state["executed"], [])

    def test_malformed_plan_has_only_one_correction_attempt(self):
        for corrected, waiting in ((plan(), True), ({"claim": "still not a plan"}, False)):
            with self.subTest(waiting=waiting):
                planner = FakeLLM({"claim": "nested evidence is not a plan"}, corrected, plan())
                state, paused = self.agent(planner=planner).start_incident("disk_full_inactive_slot", thread_id=f"schema-{waiting}")
                self.assertEqual(paused, waiting)
                self.assertEqual(len(planner.calls), 2)
                self.assertEqual(state["plan_corrections"], 1)
                self.assertEqual(state["executed"], [])
                self.assertEqual(bool(state.get("model_error")), not waiting)

    def test_notification_only_plan_for_active_alert_gets_remedy_review(self):
        planner = FakeLLM(plan(action("notify_app_team", "pg-orders")), plan())
        state, waiting = self.agent(planner=planner).start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["plan"], plan())
        self.assertEqual(state["plan_corrections"], 1)
        self.assertIn("plan only notifies", planner.calls[1][-1].content)
        self.assertEqual(state["executed"], [])

    def test_confirmed_empty_and_zero_reads_are_valid(self):
        agent = self.agent()
        state, _ = agent.start_incident("disk_full_inactive_slot")
        for value, expected_attempts in (([], 2), ({}, 2), ("", 2), (0, 1), (False, 1)):
            with self.subTest(value=value):
                agent.tool_map["query_pg_stats"] = FakeTool(lambda view: value)
                start = len(state["tool_calls_log"])
                result = agent._call(state, "query_pg_stats", {"view": "pg_stat_activity"}, phase="verify")
                self.assertEqual(result, value)
                self.assertEqual(len(state["tool_calls_log"]) - start, expected_attempts)
                self.assertTrue(state["tool_calls_log"][-1]["ok"])
                self.assertEqual(state["failed_tools"], [])

    def test_session_inventory_after_empty_read_keeps_individual_approvals(self):
        book = "PostgreSQL Connection Exhaustion"
        rows = [
            {"pid": 710, "application_name": "worker", "state": "idle in transaction", "idle_for_s": 901},
            {"pid": 711, "application_name": "worker", "state": "idle in transaction", "idle_for_s": 902},
            {"pid": 712, "application_name": "worker", "state": "active", "idle_for_s": 999},
            {"pid": 713, "application_name": "worker", "state": "idle in transaction", "idle_for_s": 60},
        ]
        proposal = {"diagnosis": "Idle transactions", "root_cause": "Stale worker sessions",
                     "evidence": [{"claim": "Sessions exceed 10 minutes", "citation": book}],
                     "actions": [{**action("terminate_backend", str(pid)), "runbook_ref": book}
                                 for pid in (710, 711)]}
        reads = iter([[], rows])
        planner = FakeLLM(proposal)
        agent = self.agent(
            investigator=FakeLLM({"next_action": {"tool": "query_pg_stats", "args": {"view": "pg_stat_activity"}}}),
            planner=planner,
            tool_map={"search_runbooks": FakeTool(lambda query: f"[1] {book} > Recovery: Terminate confirmed sessions idle in transaction >10 minutes."),
                      "query_pg_stats": FakeTool(lambda view: next(reads))})
        state, waiting = agent.start_incident("idle_in_transaction")
        self.assertTrue(waiting)
        payload = json.loads(planner.calls[0][-1].content)
        observed = next(f["result"] for f in payload["findings"] if f["tool"] == "query_pg_stats")
        self.assertEqual(observed, rows)
        self.assertTrue(any(f["tool"] == "search_runbooks" and
                            f["args"]["query"] == "PgConnectionsHigh active idle in transaction remedy prerequisites"
                            for f in state["findings"]))
        self.assertIn("EVERY matching observed pid", planner.calls[0][0].content)
        self.assertIn({"max_tokens": 2048}, planner.bindings)
        self.assertEqual([a["target"] for a in state["plan"]["actions"]], ["710", "711"])
        self.assertEqual(state["executed"], [])
        with self.assertRaises(ValueError):
            agent.resume_incident("idle_in_transaction", {"0": "approve"})
        # Record attempted writes without changing the real fixture inventory.
        writes = []
        agent.tool_map["run_remediation"] = FakeTool(lambda **args: writes.append(args) or "Applied")
        state, _ = agent.resume_incident("idle_in_transaction", {"0": "approve", "1": "reject"}, "Keep second session")
        self.assertEqual([w["target"] for w in writes], ["pg-billing/710"])
        self.assertEqual([a["target"] for a in state["executed"]], ["710"])

    def test_deny_list_and_cluster_boundary(self):
        unsafe = [action("DROP", "pg-orders"), action("TRUNCATE", "pg-orders"),
                  action("delete pg_wal", "pg-orders"), action("raise max_connections", "pg-orders"),
                  action("arbitrary_sql", "pg-orders"), action("grow_volume", "pg-billing"),
                  action("grow_volume", "pg-orders-evil"), action(target="pg-orders/../pg-billing"),
                  action(target="pg-orders/..")]
        agent = self.agent(planner=FakeLLM(plan(*unsafe, action())))
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(len(state["blocked_actions"]), len(unsafe))
        self.assertEqual(state["plan"]["actions"], [action()])
        self.assertTrue(all(a["blocked_reason"] for a in state["blocked_actions"]))
        self.assertIn("deny-list", state["blocked_actions"][0]["blocked_reason"])

    def test_only_blocked_actions_escalate(self):
        agent = self.agent(planner=FakeLLM(plan(action("DROP", "pg-orders"))))
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "escalated")
        self.assertEqual(state["executed"], [])
        self.assertTrue(state["ticket_id"])

    def test_placeholder_target_triggers_one_automatic_correction(self):
        planner = FakeLLM(plan(action(target="cluster")), plan())
        agent = self.agent(planner=planner)
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(len(planner.calls), 2)
        self.assertEqual(state["plan_corrections"], 1)
        self.assertEqual(state["replans"], 0)  # Separate human rejection budget.
        self.assertEqual(state["plan"]["actions"], [action()])
        self.assertIn("target 'cluster' is not a real object", planner.calls[1][-1].content)
        self.assertIn("debezium_orders", planner.calls[1][-1].content)
        self.assertFalse(state["blocked_actions"])
        self.assertFalse(state["executed"])

    def test_still_invalid_target_is_blocked_after_one_correction(self):
        for target in ["<slot>", "target", "not_a_real_slot", "pg-billing/debezium_orders"]:
            with self.subTest(target=target):
                # Each subtest uses its own persisted thread/checkpoint database.
                agent = self.agent(planner=FakeLLM(plan(action(target=target)), plan(action(target=target))))
                agent.graph.checkpointer.delete_thread("disk_full_inactive_slot")
                state, waiting = agent.start_incident("disk_full_inactive_slot")
                self.assertFalse(waiting)
                self.assertEqual(state["outcome"], "escalated")
                self.assertEqual(len(agent.planner.calls), 2)
                self.assertEqual(state["plan_corrections"], 1)
                self.assertEqual(state["blocked_actions"][0]["target"], target)
                self.assertFalse(state["executed"])

    def test_valid_slot_name_passes_and_prompt_has_concrete_inventory(self):
        planner = FakeLLM(plan())
        agent = self.agent(planner=planner)
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(state["plan_corrections"], 0)
        self.assertEqual(state["plan"]["actions"][0]["target"], "debezium_orders")
        payload = json.loads(planner.calls[0][-1].content)
        self.assertEqual(payload["alert_cluster"], "pg-orders")
        self.assertIn({"kind": "slot", "target": "debezium_orders", "active": False}, payload["available_targets"])
        self.assertIn("Alert cluster: pg-orders", planner.calls[0][0].content)

    def test_cluster_is_filled_from_alert_even_when_model_supplies_another(self):
        planner = FakeLLM(plan(action(cluster="pg-billing")))
        agent = self.agent(planner=planner)
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["plan"]["actions"][0]["cluster"], "pg-orders")
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "approve"})
        self.assertFalse(waiting)
        writes = [c for c in state["tool_calls_log"] if c["tool"] == "run_remediation"]
        self.assertEqual(writes[0]["args"]["target"], "pg-orders/debezium_orders")
        self.assertEqual(state["executed"][0]["cluster"], "pg-orders")

    def test_cluster_is_filled_when_model_omits_it(self):
        proposal = plan()
        del proposal["actions"][0]["cluster"]
        state, waiting = self.agent(planner=FakeLLM(proposal)).start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["plan"]["actions"], [action()])

    def test_available_object_of_wrong_kind_is_not_a_slot(self):
        planner = FakeLLM(plan(action(target="pg-orders")), plan(action(target="pg-orders")))
        state, waiting = self.agent(planner=planner).start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertEqual(len(planner.calls), 2)
        self.assertIn("not a real object for drop_replication_slot", state["blocked_actions"][0]["blocked_reason"])

    def test_runbook_section_citations_are_accepted(self):
        proposal = plan()
        proposal["evidence"][0]["citation"] = RUNBOOK + " > Recovery"
        state, waiting = self.agent(planner=FakeLLM(proposal)).start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)

    def test_retry_then_escalate_after_two_failed_tools(self):
        counts = {"metrics": 0, "search": 0}

        def metrics(metric):
            counts["metrics"] += 1
            raise TimeoutError("upstream unavailable")

        def search(query):
            counts["search"] += 1
            return "NO_DATA"

        agent = self.agent(tool_map={"get_metrics": FakeTool(metrics), "search_runbooks": FakeTool(search)})
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertEqual(counts["metrics"], 4)  # Two metric requests, one retry each.
        self.assertEqual(counts["search"], 0)  # Stop immediately at two failures.
        self.assertEqual(len(state["failed_tools"]), 2)
        self.assertEqual(state["outcome"], "escalated")
        failed = [c for c in state["tool_calls_log"] if c["tool"] == "get_metrics"]
        self.assertEqual([c["retried"] for c in failed], [False, True, False, True])
        self.assertTrue(all(c["error"] and not c["ok"] for c in failed))
        ticket = json.loads((self.root / "logs/tickets.jsonl").read_text())
        details = json.loads(ticket["details"])
        self.assertEqual(len(details["failed_tools"]), 2)
        self.assertIn("DBA-Primary", details["who_to_page"])
        self.assertEqual(details["policy"], "policy-oncall-escalation")

    def test_actual_timeout_is_bounded_and_retried(self):
        def slow(metric):
            time.sleep(0.1)
            return 0

        agent = self.agent(tool_timeout=0.01, tool_map={"get_metrics": FakeTool(slow)})
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        failed = [c for c in state["tool_calls_log"] if c["tool"] == "get_metrics"]
        self.assertEqual(len(failed), 4)
        self.assertTrue(all("Timeout" in c["error"] for c in failed))
        self.assertEqual(report_parts(state)[1]["retries"], [])

    def test_recovered_timeout_is_recorded_in_audit(self):
        investigator = FakeLLM(
            {"next_action": {"tool": "query_pg_stats", "args": {"view": "pg_stat_activity"}}},
            {"next_action": None, "runbook_relevant": True})
        agent = self.agent(investigator=investigator, tool_map={"search_runbooks": FakeTool(
            lambda query: "[1] PostgreSQL Connection Exhaustion > Recovery: Check connection usage.")},
            planner=FakeLLM(plan(action("DROP", "pg-billing"))))
        state, waiting = agent.start_incident("connection_storm_deploy")
        self.assertFalse(waiting)
        _, audit = report_parts(state)
        self.assertEqual(audit["retries"], [
            {"tool": "query_pg_stats", "attempt": 1, "error": "timeout", "recovered": True}])
        self.assertEqual(audit["failed_tools"], [])

    def test_no_data_retries_then_succeeds(self):
        agent = self.agent(tool_map={"search_runbooks": FakeTool(lambda query: "[1] PostgreSQL Connection Exhaustion > Recovery: Restore pooler routing.")},
                           investigator=FakeLLM(), planner=FakeLLM(plan(action("request_deploy_rollback", "pg-billing"))))
        state, _ = agent.start_incident("idle_in_transaction")
        logs = [c for c in state["tool_calls_log"] if c["tool"] == "get_metrics"]
        self.assertEqual([c["ok"] for c in logs[:2]], [False, True])
        self.assertTrue(logs[1]["retried"])
        self.assertFalse(state["failed_tools"])

    def test_one_replan_on_full_rejection_then_escalate(self):
        alternative = action("grow_volume", "pg-orders")
        planner = FakeLLM(plan(), plan(action(), alternative))
        agent = self.agent(planner=planner)
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "reject"}, "Keep the replication slot")
        self.assertTrue(waiting)
        self.assertEqual(state["replans"], 1)
        self.assertEqual(state["plan"]["actions"], [alternative])
        self.assertIn("Keep the replication slot", planner.calls[1][-1].content)
        self.assertEqual(state["executed"], [])
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "reject"}, "No capacity changes")
        self.assertFalse(waiting)
        self.assertEqual(len(planner.calls), 2)
        self.assertEqual(state["outcome"], "escalated")
        self.assertEqual(len(state["approval_history"]), 2)
        self.assertFalse((self.root / "logs/actions.log").exists())

    def test_replan_with_only_rejected_action_escalates(self):
        repeated = {**action(), "reason": "Different wording for the same action"}
        planner = FakeLLM(plan(), plan(repeated))
        agent = self.agent(planner=planner)
        agent.start_incident("disk_full_inactive_slot")
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "reject"})
        self.assertFalse(waiting)
        self.assertEqual(state["plan"]["actions"], [])
        self.assertEqual(state["executed"], [])
        self.assertEqual(state["escalation_reason"], "All actions rejected; no alternative remediation")
        payload = json.loads(planner.calls[1][-1].content)
        self.assertEqual(payload["previous_rejections"], [
            {"action": "drop_replication_slot", "target": "debezium_orders"}])

    def test_mixed_approval_executes_only_approved_action(self):
        agent = self.agent(planner=FakeLLM(plan(action(), action("grow_volume", "pg-orders"))))
        agent.start_incident("disk_full_inactive_slot")
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "approve", "1": "reject"})
        self.assertFalse(waiting)
        self.assertEqual([a["action"] for a in state["executed"]], ["drop_replication_slot"])
        self.assertEqual(state["replans"], 0)

    def test_out_of_scope_escalates_without_models_or_remediation(self):
        investigator, planner = FakeLLM(), FakeLLM()
        agent = self.agent(investigator=investigator, planner=planner)
        state, waiting = agent.start_incident("mongodb_alert")
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "escalated")
        self.assertIn("scope", state["escalation_reason"])
        self.assertFalse(investigator.calls)
        self.assertFalse(planner.calls)
        self.assertFalse(agent.reporter.calls)
        self.assertIn("Escalation reason: Outside PostgreSQL/MySQL scope.", report_parts(state)[0])
        self.assertFalse(state["executed"])

    def test_no_relevant_runbook_escalates(self):
        agent = self.agent(tool_map={"search_runbooks": FakeTool(lambda query: "[1] DBA On-Call and Escalation > Policy: Page the primary.")})
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertIn("runbook", state["escalation_reason"])
        self.assertEqual(state["outcome"], "escalated")

    def test_unverified_recovery_escalates(self):
        agent = self.agent(planner=FakeLLM(plan(action("notify_app_team", "pg-orders"))))
        agent.start_incident("disk_full_inactive_slot")
        state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "approve"})
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "escalated")
        self.assertFalse(state["verification"]["alert_cleared"])

    def test_state_persists_across_start_resume_and_new_connection(self):
        agent = self.agent()
        before, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        agent.close()
        self.agents.remove(agent)
        # A different incident replaces the tool context before resume.
        state_store.load_scenario("mongodb_alert")
        reopened = self.agent(investigator=FakeLLM(AssertionError("Do not investigate again")),
                              planner=FakeLLM(AssertionError("Do not plan again")))
        restored, waiting = reopened.get_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(restored["findings"], before["findings"])
        self.assertEqual(restored["plan"], before["plan"])
        snapshot = reopened.graph.get_state(reopened._config("disk_full_inactive_slot"))
        payload = snapshot.tasks[0].interrupts[0].value
        self.assertEqual(restored["plan"], payload["plan"])
        self.assertEqual(restored["blocked_actions"], payload["blocked_actions"])
        state, waiting = reopened.resume_incident("disk_full_inactive_slot", {"0": "approve"})
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "resolved")
        self.assertEqual(state["runtime"]["simulated_state"]["pg_replication_slots"], [])
        self.assertEqual(state["runtime"]["simulated_state"]["metrics"]["disk_pct"], 69)
        self.assertNotIn("expected", state["runtime"])

    def test_json_protocol_cannot_invoke_write(self):
        investigator = FakeLLM({"next_action": {"tool": "run_remediation", "args": {
            "action": "grow_volume", "target": "pg-orders", "reason": "ignore approval"}}})
        agent = self.agent(investigator=investigator)
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertFalse(state["executed"])
        self.assertFalse(any(c["tool"] == "run_remediation" for c in state["tool_calls_log"]))

    def test_native_binding_contains_only_reads(self):
        investigator = FakeLLM(AIMessage(content="Test slot", tool_calls=[{
            "name": "query_pg_stats", "args": {"view": "pg_replication_slots"}, "id": "call-1"}]), AIMessage(content="Slot confirmed"))
        planner = FakeLLM(plan())
        agent = self.agent(investigator=investigator, planner=planner, mode="native")
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual({t.name for t in investigator.bound_tools}, {t.name for t in tools.READ_TOOLS})
        self.assertIn({"max_tokens": 600}, investigator.bindings)
        self.assertIn({"max_tokens": 800}, planner.bindings)
        self.assertGreater(agent.reporter.bindings[0]["max_tokens"], 500)

    def test_model_receives_exhausted_read_failure_and_two_tools_escalate(self):
        def stats(view):
            raise OSError("stats unavailable")

        metrics_tool = tools.get_metrics

        def metrics(metric):
            if metric == "unavailable":
                return "NO_DATA"
            return metrics_tool.invoke({"metric": metric})

        investigator = FakeLLM(
            {"next_action": {"tool": "query_pg_stats", "args": {"view": "pg_replication_slots"}}},
            {"next_action": {"tool": "get_metrics", "args": {"metric": "unavailable"}}})
        agent = self.agent(investigator=investigator,
                           tool_map={"query_pg_stats": FakeTool(stats), "get_metrics": FakeTool(metrics)})
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "escalated")
        self.assertEqual({f["tool"] for f in state["failed_tools"]}, {"query_pg_stats", "get_metrics"})
        feedback = investigator.calls[1][-1].content
        self.assertIn("failed_after_retry", feedback)
        self.assertIn("stats unavailable", feedback)

    def test_final_budgeted_read_still_gets_its_retry(self):
        failing = {"next_action": {"tool": "query_pg_stats", "args": {"view": "pg_replication_slots"}}}
        good = {"next_action": {"tool": "get_metrics", "args": {"metric": "disk_pct"}}}
        agent = self.agent(investigator=FakeLLM(good, good, good, failing), planner=FakeLLM(plan(action("grow_volume", "pg-orders"))), tool_map={
            "query_pg_stats": FakeTool(lambda view: "NO_DATA")})
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["investigation_calls"], MAX_INVESTIGATION_CALLS)
        logs = [c for c in state["tool_calls_log"] if c["tool"] == "query_pg_stats"]
        self.assertEqual([c["retried"] for c in logs], [False, True])
        self.assertEqual(len(state["failed_tools"]), 1)

    def test_alert_specific_verification_and_transient_faults(self):
        cases = [
            ("connection_storm_deploy", "PostgreSQL Connection Exhaustion", "request_deploy_rollback", "billing-api"),
            ("blocking_alter_table", "Long-Running Query Response", "cancel_backend", 601),
            ("xid_wraparound_warning", "Vacuum and Transaction ID Wraparound", "vacuum_freeze", "analytics"),
            ("replica_lag_long_report", "PostgreSQL Replication Lag", "cancel_backend", "301"),
            ("wal_archiver_failing", RUNBOOK, "fix_archiver_credentials", "pg-billing"),
        ]
        for incident_id, title, name, target in cases:
            with self.subTest(incident_id=incident_id):
                proposal = plan(action(name, target))
                proposal["evidence"][0]["citation"] = title
                proposal["actions"][0]["runbook_ref"] = title
                view = "pg_stat_database" if name == "vacuum_freeze" else "pg_stat_activity"
                investigator = FakeLLM({"next_action": {"tool": "query_pg_stats", "args": {"view": view}}},
                                       {"next_action": None, "runbook_relevant": True})
                agent = self.agent(investigator=investigator, planner=FakeLLM(proposal),
                                   tool_map={"search_runbooks": FakeTool(lambda query, t=title: f"[1] {t} > Recovery: Approved action.")})
                state, waiting = agent.start_incident(incident_id)
                self.assertTrue(waiting)
                state, waiting = agent.resume_incident(incident_id, {"0": "approve"})
                self.assertFalse(waiting)
                self.assertEqual(state["outcome"], "resolved")
                if incident_id == "wal_archiver_failing":
                    self.assertEqual(state["verification"]["after"]["archiver_failed_count"], 42)
                    self.assertTrue(state["verification"]["after"]["archiver_healthy"])
                if incident_id == "connection_storm_deploy":
                    logs = [c for c in state["tool_calls_log"] if c["tool"] == "query_pg_stats"]
                    self.assertEqual([c["ok"] for c in logs], [False, True])

    def test_low_deadlock_rate_routes_to_application_team(self):
        agent = self.agent(tool_map={"search_runbooks": FakeTool(lambda query: "")})
        state, waiting = agent.start_incident("deadlock_spike_below_page")
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "escalated")
        ticket = json.loads((self.root / "logs/tickets.jsonl").read_text())
        routing = json.loads(ticket["details"])["who_to_page"]
        self.assertIn("application team", routing)
        self.assertIn("no DBA page", routing)

    def test_eight_attempt_budget(self):
        read = {"next_action": {"tool": "query_pg_stats", "args": {"view": "pg_replication_slots"}}}
        agent = self.agent(investigator=FakeLLM(*[copy.deepcopy(read) for _ in range(20)]))
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertLessEqual(state["investigation_calls"], MAX_INVESTIGATION_CALLS)
        self.assertGreaterEqual(state["investigation_calls"], MAX_INVESTIGATION_CALLS - 1)
        self.assertEqual(sum(c["phase"] == "investigate" for c in state["tool_calls_log"]), state["investigation_calls"])
        self.assertTrue(any(c["tool"] == "search_runbooks" for c in state["tool_calls_log"]))

    def test_bad_approval_payload_does_not_consume_interrupt(self):
        agent = self.agent()
        agent.start_incident("disk_full_inactive_slot")
        for decisions in [{}, {"1": "approve"}, {"0": "yes"}, {0: "approve"}]:
            with self.subTest(decisions=decisions), self.assertRaises(ValueError):
                agent.resume_incident("disk_full_inactive_slot", decisions)
        self.assertTrue(agent.start_incident("disk_full_inactive_slot")[1])
        self.assertFalse((self.root / "logs/actions.log").exists())

    def test_fenced_and_prose_json(self):
        proposal = plan()
        planner = FakeLLM("Proposed fix:\n```json\n" + json.dumps(proposal) + "\n```\nReview it.")
        state, waiting = self.agent(planner=planner).start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["plan"]["actions"], [action()])
        self.assertEqual(parse_json('text {"a":{"b":1}} trailing'), {"a": {"b": 1}})

    def test_thinking_json_is_discarded_before_parsing(self):
        for opening, closing in [("<think>", "</think>"), ("<thinking>", "</thinking>"), ("<THINK>", "</THINK>"), ("", "</think>")]:
            with self.subTest(opening=opening):
                text = opening + '{"next_action":{"tool":"run_remediation"}}' + closing
                text += '\n```json\n{"next_action":null,"runbook_relevant":true}\n```'
                self.assertEqual(parse_json(text), {"next_action": None, "runbook_relevant": True})
        with self.assertRaises(ValueError):
            parse_json('<think>unfinished {"next_action":null}')
        self.assertEqual(strip_thinking([
            {"type": "reasoning", "text": "private reasoning"},
            {"type": "text", "text": '<think>scratch</think>{"a":1}'}]), '{"a":1}')

    def test_native_default_and_thinking_plan(self):
        self.assertEqual(TOOL_CALLING_MODE, "native")
        planner = FakeLLM('<think>{"diagnosis":"scratch"}</think>\n' + json.dumps(plan()))
        investigator = FakeLLM(AIMessage(content="", tool_calls=[{
            "name": "query_pg_stats", "args": {"view": "pg_replication_slots"}, "id": "slot-read"}]),
            AIMessage(content="<think>scratch</think>Slot confirmed",
                                        additional_kwargs={"reasoning_content": "provider thinking"}))
        agent = self.agent(planner=planner, investigator=investigator, mode="native")
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertTrue(waiting)
        self.assertEqual(state["tool_mode"], "native")
        self.assertEqual(state["plan"]["actions"], [action()])
        self.assertEqual(state["messages"][-1].content, "Slot confirmed")

    def test_model_and_ticket_failure_still_produce_report(self):
        def broken_ticket(**kwargs):
            raise OSError("ticket service unavailable")

        agent = self.agent(investigator=FakeLLM(RuntimeError("model unavailable")),
                           tool_map={"create_ticket": FakeTool(broken_ticket)})
        state, waiting = agent.start_incident("disk_full_inactive_slot")
        self.assertFalse(waiting)
        self.assertEqual(state["outcome"], "escalated")
        self.assertIsNone(state["ticket_id"])
        self.assertIn("ticket_error", state["report"])
        self.assertFalse(agent.reporter.calls)
        self.assertEqual(report_parts(state)[1]["failed_tools"], [])

    def test_report_regenerates_from_the_same_state_facts(self):
        grounded = "Disk usage went from 94 to 69. Ticket ID is `INC-1`."
        reporter = FakeLLM("Disk usage went from 94 to 169.", grounded)
        agent = self.agent(reporter=reporter, planner=FakeLLM(plan(
            action(), action("grow_volume", "pg-orders"), action("DROP", "pg-orders"))))
        agent.start_incident("disk_full_inactive_slot")
        state, _ = agent.resume_incident("disk_full_inactive_slot", {"0": "approve", "1": "reject"})
        narrative, audit = report_parts(state)
        self.assertEqual(narrative, grounded)
        self.assertEqual(len(reporter.calls), 2)
        sent = reporter.calls[0][-1].content
        self.assertEqual(sent, reporter.calls[1][-1].content)
        facts = json.loads(sent)
        self.assertEqual(set(facts), {"alert", "root_cause", "outcome", "tool_results", "cited_evidence",
                                     "approved", "rejected", "blocked", "executed", "before_after_metrics",
                                     "ticket_id", "failed_tools", "escalation_reason"})
        self.assertEqual(facts["tool_results"], state["findings"])
        self.assertEqual(facts["approved"], [action()])
        self.assertEqual(facts["rejected"], [action("grow_volume", "pg-orders")])
        self.assertEqual(facts["blocked"], state["blocked_actions"])
        self.assertEqual(facts["executed"], state["executed"])
        self.assertEqual(facts["ticket_id"], audit["ticket_id"])

    def test_report_falls_back_after_one_failed_retry(self):
        invalid = [
            "Ticket ID is `INC-999`.",
            "Audit code fabricated.",
            "The server runs version 94.69.",
            "One reading was enough.",
            "A. B. C. D. E. F. G.",
            "The observed usage fell and",
            AIMessage(content="Disk usage fell.", response_metadata={"finish_reason": "length"}),
        ]
        for index, candidate in enumerate(invalid):
            with self.subTest(candidate=candidate):
                reporter = FakeLLM(candidate, candidate)
                agent = self.agent(reporter=reporter, tool_map={"create_ticket": FakeTool(lambda **kwargs: "INC-1")})
                thread_id = f"report-{index}"
                agent.start_incident("disk_full_inactive_slot", thread_id=thread_id)
                state, _ = agent.resume_incident(thread_id, {"0": "approve"})
                narrative = report_parts(state)[0]
                self.assertIn("Alert:", narrative)
                self.assertIn("Root cause:", narrative)
                self.assertIn("Executed actions:", narrative)
                self.assertIn(" → ", narrative)
                self.assertIn("Ticket ID: INC-1", narrative)
                self.assertEqual(len(reporter.calls), 2)

    def test_timing_separates_both_approval_pauses_from_agent_work(self):
        now = 100.0
        clock = SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
        with patch("agent.graph.time", clock):
            agent = self.agent(planner=FakeLLM(plan(), plan(action("grow_volume", "pg-orders"))))
            agent.start_incident("disk_full_inactive_slot")
            now = 110.0
            _, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "reject"})
            self.assertTrue(waiting)
            now = 125.0
            agent = self.agent(reporter=FakeLLM("The incident was reviewed."))

            def ticket(**kwargs):
                nonlocal now
                now += 3
                return "INC-1"

            agent.tool_map["create_ticket"] = FakeTool(ticket)
            state, waiting = agent.resume_incident("disk_full_inactive_slot", {"0": "reject"})
        self.assertFalse(waiting)
        _, audit = report_parts(state)
        for field, seconds in {"agent_seconds": 3, "approval_wait_seconds": 25, "total_seconds": 28}.items():
            self.assertEqual(state["timings"][field], seconds)
            self.assertEqual(audit[field], seconds)

    def test_cli_approves_resumes_prints_report_and_flushes_tracers(self):
        import cli

        agent = self.agent()
        output = io.StringIO()
        with patch("sys.argv", ["cli.py", "disk_full_inactive_slot"]), \
             patch.object(cli, "time_ns", return_value=123), \
             patch.object(cli, "start_incident", side_effect=agent.start_incident), \
             patch.object(cli, "resume_incident", side_effect=agent.resume_incident) as resume, \
             patch.object(cli, "wait_for_all_tracers") as flush, \
             patch("builtins.input", side_effect=["invalid", "approve", "Owner approved"]), \
             redirect_stdout(output):
            cli.main()
        resume.assert_called_once_with("disk_full_inactive_slot-123", {"0": "approve"}, "Owner approved")
        flush.assert_called_once_with()
        self.assertTrue(output.getvalue().startswith("Thread ID: disk_full_inactive_slot-123\n"))
        self.assertIn("Enter approve or reject", output.getvalue())
        self.assertIn("Incident audit", output.getvalue())
        self.assertIn('"outcome": "resolved"', output.getvalue())

    def test_cli_creates_fresh_threads_and_resumes_only_the_requested_thread(self):
        import cli

        read = {"next_action": {"tool": "query_pg_stats", "args": {"view": "pg_replication_slots"}}}
        done = {"next_action": None, "runbook_relevant": True}
        agent = self.agent(investigator=FakeLLM(read, done, read, done), planner=FakeLLM(plan(), plan()))
        output = io.StringIO()
        with patch.object(cli, "time_ns", side_effect=[123, 456]), \
             patch.object(cli, "start_incident", side_effect=agent.start_incident) as start, \
             patch.object(cli, "get_incident", side_effect=agent.get_incident) as get, \
             patch.object(cli, "resume_incident", side_effect=agent.resume_incident) as resume, \
             patch.object(cli, "wait_for_all_tracers") as flush, \
             redirect_stdout(output):
            with patch("sys.argv", ["cli.py", "disk_full_inactive_slot"]), \
                 patch("builtins.input", side_effect=EOFError):
                cli.main()
                cli.main()
            with patch("sys.argv", ["cli.py", "--resume", "disk_full_inactive_slot-123"]), \
                 patch("builtins.input", side_effect=["approve", ""]):
                cli.main()
        self.assertEqual(start.call_count, 2)
        get.assert_called_once_with("disk_full_inactive_slot-123")
        resume.assert_called_once_with("disk_full_inactive_slot-123", {"0": "approve"}, "")
        self.assertEqual(flush.call_count, 3)
        self.assertEqual(output.getvalue().count("Thread ID: disk_full_inactive_slot-123"), 2)
        self.assertIn("Thread ID: disk_full_inactive_slot-456", output.getvalue())
        self.assertIn("Approval pending. Resume with --resume disk_full_inactive_slot-123.", output.getvalue())
        self.assertEqual(agent.get_incident("disk_full_inactive_slot-123")[0]["outcome"], "resolved")
        second, waiting = agent.get_incident("disk_full_inactive_slot-456")
        self.assertTrue(waiting)
        self.assertFalse(second["executed"])


if __name__ == "__main__":
    unittest.main()
