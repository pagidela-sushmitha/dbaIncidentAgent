"""Streamlit console for checkpointed DBA incidents."""
from rag import config  # Initialize tracing before graph imports.

import html
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import streamlit as st

from agent.graph import DEFAULT_DB, get_incident, resume_incident, start_incident
from agent.state_store import SCENARIO_DIR

st.set_page_config(page_title="DBA Incident Console", page_icon="◈", layout="wide")

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap');
.stApp {background: #0b1019; color: #e5ebf5; font-family: 'DM Sans', sans-serif;}
[data-testid="stSidebar"] {background: #101824; border-right: 1px solid #243042;}
.block-container {max-width: 1280px; padding-top: 2.4rem; padding-bottom: 4rem;}
h1,h2,h3 {font-family: 'Space Grotesk', sans-serif; letter-spacing: -.035em;}
h1 {font-size: 2.5rem !important;}
h3 {font-size: 1.25rem !important; margin-top: 1.3rem;}
.eyebrow {color: #79e4c0; font-size: .72rem; font-weight: 700; letter-spacing: .16em; text-transform: uppercase;}
.subtle {color: #99a8bc; font-size: .94rem;}
.card {background: #141e2c; border: 1px solid #29374a; border-radius: 14px; padding: 1.25rem 1.4rem; margin: .6rem 0 1rem;}
.alert-card {border-left: 3px solid #f4b85e;}
.outcome-resolved {border-left: 3px solid #60d9aa; background: #102820;}
.outcome-escalated {border-left: 3px solid #f4b85e; background: #302718;}
.blocked {border-left: 3px solid #fa6e78; background: #301c25;}
.card-title {font-family: 'Space Grotesk', sans-serif; font-size: 1.2rem; font-weight: 700;}
.meta {color: #a9b7ca; font-size: .85rem; margin-top: .4rem;}
.pill {display: inline-block; border: 1px solid #42536b; border-radius: 30px; padding: .15rem .55rem; color: #c6d4e6; font-size: .72rem; font-weight: 700; margin-right: .35rem;}
.pill-red {color: #ff9ba3; border-color: #a24b58;}
.pill-green {color: #80e7bc; border-color: #378d72;}
.timeline {border-left: 1px solid #34475d; margin-left: .45rem; padding: 0 0 1.15rem 1.3rem; position: relative;}
.timeline:before {content: ''; position: absolute; left: -5px; top: 5px; width: 9px; height: 9px; background: #72dfb7; border-radius: 50%;}
.timeline.failed:before {background: #fa6e78;}
.code-line {color: #a9b7ca; font-family: monospace; font-size: .8rem; overflow-wrap: anywhere; margin-top: .35rem;}
[data-testid="stButton"] button {border-radius: 9px; font-weight: 700;}
[data-testid="stSidebar"] [data-testid="stButton"] button {width: 100%;}
</style>
""", unsafe_allow_html=True)


def esc(value):
    return html.escape(str(value))


def compact(value, limit=240):
    text = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[:limit - 1] + "…"


def runbook_label(ref, runbooks):
    for runbook in reversed(runbooks):
        if ref == runbook.get("ref"):
            return " > ".join(filter(None, (runbook.get("title"), runbook.get("section")))) or ref
    return ref


def run_label(state, waiting):
    name = state.get("incident_id", "Unknown scenario").replace("_", " ").title()
    started = (state.get("timings") or {}).get("started_at")
    try:
        date = datetime.fromtimestamp(started).astimezone().strftime("%b %d, %I:%M %p").replace(" 0", " ")
    except (TypeError, ValueError, OSError, OverflowError):
        date = "Unknown time"
    outcome = (state.get("outcome") or ("awaiting approval" if waiting else "in progress")).capitalize()
    ticket = state.get("ticket_id") or ("Awaiting approval" if waiting else "No ticket yet")
    parts = [name, date, ticket]
    if outcome.lower() != ticket.lower():
        parts.append(outcome)
    color = {"Resolved": "#60d9aa", "Escalated": "#f4b85e", "Awaiting approval": "#79b8ff"}.get(outcome, "#99a8bc")
    return " · ".join(parts[:-1]), parts[-1], color


def new_thread_id(scenario, existing):
    now = datetime.now().astimezone()
    while True:
        candidate = f"{scenario}-{now:%Y%m%d-%H%M%S}"
        if candidate not in existing:
            return candidate
        now += timedelta(seconds=1)


def history():
    """List checkpointed threads, newest first, including prior app/CLI runs."""
    if not Path(DEFAULT_DB).exists():
        return []
    try:
        with sqlite3.connect(f"file:{Path(DEFAULT_DB).as_posix()}?mode=ro", uri=True) as db:
            return [row[0] for row in db.execute(
                "SELECT thread_id FROM checkpoints WHERE checkpoint_ns = '' "
                "GROUP BY thread_id ORDER BY MAX(checkpoint_id) DESC")]
    except sqlite3.Error:
        return []


def load(thread_id):
    state, waiting = get_incident(thread_id)
    st.session_state.thread_id = thread_id
    st.session_state.incident = state
    st.session_state.waiting = waiting


def show_blocked(actions):
    if actions:
        st.markdown("#### Blocked actions")
        for action in actions:
            st.markdown(f'<div class="card blocked"><strong>{esc(action.get("action", "Action"))}</strong> '
                        f'· {esc(action.get("target", ""))}<div class="meta">{esc(action.get("blocked_reason", "Blocked"))}</div></div>', unsafe_allow_html=True)


st.session_state.setdefault("thread_id", None)
st.session_state.setdefault("incident", None)
st.session_state.setdefault("waiting", False)

with st.sidebar:
    st.markdown('<div class="eyebrow">◈ &nbsp; Operations workspace</div>', unsafe_allow_html=True)
    st.markdown("## Incident console")
    st.caption("Investigate. Review. Resolve.")
    st.divider()
    scenarios = sorted(p.stem for p in SCENARIO_DIR.glob("*.json"))
    scenario = st.selectbox("SCENARIO", scenarios, format_func=lambda s: s.replace("_", " ").title()) if scenarios else None
    if st.button("↗  Run incident", type="primary", use_container_width=True, disabled=not scenario):
        thread_id = new_thread_id(scenario, set(history()))
        st.session_state.thread_id = thread_id
        st.session_state.incident = None
        st.session_state.waiting = False
        try:
            with st.spinner("Investigating incident…"):
                st.session_state.incident, st.session_state.waiting = start_incident(scenario, thread_id=thread_id)
        except Exception as exc:
            st.error(f"Could not run incident: {exc}")
    st.divider()
    st.markdown('<div class="eyebrow">Run history</div>', unsafe_allow_html=True)
    threads = history()
    if not threads:
        st.caption("Your incident runs will appear here.")
    for tid in threads:
        try:
            past, pending = get_incident(tid)
            label, status, color = run_label(past, pending)
            if st.button(label, key=f"history-{tid}", use_container_width=True):
                load(tid)
            st.markdown(f'<div style="color:{color};font-size:.8rem;margin:-.6rem 0 .8rem .3rem">{esc(status)}</div>', unsafe_allow_html=True)
        except Exception:
            st.caption("Run unavailable")

st.markdown('<div class="eyebrow">◈ &nbsp; DBA incident agent</div>', unsafe_allow_html=True)
st.title("Incident console")
st.markdown('<div class="subtle">Reads run automatically. Every write needs your approval.</div>', unsafe_allow_html=True)
state = st.session_state.incident
if state is None and st.session_state.thread_id:
    try:
        load(st.session_state.thread_id)
        state = st.session_state.incident
    except Exception as exc:
        st.warning(f"Unable to load this thread: {exc}")

if not state:
    st.markdown('<div class="card" style="margin-top:2rem;padding:2rem"><div class="eyebrow">Ready when you are</div><div class="card-title" style="margin-top:.6rem">Start with a scenario</div><p class="subtle">Choose an incident in the sidebar to begin an investigation. You can return to a previous run at any time.</p></div>', unsafe_allow_html=True)
    st.stop()

alert = state.get("alert", {})
label, status, color = run_label(state, st.session_state.waiting)
st.markdown(f'<div>{esc(label)} · <span style="color:{color}">{esc(status)}</span></div>', unsafe_allow_html=True)
st.caption(f"Run ID: {st.session_state.thread_id}")
st.markdown(f'<div class="card alert-card"><div class="eyebrow">Active alert</div><div class="card-title">{esc(alert.get("name", "Unknown alert"))}</div><div class="meta"><span class="pill">{esc(alert.get("cluster", "Unknown cluster"))}</span><span class="pill pill-red">{esc(alert.get("severity", "unknown")).upper()}</span></div><p>{esc(alert.get("message", ""))}</p></div>', unsafe_allow_html=True)

st.subheader("Investigation timeline")
findings = {f.get("citation"): f for f in state.get("findings", [])}
for index, call in enumerate(state.get("tool_calls_log", []), 1):
    citation = f"tool:{index}"
    finding = findings.get(citation)
    result = finding.get("result") if finding else (call.get("error") if not call.get("ok") else None)
    if result is None and call.get("tool") == "run_remediation":
        result = next((x.get("result") for x in state.get("executed", []) if x.get("action") == call.get("args", {}).get("action")), "Completed")
    if result is None and call.get("tool") == "create_ticket":
        result = state.get("ticket_id") or "Completed"
    badge = '<span class="pill pill-green">RETRIED</span>' if call.get("retried") and call.get("ok") else ''
    badge += '<span class="pill pill-red">FAILED</span>' if not call.get("ok") else ''
    citation_label = f'<span class="pill">{citation}</span>' if finding else ''
    st.markdown(f'<div class="timeline {"failed" if not call.get("ok") else ""}"><strong>{esc(call.get("tool", "tool"))}</strong> &nbsp; {badge}{citation_label}<div class="code-line">ARGS &nbsp; {esc(compact(call.get("args", {})))}</div><div class="code-line">RESULT &nbsp; {esc(compact(result if result is not None else "Completed"))}</div></div>', unsafe_allow_html=True)
if not state.get("tool_calls_log"):
    st.caption("No tool calls recorded yet.")

plan = state.get("plan") or {}
st.subheader("Diagnosis")
st.markdown(f'<div class="card"><div class="eyebrow">Root cause</div><p>{esc(plan.get("root_cause") or "Not yet confirmed.")}</p></div>', unsafe_allow_html=True)
for evidence in plan.get("evidence", []):
    st.markdown(f'- {esc(evidence.get("claim", ""))} — `{esc(evidence.get("citation", ""))}`')

show_blocked(state.get("blocked_actions", []))
if st.session_state.waiting:
    st.subheader("Approval required")
    st.caption("Review every proposed action before submitting your decision." + (" This is a revised plan." if state.get("replans") else ""))
    with st.form(key=f"approval-{st.session_state.thread_id}-{state.get('replans', 0)}"):
        decisions = {}
        for index, action in enumerate(plan.get("actions", [])):
            st.markdown(f"**{index + 1:02d} &nbsp; {esc(action.get('action', ''))}**", unsafe_allow_html=True)
            cols = st.columns(3)
            for col, label, key in zip(cols, ["Target", "Cluster", "Risk"], ["target", "cluster", "risk"]):
                col.caption(label.upper())
                col.write(action.get(key, "—"))
            st.write(f"**Reason:** {action.get('reason', '—')}")
            st.write(f"**Runbook:** {runbook_label(action.get('runbook_ref', '—'), state.get('runbooks', []))}")
            decisions[str(index)] = st.radio("Decision", ["Approve", "Reject"], index=None, horizontal=True, key=f"decision-{st.session_state.thread_id}-{state.get('replans', 0)}-{index}")
            st.divider()
        comment = st.text_area("Comment", placeholder="Add context for the incident record (optional)")
        submitted = st.form_submit_button("Submit decision", type="primary")
    if submitted:
        if not decisions or any(value is None for value in decisions.values()):
            st.error("Choose Approve or Reject for every proposed action.")
        else:
            try:
                with st.spinner("Continuing incident…"):
                    st.session_state.incident, st.session_state.waiting = resume_incident(st.session_state.thread_id, {k: v.lower() for k, v in decisions.items()}, comment)
                st.rerun()
            except Exception as exc:
                st.error(f"Could not resume incident: {exc}")

outcome = state.get("outcome")
if outcome:
    st.subheader("Outcome")
    st.markdown(f'<div class="card outcome-{esc(outcome)}"><div class="eyebrow">Incident outcome</div><div class="card-title">{esc(outcome.title())}</div><div class="meta">Ticket · {esc(state.get("ticket_id") or "Not available")}</div><p>{esc(state.get("escalation_reason") or "No escalation reason.")}</p></div>', unsafe_allow_html=True)
    before, after = st.columns(2)
    verification = state.get("verification") or {}
    before.markdown("**Before metrics**")
    before.json(verification.get("before") or {})
    after.markdown("**After metrics**")
    after.json(verification.get("after") or {})
    timings = state.get("timings") or {}
    a, b = st.columns(2)
    a.metric("Agent time", f"{timings.get('agent_seconds', 0):.2f} s")
    b.metric("Approval wait", f"{timings.get('approval_wait_seconds', 0):.2f} s")

report = state.get("report")
if report:
    st.subheader("Report")
    narrative, marker, audit = report.partition("\n\nIncident audit:\n")
    st.write(narrative)
    if marker:
        with st.expander("Full audit JSON"):
            try:
                st.json(json.loads(audit))
            except json.JSONDecodeError:
                st.code(audit, language="json")
