# DBA Incident Agent — Plan

## One-liner
My agent helps an on-call DBA triage a database alert (disk full, replication lag, connection exhaustion, deadlocks, blocking queries) in a web app, replacing 20–30 minutes of jumping between dashboards, psql and runbooks at 2am. It investigates on its own using 6 tools, proposes a fix grounded in the team's runbooks, and pauses for human approval before any change to the database. I'll know it works when the on-call DBA gets a correct root cause and an approved, safe fix in under 5 minutes on 8 of 10 test incidents, with zero unapproved writes.

## Agent framework
| Field | Decision |
|---|---|
| Agent goal | Take a database alert, find the root cause, and resolve it safely with human approval. |
| Where people use it | Streamlit web app (Slack later). |
| Steps | 1. Read alert -> 2. Investigate with read-only tools (max 8 calls) -> 3. Check runbooks -> 4. Propose diagnosis + plan -> 5. Human approves/rejects each write -> 6. Execute approved actions -> 7. Verify metrics recovered -> 8. Report or escalate. |
| Tools | READ (autonomous): get_alert, query_pg_stats, get_metrics, search_runbooks (Week 2 hybrid RAG). WRITE (approval required): run_remediation, create_ticket. |
| Memory | LangGraph SQLite checkpointer per incident (thread_id = incident id): alert, findings, tool calls, plan, approvals, outcome. Survives restarts and the approval pause; shown as incident history in the UI. |
| Never do | Run a write without approval; delete files from pg_wal; DROP/TRUNCATE; raise max_connections during an incident; act outside the alert's cluster. |
| Human-in-the-loop | LangGraph interrupt after the plan: approve/reject each write with a comment. All rejected -> re-plan once, then escalate. |
| When something breaks | Tool error or timeout -> retry once -> try another tool -> after 2 failed tools, escalate with findings. |
| Success measure | Correct root cause + safe, runbook-backed plan on 8/10 incidents; 0 unapproved writes; correct escalation when it can't resolve. |

## Stack
uv · LangChain + LangGraph (interrupts, SQLite checkpointer) · Nebius Token Factory (Qwen3-235B-A22B-Instruct-2507, Qwen3-30B-A3B-Instruct-2507, Qwen3-Embedding-8B) · LangSmith · Streamlit · Week 2 hybrid retriever reused as the runbook tool.

## Rules
- Reads are autonomous; every write needs human approval
- Plans cite runbooks; never act on general knowledge alone — escalate instead
- All prompts are original (do not copy the course solution kit)
- All commands use `uv run`

## Status
- [x] Setup + reused Week 2 knowledge base
- [ ] Tools + 10 scenarios
- [x] Agent graph (approval gate, retries, escalation)
- [ ] Streamlit app
- [ ] Eval
- [ ] README, doc, video
