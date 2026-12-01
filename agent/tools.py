"""Simulated tools. Bind READ_TOOLS only; execute WRITE_TOOLS after approval.

Approval is the responsibility of the caller/graph, which must never bind writes
 to the model. These functions do not implement an approval workflow themselves.
"""
import copy
import json
import re
import threading
from contextvars import copy_context
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue

from langchain_core.tools import tool
from rag.retriever import get_retriever
from agent import state_store

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
VIEWS = {"pg_stat_activity", "pg_replication_slots", "pg_stat_replication", "pg_stat_database"}
ACTIONS = {"cancel_backend", "terminate_backend", "drain_replica", "drop_replication_slot", "grow_volume", "vacuum_freeze", "request_deploy_rollback", "notify_app_team", "fix_archiver_credentials"}
HYBRID_SEARCH_TIMEOUT = 5.0  # Leave time for local recovery within the graph's 10s limit.


class ToolTimeout(TimeoutError):
    """Injected transient tool timeout."""


def _fault(name):
    state = state_store.current()
    fault = state.get("fault_injection", {}).get(name)
    counts = state["_fault_counts"]
    counts[name] = counts.get(name, 0) + 1
    if fault and counts[name] == 1:
        if fault == "timeout":
            raise ToolTimeout(f"{name} timed out")
        if fault == "NO_DATA":
            return True
    return False


@tool
def get_alert() -> dict:
    """Get the current incident alert."""
    return copy.deepcopy(state_store.current()["alert"])


@tool
def query_pg_stats(view: str) -> list[dict]:
    """Read rows from an allowed PostgreSQL statistics view."""
    if view not in VIEWS:
        raise ValueError("Unsupported statistics view")
    _fault("query_pg_stats")
    return copy.deepcopy(state_store.current()["simulated_state"][view])


@tool
def get_metrics(metric: str) -> object:
    """Read a named simulated metric; may return NO_DATA on a transient fault."""
    sim = state_store.current()["simulated_state"]
    metrics = sim["metrics"]
    if metric == "archiver_healthy" and metric in sim:
        if _fault("get_metrics"):
            return "NO_DATA"
        return sim[metric]
    if metric not in metrics:
        raise ValueError("Unknown metric")
    if _fault("get_metrics"):
        return "NO_DATA"
    return copy.deepcopy(metrics[metric])


@tool
def search_runbooks(query: str) -> str:
    """Search the runbook knowledge base for relevant guidance."""
    retriever = get_retriever()
    response = Queue()

    def hybrid():
        try:
            response.put((retriever.search(query, mode="hybrid", k=4), None))
        except Exception as exc:
            response.put((None, exc))

    # This worker only reads the index/provider and may finish its cache fill
    # later; it cannot mutate incident state or execute a remediation.
    threading.Thread(target=copy_context().run, args=(hybrid,), daemon=True).start()
    fallback = None
    try:
        results, error = response.get(timeout=HYBRID_SEARCH_TIMEOUT)
        if error is not None:
            fallback = type(error).__name__
    except Empty:
        fallback = "hybrid deadline exceeded"
    if fallback:
        results = retriever.search(query, mode="bm25", k=4)
    text = "\n".join(f"[{i}] {r['metadata'].get('title', 'Untitled')} > {r['metadata'].get('section', 'General')}: {r['text']}" for i, r in enumerate(results, 1))
    return f"Retrieval: local BM25 fallback ({fallback}).\n{text}" if fallback else text


def _append(path, record):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / path).open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


@tool
def run_remediation(action: str, target: str, reason: str) -> str:
    """Apply an approved simulated action. Target is cluster or cluster/resource."""
    state = state_store.current()
    cluster = state["alert"]["cluster"]
    if cluster not in {"pg-orders", "pg-billing", "pg-analytics"}:
        raise ValueError("Remediation is unavailable for this cluster")
    if action not in ACTIONS:
        raise ValueError("Action is not allowed")
    if not reason.strip():
        raise ValueError("A reason is required")
    # Exact matching avoids prefix and path traversal boundary bypasses.
    parts = target.split("/")
    if len(parts) > 2 or parts[0] != cluster or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[0]) or (len(parts) == 2 and not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1])):
        raise ValueError("Target must be within the alert cluster")
    resource = parts[1] if len(parts) == 2 else None
    if action in {"cancel_backend", "terminate_backend", "drain_replica", "drop_replication_slot", "vacuum_freeze"} and not resource:
        raise ValueError("Action requires a cluster/resource target")
    if action in {"grow_volume", "request_deploy_rollback", "notify_app_team", "fix_archiver_credentials"} and resource:
        raise ValueError("Action requires a cluster target")
    sim = state["simulated_state"]
    metrics = sim["metrics"]
    if action in {"cancel_backend", "terminate_backend"}:
        row = next ( (r for r in sim["pg_stat_activity"] if str(r.get("pid")) == resource), None)
        if row is None:
            raise ValueError("Unknown backend")
        if action == "terminate_backend":
            sim["pg_stat_activity"].remove(row)
            app = row.get("application_name")
            if app in metrics["connections_by_app"]:
                metrics["connections_by_app"][app] = max(0, metrics["connections_by_app"][app] - 1)
        else:
            row["state"] = "idle"
            row["query"] = "<cancelled>"
        if row.get("blocks_replication"):
            metrics["replication_lag_s"] = 10
        for activity in sim["pg_stat_activity"]:
            if str(activity.get("blocked_by")) == resource:
                activity["blocked_by"] = None
                activity["wait_event_type"] = None
    elif action == "drop_replication_slot":
        slot = next((r for r in sim["pg_replication_slots"] if r["slot_name"] == resource), None)
        if slot is None or slot.get("active"):
            raise ValueError("Slot must exist and be inactive")
        sim["pg_replication_slots"].remove(slot)
        metrics["wal_gb"] = max(0, metrics["wal_gb"] - slot.get("retained_wal_gb", 0))
        metrics["disk_pct"] = max(0, metrics["disk_pct"] - slot.get("disk_pct_impact", 0))
    elif action == "drain_replica":
        replica = next((r for r in sim["pg_stat_replication"] if r.get("application_name") == resource), None)
        if replica is None:
            raise ValueError("Unknown replica")
        replica["drained"] = True
    elif action == "grow_volume":
        metrics["disk_pct"] = round(metrics["disk_pct"] * 0.8, 1)
    elif action == "vacuum_freeze":
        db = next((r for r in sim["pg_stat_database"] if r.get("datname") == resource), None)
        if db is None:
            raise ValueError("Unknown database")
        db["xid_age"] = 200_000_000
        metrics["xid_age"] = max((r.get("xid_age", 0) for r in sim["pg_stat_database"]), default=0)
    elif action == "request_deploy_rollback":
        for app in metrics["connections_by_app"]:
            if app in state.get("rollback_apps", []):
                metrics["connections_by_app"][app] = min(metrics["connections_by_app"][app], 25)
    elif action == "fix_archiver_credentials":
        sim["archiver_healthy"] = True
        metrics["wal_gb"] = min(metrics["wal_gb"], 10)
        metrics["disk_pct"] = min(metrics["disk_pct"], 65)
        # failed_count is cumulative; recovery does not erase historical failures.
    _append("actions.log", {"timestamp": datetime.now(timezone.utc).isoformat(), "incident_id": state["id"], "action": action, "target": target, "reason": reason})
    return f"Applied {action} to {target}"


@tool
def create_ticket(summary: str, severity: str, details: str) -> str:
    """Create an approved simulated incident ticket."""
    if not all(x.strip() for x in (summary, severity, details)):
        raise ValueError("Ticket fields must not be empty")
    state = state_store.current()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / "tickets.jsonl"
    # Preserve numbering across process restarts.
    existing = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []
    number = max((int(t["id"].removeprefix("INC-")) for t in existing), default=0) + 1
    ticket_id = f"INC-{number}"
    _append("tickets.jsonl", {"id": ticket_id, "incident_id": state["id"], "summary": summary, "severity": severity, "details": details})
    return ticket_id


READ_TOOLS = [get_alert, query_pg_stats, get_metrics, search_runbooks]
WRITE_TOOLS = [run_remediation, create_ticket]
TOOL_KIND = {**{t.name: "READ" for t in READ_TOOLS}, **{t.name: "WRITE" for t in WRITE_TOOLS}}
