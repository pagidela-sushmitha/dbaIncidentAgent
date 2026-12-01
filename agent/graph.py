"""Checkpointed DBA workflow. Only the execution node can invoke remediation.

Ticket writes are explicitly authorized by the incident workflow; they record
escalations and verified resolutions without granting database write authority.
"""
from rag import config  # Load tracing settings before LangChain imports.

import copy
import json
import re
import sqlite3
import threading
import time
from contextvars import copy_context
from functools import lru_cache
from queue import Empty, Queue
from typing import Any, Literal, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent import prompts, state_store, tools
from rag.llm import get_llm

DEFAULT_DB = config.ROOT_DIR / "incidents.sqlite"
# The native probe succeeded with config.LLM_MODEL. Both clients still read
# their model names from config; mode='json' retains the validated fallback.
TOOL_CALLING_MODE = "native"
MAX_INVESTIGATION_CALLS = 8
DENY_PATTERN = re.compile(
    r"\b(?:drop|truncate)\b|delete.*pg[_ ]wal|(?:raise|increase|set|alter).*max[_ ]connections",
    re.I,
)
RESOURCE_ACTIONS = {"cancel_backend", "terminate_backend", "drain_replica", "drop_replication_slot", "vacuum_freeze"}
TARGET_KINDS = {
    "cancel_backend": {"pid"}, "terminate_backend": {"pid"},
    "drain_replica": {"replica"}, "drop_replication_slot": {"slot"},
    "vacuum_freeze": {"database"}, "grow_volume": {"cluster"},
    "request_deploy_rollback": {"application"},
    "notify_app_team": {"application", "cluster"},
    "fix_archiver_credentials": {"cluster"},
}
NO_ALTERNATIVE = "All actions rejected; no alternative remediation"
OUTSIDE_SCOPE = "Outside PostgreSQL/MySQL scope"


class Evidence(BaseModel):
    claim: str = Field(min_length=1)
    citation: str = Field(min_length=1)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=1)
    cluster: str = Field(min_length=1)
    target: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    risk: str = Field(min_length=1)
    runbook_ref: str = Field(min_length=1)

    @field_validator("target", mode="before")
    @classmethod
    def stringify_pid(cls, value):
        return str(value) if type(value) is int else value


class Plan(BaseModel):
    diagnosis: str
    root_cause: str
    evidence: list[Evidence]
    actions: list[Action]


class IncidentState(TypedDict, total=False):
    incident_id: str
    alert: dict
    messages: list[Any]
    findings: list[dict]
    tool_calls_log: list[dict]
    failed_tools: list[dict]
    retries: list[dict]
    plan: dict
    blocked_actions: list[dict]
    decisions: dict[str, str]
    replans: int
    executed: list[dict]
    verification: dict
    outcome: Literal["resolved", "escalated"] | None
    ticket_id: str | None
    report: str
    timings: dict
    # Extra checkpoint fields keep process restarts and rejection history safe.
    runtime: dict
    escalation_reason: str
    model_error: bool
    approval_history: list[dict]
    comment: str
    investigation_calls: int
    runbooks: list[dict]
    tool_mode: str
    available_targets: list[dict]
    plan_corrections: int


def strip_thinking(content: Any) -> str:
    """Keep final text; never parse JSON examples from a reasoning block.

    Providers can return tagged thinking text, an orphan closing tag, or
    separate content blocks. Separate reasoning_content fields are intentionally
    unused: only the response's public text content is consumed.
    """
    if isinstance(content, list):
        content = "\n".join(block["text"] for block in content
                            if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
                            and isinstance(block.get("text"), str))
    if not isinstance(content, str):
        raise ValueError("Expected a text response")
    content = re.sub(r"<(think|thinking)\b[^>]*>.*?</\1\s*>", "", content, flags=re.I | re.S)
    # Some chat templates omit the opening tag from the returned generation.
    content = re.sub(r"^.*?</(?:think|thinking)\s*>", "", content, flags=re.I | re.S)
    content = re.sub(r"<(?:think|thinking)\b[^>]*>.*\Z", "", content, flags=re.I | re.S)
    return content.strip()


def parse_json(content: Any) -> dict:
    """Accept plain/fenced JSON, then scan object starts in surrounding prose."""
    cleaned = re.sub(r"```(?:json)?\s*|```", "", strip_thinking(content), flags=re.I).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for match in re.finditer(r"\{", cleaned):
        try:
            parsed, _ = json.JSONDecoder().raw_decode(cleaned[match.start():])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    raise ValueError("Model did not return a JSON object")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _decided_actions(state, decision):
    return [action for entry in state["approval_history"]
            for index, action in enumerate(entry["plan"]["actions"])
            if entry["decisions"].get(str(index)) == decision]


REPORT_TOKEN = re.compile(
    r"(?<!\w)[+−-]?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\.\d+|\w+(?:[.:/@-]\w+)*)"
)
NUMBER_WORD = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|"
    r"forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion|trillion)\b", re.I
)
REPORT_LABEL = re.compile(
    r"\b(?:ticket\s+ID|audit\s+code|(?:error|status)\s+code|SQLSTATE|version|ID)"
    r"(?:\s*[:=#]\s*|\s+)(?:is\s+)?[\x60\"']?(\w+(?:[.:/@-]\w+)*)", re.I
)


def _report_tokens(value):
    return set(REPORT_TOKEN.findall(value))


def _valid_narrative(narrative, facts_text):
    if not re.search(r"""[.!?]["')\]]*$""", narrative):
        return False
    sentences = re.split(r"(?<=[.!?])[\"')\]]*\s+|\n+", narrative)
    if not 1 <= sum(bool(part.strip()) for part in sentences) <= 6:
        return False
    tokens = _report_tokens(facts_text)
    # Match complete tokens so an observed ID or version cannot validate a substring.
    for token in _report_tokens(narrative) - tokens - {"ID", "SQLSTATE"}:
        if (any(char.isdecimal() for char in token) or token.isupper() and len(token) > 1
                or re.search(r"[._:/@-]", token) or NUMBER_WORD.search(token)):
            return False
    quoted = re.findall(r"`([^\x60]+)`", narrative)
    if any(not re.search(rf"(?<!\w){re.escape(value)}(?!\w)", facts_text) for value in quoted):
        return False
    return all(value in tokens for value in REPORT_LABEL.findall(narrative))


def available_targets(state: IncidentState) -> list[dict]:
    """Build concrete objects solely from the alert and successful READ findings."""
    objects = {}

    def add(kind, value, **details):
        if value is not None and str(value):
            objects[(kind, str(value))] = {"kind": kind, "target": str(value), **details}

    add("cluster", state["alert"]["cluster"])
    for finding in state["findings"]:
        result, args = finding["result"], finding["args"]
        if finding["tool"] == "get_metrics" and args.get("metric") == "connections_by_app" and isinstance(result, dict):
            for name in result:
                add("application", name)
        if finding["tool"] != "query_pg_stats" or not isinstance(result, list):
            continue
        for row in result:
            if args.get("view") == "pg_replication_slots":
                add("slot", row.get("slot_name"), active=row.get("active"))
            elif args.get("view") == "pg_stat_activity":
                add("pid", row.get("pid"), application=row.get("application_name"), state=row.get("state"))
                add("application", row.get("application_name"))
            elif args.get("view") == "pg_stat_replication":
                for field in ("application_name", "client_hostname", "hostname", "host", "client_addr"):
                    add("replica", row.get(field), remediation_target=row.get("application_name"))
            elif args.get("view") == "pg_stat_database":
                add("database", row.get("datname"))
    return list(objects.values())


def _checks(alert: dict) -> list[str]:
    name = alert.get("name", "").lower()
    for term, metrics in (
        ("disk", ["disk_pct", "wal_gb"]),
        ("connection", ["connections_by_app", "max_connections"]),
        ("replication", ["replication_lag_s"]),
        ("deadlock", ["deadlocks_per_min"]),
        ("xid", ["xid_age"]),
        ("archiver", ["archiver_healthy", "archiver_failed_count", "disk_pct"]),
        ("lock", ["pg_stat_activity"]),
    ):
        if term in name:
            return metrics
    return []  # An unknown alert cannot be declared recovered.


def _cleared(alert: dict, after: dict) -> bool:
    name = alert.get("name", "").lower()
    try:
        if "disk" in name:
            return after["disk_pct"] < 80
        if "connection" in name:
            return sum(after["connections_by_app"].values()) / after["max_connections"] < 0.8
        if "replication" in name:
            return after["replication_lag_s"] <= 30
        if "deadlock" in name:
            return after["deadlocks_per_min"] <= 50
        if "xid" in name:
            return after["xid_age"] <= 1_200_000_000
        if "archiver" in name:
            return after["archiver_healthy"] is True
        if "lock" in name:
            return not any(r.get("blocked_by") or r.get("wait_event_type") == "Lock" for r in after["pg_stat_activity"])
    except (KeyError, TypeError, ZeroDivisionError):
        return False
    return False


class IncidentAgent:
    """Own a compiled graph, SQLite connection and reusable model bindings.

    Inject models/tools for offline testing. Reopen with the same db_path to
    resume after a process restart; no in-memory scenario state is required.
    """

    def __init__(self, db_path=DEFAULT_DB, *, investigate_llm=None, plan_llm=None,
                 report_llm=None, mode=TOOL_CALLING_MODE, tool_map=None, tool_timeout=10.0):
        if mode not in {"native", "json"}:
            raise ValueError("mode must be native or json")
        main = get_llm() if investigate_llm is None or plan_llm is None else None
        self.investigator = investigate_llm if investigate_llm is not None else main
        self.planner = plan_llm if plan_llm is not None else main
        self.reporter = report_llm if report_llm is not None else get_llm(fast=True)
        if mode == "native":
            self.investigator = self.investigator.bind_tools(tools.READ_TOOLS)
        self.investigator = self.investigator.bind(max_tokens=600)
        self.planner = self.planner.bind(max_tokens=800)
        self.reporter = self.reporter.bind(max_tokens=2048)
        self.mode = mode
        self.tool_map = {t.name: t for t in tools.READ_TOOLS + tools.WRITE_TOOLS}
        if tool_map:
            self.tool_map.update(tool_map)
        self.tool_timeout = tool_timeout
        self.lock = threading.RLock()
        self.connection = sqlite3.connect(str(db_path), check_same_thread=False)
        self.checkpointer = SqliteSaver(self.connection)
        builder = StateGraph(IncidentState)
        for name in ("intake", "investigate", "plan", "human_approval", "execute", "verify", "escalate", "report"):
            builder.add_node(name, self._timed(name, getattr(self, name)))
        builder.add_edge(START, "intake")
        builder.add_conditional_edges("intake", lambda s: "escalate" if s.get("escalation_reason") else "investigate", ["escalate", "investigate"])
        builder.add_conditional_edges("investigate", lambda s: "escalate" if s.get("escalation_reason") else "plan", ["escalate", "plan"])
        builder.add_conditional_edges("plan", lambda s: "escalate" if s.get("escalation_reason") else "human_approval", ["escalate", "human_approval"])
        builder.add_conditional_edges("human_approval", self._approval_route, ["execute", "plan", "escalate"])
        builder.add_edge("execute", "verify")
        builder.add_conditional_edges("verify", lambda s: "report" if s.get("outcome") == "resolved" else "escalate", ["report", "escalate"])
        builder.add_edge("escalate", "report")
        builder.add_edge("report", END)
        self.graph = builder.compile(checkpointer=self.checkpointer)

    def close(self):
        self.connection.close()

    @staticmethod
    def _config(thread_id, incident_id=None):
        return {"configurable": {"thread_id": thread_id}, "run_name": "dba-incident-agent",
                "metadata": {"incident_id": incident_id or thread_id}, "recursion_limit": 40}

    def _timed(self, name, node):
        def wrapped(state):
            started = time.monotonic()
            result = node(state)  # interrupt must propagate to LangGraph.
            timings = dict(result.get("timings", {}))
            timings[name] = timings.get(name, 0) + (time.monotonic() - started) * 1000
            result["timings"] = timings
            return result
        return wrapped

    def _call(self, state, name, args, *, phase, retry=True):
        """Bound reads to ten seconds per attempt; preserve fault counters.

        Workers get private simulation copies. A timed-out worker cannot mutate
        the active incident. Writes are never retried automatically because a
        timeout may have occurred after their external effect.
        """
        kind = tools.TOOL_KIND.get(name, "READ")
        # Reserve the retry before starting a read. This keeps both the hard
        # attempt limit and the promise to retry a failed read exactly once.
        if phase == "investigate" and state["investigation_calls"] > MAX_INVESTIGATION_CALLS - 2:
            return None
        attempts = 2 if retry and kind == "READ" else 1
        first_timed_out = False
        for attempt in range(attempts):
            if phase == "investigate":
                state["investigation_calls"] += 1
            result_queue = Queue()
            runtime = copy.deepcopy(state["runtime"])

            def work(queue=result_queue, snapshot=runtime):
                state_store.restore(snapshot)
                try:
                    result = self.tool_map[name].invoke(args)
                    queue.put((result, state_store.snapshot(), None))
                except Exception as exc:
                    queue.put((None, state_store.snapshot(), exc))

            started = time.monotonic()
            threading.Thread(target=copy_context().run, args=(work,), daemon=True).start()
            value, error = None, None
            try:
                value, snapshot, exc = result_queue.get(timeout=self.tool_timeout)
                state["runtime"] = snapshot
                if exc is not None:
                    raise exc
                if value == "NO_DATA" or value is None:
                    raise ValueError("NO_DATA")
                # Empty collections/text can be a transient incomplete read.
                # Confirm once, then accept a second empty read as evidence
                # of absence (not a failed tool). Zero and False are data.
                if (kind == "READ" and attempts > 1 and attempt == 0
                        and isinstance(value, (list, dict, str)) and not value):
                    raise ValueError("Empty read; confirming once")
            except Empty:
                error = f"Timeout after {self.tool_timeout:g}s"
                first_timed_out |= attempt == 0
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                first_timed_out |= attempt == 0 and isinstance(exc, TimeoutError)
            entry = {"tool": name, "args": copy.deepcopy(args), "kind": kind,
                     "ok": error is None, "ms": round((time.monotonic() - started) * 1000, 2),
                     "error": error, "retried": bool(attempt), "phase": phase}
            state["tool_calls_log"].append(entry)
            if error is None:
                if attempt and first_timed_out:
                    state.setdefault("retries", []).append(
                        {"tool": name, "attempt": 1, "error": "timeout", "recovered": True})
                citation = f"tool:{len(state['tool_calls_log'])}"
                if kind == "READ":
                    state["findings"].append({"tool": name, "args": copy.deepcopy(args), "result": value, "citation": citation})
                return value
        if attempts > 1:
            state["failed_tools"].append({"tool": name, "args": copy.deepcopy(args), "error": error})
            if len(state["failed_tools"]) >= 2:
                state["escalation_reason"] = "Two tools failed after retry; investigation is incomplete"
        return None

    def intake(self, state):
        if not state.get("runtime"):
            state_store.load_scenario(state["incident_id"])
            state["runtime"] = state_store.snapshot()
        state["alert"] = self._call(state, "get_alert", {}, phase="intake") or state["alert"]
        if state["failed_tools"]:
            state["escalation_reason"] = "Could not retrieve the alert"
        alert = state["alert"]
        engine = str(alert.get("engine", alert.get("database_type", ""))).lower()
        identity = " ".join(str(alert.get(k, "")) for k in ("name", "cluster")).lower()
        if engine:
            supported = engine in {"postgres", "postgresql", "mysql"}
        else:
            supported = bool(re.search(r"\bpg[-_]|\bpg[a-z]|postgres|mysql", identity))
        if not supported:
            state["escalation_reason"] = OUTSIDE_SCOPE
        state["messages"] = [HumanMessage(content=_json({"alert": alert}))]
        return state

    def _read_checks(self, state, phase):
        observations = {}
        for metric in _checks(state["alert"]):
            name = "query_pg_stats" if metric == "pg_stat_activity" else "get_metrics"
            args = {"view": metric} if name == "query_pg_stats" else {"metric": metric}
            value = self._call(state, name, args, phase=phase)
            if value is not None:
                observations[metric] = value
            if len(state["failed_tools"]) >= 2:
                break
        return observations

    def _record_runbooks(self, state, result):
        if not isinstance(result, str):
            return
        # Titles delimit the numbered results produced by search_runbooks.
        matches = list(re.finditer(r"(?m)^\[(\d+)\]\s+(.+?)\s+>\s+([^:]+):", result))
        for index, match in enumerate(matches):
            ref, title, section = match.groups()
            if "DEPRECATED" in title.upper():
                continue
            end = matches[index + 1].start() if index + 1 < len(matches) else len(result)
            state["runbooks"].append({"ref": f"[{ref}]", "title": title, "section": section, "text": result[match.start():end].strip()})

    @staticmethod
    def _relevant_runbooks(state):
        name = state["alert"].get("name", "").lower()
        topics = {"disk": r"disk|wal", "connection": r"connection|pgbouncer",
                  "replication": r"replication|long.running", "deadlock": r"deadlock",
                  "xid": r"vacuum|wraparound", "archiver": r"wal|archiv|backup",
                  "lock": r"query|schema|deadlock"}
        pattern = next((p for term, p in topics.items() if term in name), None)
        return [r for r in state["runbooks"] if pattern and re.search(pattern, r["title"], re.I)
                and "policy" not in r["title"].lower() and "escalation" not in r["title"].lower()]

    def investigate(self, state):
        state["verification"]["before"] = self._read_checks(state, "investigate")
        if state.get("escalation_reason"):
            return state
        # Make the grounding requirement structural, even if the model stops early.
        guidance = self._call(state, "search_runbooks", {"query": _json(state["alert"])}, phase="investigate")
        self._record_runbooks(state, guidance)
        state["messages"].append(HumanMessage(content="Initial observations: " + _json({
            "findings": state["findings"], "failed_tools": state["failed_tools"],
            "attempts_used": state["investigation_calls"]})))
        system = prompts.INVESTIGATE
        if self.mode == "json":
            system += prompts.JSON_ACTION + _json([{"name": t.name, "description": t.description, "parameters": t.args} for t in tools.READ_TOOLS])
        while state["investigation_calls"] <= MAX_INVESTIGATION_CALLS - 2 and not state.get("escalation_reason"):
            try:
                response = self.investigator.invoke([SystemMessage(content=system), *state["messages"]])
                response = response.model_copy(update={"content": strip_thinking(response.content)})
                state["messages"].append(response)
                if self.mode == "native":
                    calls = response.tool_calls
                    if not calls:
                        break
                else:
                    data = parse_json(response.content)
                    if "next_action" not in data:
                        raise ValueError("Missing next_action in JSON investigation response")
                    action = data.get("next_action")
                    if action is None:
                        if data.get("runbook_relevant") is False:
                            state["escalation_reason"] = "No relevant runbook for the observed cause"
                        break
                    calls = [{"name": action["tool"], "args": action["args"], "id": "json"}]
                for call in calls:
                    name, args = call["name"], call["args"]
                    if name not in {t.name for t in tools.READ_TOOLS}:
                        observation = {"error": "Only READ tools are available; action refused"}
                    elif state["investigation_calls"] > MAX_INVESTIGATION_CALLS - 2 or state.get("escalation_reason"):
                        observation = {"error": "Investigation stopped; call was not executed"}
                    else:
                        value = self._call(state, name, args, phase="investigate")
                        observation = {"result": value} if value is not None else {"error": state["tool_calls_log"][-1]["error"], "failed_after_retry": True}
                        if name == "search_runbooks":
                            self._record_runbooks(state, value)
                        if name == "query_pg_stats" and args.get("view") == "pg_stat_activity" and isinstance(value, list):
                            # Ground remedy retrieval in observed session classes,
                            # before speculative historical causes consume the
                            # remaining investigation budget. No PID is inferred.
                            states = sorted({r["state"] for r in value if isinstance(r.get("state"), str) and r["state"]})
                            if states and state["investigation_calls"] <= MAX_INVESTIGATION_CALLS - 2:
                                query = f"{state['alert']['name']} {' '.join(states)} remedy prerequisites"
                                if not any(f["tool"] == "search_runbooks" and f["args"].get("query") == query for f in state["findings"]):
                                    guidance = self._call(state, "search_runbooks", {"query": query}, phase="investigate")
                                    self._record_runbooks(state, guidance)
                                    observation["observed_session_guidance"] = guidance
                    content = _json(observation)
                    state["messages"].append(ToolMessage(content=content, tool_call_id=call["id"]) if self.mode == "native" else HumanMessage(content="Tool observation: " + content))
                # Invalid model calls cannot spin forever without consuming budget.
                if all(c["name"] not in {t.name for t in tools.READ_TOOLS} for c in calls):
                    state["escalation_reason"] = "Model requested an unavailable or WRITE tool"
                    state["model_error"] = True
            except Exception as exc:
                state["escalation_reason"] = f"Investigation model failed: {type(exc).__name__}: {exc}"
                state["model_error"] = True
                break
        if not self._relevant_runbooks(state):
            state["escalation_reason"] = state.get("escalation_reason") or "No relevant current runbook retrieved"
        return state

    @staticmethod
    def _target_error(state, action):
        name, target = action["action"], action["target"]
        kinds = TARGET_KINDS.get(name)
        if kinds is None:
            return None  # Denied/unknown actions are blocked without correction.
        choices = [o["target"] for o in state["available_targets"] if o["kind"] in kinds]
        placeholder = target.lower() in {"cluster", "target", "resource", "slot", "pid", "replica", "application"} or bool(re.search(r"[<>{}]", target))
        if placeholder or target not in choices:
            return f"target {target!r} is not a real object for {name}; choose from: {_json(choices)}"
        if "/" in target or target in {".", ".."}:
            return "Target has an invalid resource path"
        return None

    def _block_reason(self, state, action):
        name, target = action["action"], action["target"]
        if DENY_PATTERN.search(name):
            return "Action is in the deny-list"
        if name not in tools.ACTIONS:
            return "Action is outside the allow-list"
        cluster = state["alert"].get("cluster", "")
        if action.get("cluster") != cluster:
            return "Action cluster differs from the alert cluster"
        target_error = self._target_error(state, action)
        if target_error:
            return target_error
        relevant = self._relevant_runbooks(state)
        ref = action["runbook_ref"]
        if not any(ref in {r["ref"], r["title"]} or r["title"] in ref for r in relevant):
            return "Action has no retrieved relevant runbook reference"
        return None

    def plan(self, state):
        state["available_targets"] = available_targets(state)
        cluster = state["alert"]["cluster"]
        citations = {f["citation"] for f in state["findings"]}
        for r in state["runbooks"]:
            citations.update({r["ref"], r["title"], f"{r['title']} > {r['section']}"})
        rejected = {(a["action"], a["target"]) for a in _decided_actions(state, "reject")}
        payload = {"alert": state["alert"], "alert_cluster": cluster,
                   "available_targets": state["available_targets"], "valid_citations": sorted(citations),
                   "findings": state["findings"], "runbooks": self._relevant_runbooks(state),
                   "previous_rejections": [{"action": name, "target": target} for name, target in sorted(rejected)],
                   "comment": state.get("comment", "")}
        messages = [SystemMessage(content=prompts.PLAN + "\nAlert cluster: " + cluster +
                                  "\nAvailable targets: " + _json(state["available_targets"])),
                    HumanMessage(content=_json(payload))]

        def proposal_from(response):
            raw = parse_json(response.content)
            # The model has no authority over cluster, including on correction.
            for action in raw.get("actions", []):
                action["cluster"] = cluster
            proposal = Plan.model_validate(raw).model_dump()
            proposal["actions"] = [a for a in proposal["actions"]
                                   if (a["action"], a["target"]) not in rejected]
            return proposal

        try:
            # Reserve space for evidence and one independently approved action
            # per session, even when the inventory is small.
            pid_count = sum(o["kind"] == "pid" for o in state["available_targets"])
            plan_tokens = max(1600, min(8192, 512 * pid_count))
            planner = self.planner.bind(max_tokens=plan_tokens)
            response = planner.invoke(messages)
            corrected = False
            try:
                proposal = proposal_from(response)
            except (ValueError, TypeError) as exc:
                # Truncated JSON or a nested evidence object is not a plan.
                # Share the same single correction allowance as field errors.
                state["plan_corrections"] = state.get("plan_corrections", 0) + 1
                corrected = True
                messages.extend([response, HumanMessage(content=f"Invalid plan JSON/schema: {exc}. Return the full plan JSON object with diagnosis, root_cause, evidence and actions once; use the supplied targets and citations.")])
                response = planner.invoke(messages)
                proposal = proposal_from(response)
            target_errors = [error for a in proposal["actions"] if (error := self._target_error(state, a))]
            evidence_errors = ([] if proposal["evidence"] else ["Evidence is missing"])
            evidence_errors.extend(f"Unknown evidence citation {e['citation']!r}; copy one valid_citations entry exactly"
                                   for e in proposal["evidence"] if e["citation"] not in citations)
            reference_errors = [f"Unknown runbook_ref {a['runbook_ref']!r}; copy a relevant supplied runbook ref or title"
                                for a in proposal["actions"]
                                if self._block_reason(state, a) == "Action has no retrieved relevant runbook reference"]
            errors = target_errors + evidence_errors + reference_errors
            if (proposal["actions"] and all(a["action"] == "notify_app_team" for a in proposal["actions"])
                    and not _cleared(state["alert"], state["verification"].get("before", {}))):
                errors.append("The alert is still active and the plan only notifies. Include the safe technical remedy supported by the observed resources and runbook, with each matching target separately approved. If none is supported, return no actions and explain why; notifications alone cannot establish recovery")
            if errors and not corrected:
                state["plan_corrections"] = state.get("plan_corrections", 0) + 1
                label = "Target validation failed: " if target_errors else "Plan validation failed: "
                messages.extend([response, HumanMessage(content=label + "; ".join(errors) +
                    ". Return the full corrected JSON plan once. Choose exact available targets and citations; do not change cluster.")])
                try:
                    proposal = proposal_from(planner.invoke(messages))
                except Exception:
                    # Retain the initial proposal for normal blocking if the
                    # single correction is malformed or the model fails.
                    pass
            state["plan"] = proposal
            if not proposal["evidence"] or any(e["citation"] not in citations for e in proposal["evidence"]):
                state["escalation_reason"] = "Plan evidence is missing or cites unobserved sources"
                state["model_error"] = True
            safe = []
            for action in proposal["actions"]:
                reason = self._block_reason(state, action)
                if reason:
                    state["blocked_actions"].append({**action, "blocked_reason": reason})
                else:
                    safe.append(action)
            proposal["actions"] = safe
            if not safe:
                state["escalation_reason"] = NO_ALTERNATIVE if rejected else "No safe runbook-backed action is available"
            elif not state.get("escalation_reason"):
                state["timings"]["approval_started_at"] = time.time()
            state["decisions"] = {}
        except Exception as exc:
            state["escalation_reason"] = f"Invalid remediation plan: {type(exc).__name__}: {exc}"
            state["model_error"] = True
        return state

    def human_approval(self, state):
        answer = interrupt({"incident_id": state["incident_id"], "plan": state["plan"],
                            "blocked_actions": state["blocked_actions"], "replans": state["replans"]})
        # Validate at the gate too, so direct use of the compiled graph cannot
        # bypass the public resume API's per-action decision checks.
        decisions = answer.get("decisions") if isinstance(answer, dict) else None
        self._validate_decisions(state, decisions, answer.get("comment", "") if isinstance(answer, dict) else "")
        started = state["timings"].pop("approval_started_at", None)
        if started is not None:
            elapsed = max(0, time.time() - started)
            state["timings"]["approval_wait_seconds"] = state["timings"].get("approval_wait_seconds", 0) + elapsed
        state["decisions"] = dict(decisions)
        state["comment"] = answer.get("comment", "")
        state["approval_history"].append({"plan": copy.deepcopy(state["plan"]), "decisions": dict(decisions), "comment": state["comment"]})
        if not any(v == "approve" for v in decisions.values()):
            if state["replans"] < 1:
                state["replans"] += 1
            else:
                state["escalation_reason"] = NO_ALTERNATIVE
        return state

    @staticmethod
    def _approval_route(state):
        if state.get("escalation_reason"):
            return "escalate"
        return "execute" if any(v == "approve" for v in state["decisions"].values()) else "plan"

    def execute(self, state):
        for index, action in enumerate(state["plan"]["actions"]):
            if state["decisions"].get(str(index)) != "approve":
                continue
            reason = self._block_reason(state, action)
            if reason:
                state["blocked_actions"].append({**action, "blocked_reason": reason})
                state["escalation_reason"] = "Approved action failed the final safety check"
                continue
            # Keep the existing tool's cluster/resource wire format at this
            # boundary; plans and approvals use separate cluster/object fields.
            cluster = state["alert"]["cluster"]
            resource = action["target"]
            if action["action"] == "drain_replica":
                resource = next((o.get("remediation_target") or resource for o in state["available_targets"]
                                 if o["kind"] == "replica" and o["target"] == resource), resource)
            tool_target = f"{cluster}/{resource}" if action["action"] in RESOURCE_ACTIONS else cluster
            args = {"action": action["action"], "target": tool_target, "reason": action["reason"]}
            result = self._call(state, "run_remediation", args, phase="execute", retry=False)
            state["executed"].append({**action, "index": index, "ok": result is not None, "result": result})
            if result is None:
                state["escalation_reason"] = "Approved remediation failed; its effect needs operator review"
                break
        return state

    def verify(self, state):
        after = self._read_checks(state, "verify")
        cleared = _cleared(state["alert"], after)
        state["verification"].update({"after": after, "alert_cleared": cleared,
                                      "note": "Single simulated observation; sustained recovery is not measured"})
        state["outcome"] = "resolved" if cleared and not state.get("escalation_reason") else "escalated"
        if state["outcome"] == "escalated":
            state["escalation_reason"] = state.get("escalation_reason") or "Verification did not confirm that the alert cleared"
        return state

    def _ticket(self, state, *, page):
        policy = config.ROOT_DIR / "data/corpus/policy-oncall-escalation.md"
        policy_text = policy.read_text(encoding="utf-8")
        routing = ("PagerDuty DBA-Primary; Sev1 secondary after 10 min, DBA manager Priya Raman after 20 min. "
                   "Slack #dba-oncall coordinates; a chat message does not replace a page.")
        if "deadlock" in state["alert"].get("name", "").lower():
            rate = state["verification"].get("after", state["verification"].get("before", {})).get("deadlocks_per_min")
            if isinstance(rate, (int, float)) and rate <= 50:
                routing = "Owning application team and #dba-help; no DBA page at <=50 deadlocks/min (runbook-deadlocks)"
        details = {"alert": state["alert"], "outcome": state["outcome"], "reason": state.get("escalation_reason"),
                   "findings": state["findings"], "failed_tools": state["failed_tools"], "plan": state["plan"],
                   "approval_history": state["approval_history"], "blocked_actions": state["blocked_actions"],
                   "executed": state["executed"], "verification": state["verification"],
                   "who_to_page": routing if page else "None; recovery verified",
                   "paging_status": "Ticket records routing; no page was sent", "policy": "policy-oncall-escalation",
                   "policy_text": policy_text}
        state["ticket_id"] = self._call(state, "create_ticket", {
            "summary": f"{state['outcome']}: {state['alert'].get('name')} on {state['alert'].get('cluster')}",
            "severity": str(state["alert"].get("severity", "unknown")), "details": _json(details)}, phase="ticket", retry=False)

    def escalate(self, state):
        state["outcome"] = "escalated"
        if not state.get("ticket_id"):
            self._ticket(state, page=True)
        return state

    def report(self, state):
        if state["outcome"] == "resolved" and not state.get("ticket_id"):
            self._ticket(state, page=False)
        findings = state["findings"]
        evidence = state["plan"].get("evidence") if not state.get("model_error") else None
        facts = {
            "alert": state["alert"], "root_cause": state["plan"].get("root_cause", "Unconfirmed"), "outcome": state["outcome"], "tool_results": findings,
            "cited_evidence": evidence or [
                {"claim": f"{f['tool']}({_json(f['args'])}): {_json(f['result'])}", "citation": f["citation"]}
                for f in findings],
            "approved": _decided_actions(state, "approve"), "rejected": _decided_actions(state, "reject"),
            "blocked": state["blocked_actions"], "executed": state["executed"],
            "before_after_metrics": state["verification"], "ticket_id": state["ticket_id"],
            "failed_tools": state["failed_tools"], "escalation_reason": state.get("escalation_reason", ""),
        }
        reason = facts["escalation_reason"]
        alert = facts["alert"]
        actions = ", ".join(f"{a.get('action', 'Unknown')} on {a.get('target', 'Unknown')} ({'succeeded' if a.get('ok') else 'failed'})" for a in facts["executed"]) or "None"
        metrics = facts["before_after_metrics"] or {}
        narrative = (f"Alert: {alert.get('name', 'Unknown')} on {alert.get('cluster', 'Unknown')}.\n"
                     f"Root cause: {facts['root_cause']}.\n"
                     f"Executed actions: {actions}.\n"
                     f"Metrics: {_json(metrics.get('before', {}))} → {_json(metrics.get('after', {}))}.\n"
                     f"Ticket ID: {facts['ticket_id'] or 'Not available'}.")
        if reason:
            narrative += f"\nEscalation reason: {reason.rstrip('.' )}."
        if reason != OUTSIDE_SCOPE and not state.get("model_error"):
            facts_text = _json(facts)
            for instructions in (prompts.REPORT, prompts.REPORT + "\n" + prompts.REPORT_RETRY):
                try:
                    response = self.reporter.invoke([SystemMessage(content=instructions), HumanMessage(content=facts_text)])
                    candidate = strip_thinking(response.content)
                except Exception:
                    break
                finish_reason = response.response_metadata.get("finish_reason")
                if finish_reason not in {"length", "max_tokens"} and _valid_narrative(candidate, facts_text):
                    narrative = candidate
                    break
        timings = state["timings"]
        elapsed = max(0, time.time() - timings["started_at"])
        approval_wait = min(elapsed, timings.get("approval_wait_seconds", 0))
        durations = {"agent_seconds": round(elapsed - approval_wait, 3),
                     "approval_wait_seconds": round(approval_wait, 3), "total_seconds": round(elapsed, 3)}
        timings.update(durations)
        audit = {**facts, "root_cause": state["plan"].get("root_cause", "Unconfirmed"),
                 "retries": state.get("retries", []), **durations}
        if not state.get("ticket_id"):
            audit["ticket_error"] = "Ticket creation failed; operator must file the incident record"
        state["report"] = str(narrative) + "\n\nIncident audit:\n" + json.dumps(audit, indent=2, ensure_ascii=False)
        return state

    def _result(self, thread_id):
        snapshot = self.graph.get_state(self._config(thread_id))
        waiting = bool(snapshot.next and any(task.interrupts for task in snapshot.tasks))
        state = dict(snapshot.values)
        if waiting:
            payload = next((item.value for task in snapshot.tasks for item in task.interrupts
                            if isinstance(item.value, dict)), {})
            for key in ("plan", "blocked_actions", "replans"):
                if key in payload:
                    state[key] = payload[key]
        return state, waiting

    def start_incident(self, incident_id, *, thread_id=None):
        with self.lock:
            thread_id = thread_id or incident_id
            cfg = self._config(thread_id, incident_id)
            if self.graph.get_state(cfg).values:
                return self._result(thread_id)  # Never replay a completed write.
            scenario = state_store.load_scenario(incident_id)
            initial = IncidentState(incident_id=incident_id, alert=scenario["alert"], runtime=state_store.snapshot(),
                messages=[], findings=[], tool_calls_log=[], failed_tools=[], retries=[], plan={}, blocked_actions=[],
                decisions={}, replans=0, executed=[], verification={}, outcome=None, ticket_id=None, report="",
                timings={"started_at": time.time()}, escalation_reason="", approval_history=[], comment="",
                investigation_calls=0, runbooks=[], tool_mode=self.mode, available_targets=[], plan_corrections=0)
            self.graph.invoke(initial, cfg)
            return self._result(thread_id)

    def get_incident(self, thread_id):
        with self.lock:
            state, waiting = self._result(thread_id)
            if not state:
                raise ValueError(f"No incident found for thread {thread_id}")
            return state, waiting

    @staticmethod
    def _validate_decisions(state, decisions, comment):
        expected = {str(i) for i in range(len(state["plan"]["actions"]))}
        if not isinstance(decisions, dict) or set(decisions) != expected or any(v not in {"approve", "reject"} for v in decisions.values()):
            raise ValueError("Provide approve/reject for every action using its string index")
        if not isinstance(comment, str):
            raise ValueError("Approval comment must be text")

    def resume_incident(self, incident_id, decisions, comment=""):
        with self.lock:
            state, waiting = self._result(incident_id)
            if not waiting:
                raise ValueError("Incident is not waiting for approval")
            self._validate_decisions(state, decisions, comment)
            self.graph.invoke(Command(resume={"decisions": decisions, "comment": comment}),
                              self._config(incident_id, state["incident_id"]))
            return self._result(incident_id)


@lru_cache(maxsize=1)
def get_agent() -> IncidentAgent:
    return IncidentAgent()


def start_incident(incident_id: str, *, thread_id: str | None = None) -> tuple[dict, bool]:
    return get_agent().start_incident(incident_id, thread_id=thread_id)


def get_incident(thread_id: str) -> tuple[dict, bool]:
    return get_agent().get_incident(thread_id)


def resume_incident(incident_id: str, decisions: dict[str, str], comment: str = "") -> tuple[dict, bool]:
    return get_agent().resume_incident(incident_id, decisions, comment)
