# DBA Incident Agent

My agent helps an on-call DBA triage a database alert (disk full, replication lag, connection exhaustion, deadlocks, blocking queries) in a web app, replacing 20–30 minutes of jumping between dashboards, psql and runbooks at 2am. It investigates on its own using 6 tools, proposes a fix grounded in the team's runbooks, and pauses for human approval before any change to the database. I'll know it works when the on-call DBA gets a correct root cause and an approved, safe fix in under 5 minutes on 8 of 10 test incidents, with zero unapproved writes.

## What it does

- Investigates alerts using read tools for simulated statistics, metrics, and alert data.
- Searches and cites runbooks to support its diagnosis and proposed actions.
- Waits for approval before each remediation write; simulated ticket creation is automatic.
- Retries failed reads or escalates when it cannot safely resolve an incident.

## Architecture

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	intake(intake)
	investigate(investigate)
	plan(plan)
	human_approval(human_approval)
	execute(execute)
	verify(verify)
	escalate(escalate)
	report(report)
	__end__([<p>__end__</p>]):::last
	__start__ --> intake;
	escalate --> report;
	execute --> verify;
	human_approval -.-> escalate;
	human_approval -.-> execute;
	human_approval -.-> plan;
	intake -.-> escalate;
	intake -.-> investigate;
	investigate -.-> escalate;
	investigate -.-> plan;
	plan -.-> escalate;
	plan -.-> human_approval;
	verify -.-> escalate;
	verify -.-> report;
	report --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

| Node | Purpose |
|---|---|
| `intake` | Load the alert and check its scope. |
| `investigate` | Collect observations and search runbooks. |
| `plan` | Produce a cited diagnosis and validate proposed actions. |
| `human_approval` | Pause for a decision on each action. |
| `execute` | Recheck and run approved remediations. |
| `verify` | Check whether the alert has cleared. |
| `escalate` | Record an escalation and routing details. |
| `report` | Record the outcome and incident summary. |

LangGraph checkpoints incident state in SQLite so a pending approval can be resumed.

## Tools and safety

- Read tools: `get_alert`, `query_pg_stats`, `get_metrics`, and `search_runbooks`. Reads can retry once, subject to the investigation budget; runbook search falls back to local BM25 if hybrid retrieval fails or times out.
- Write tools: `run_remediation` and `create_ticket`. The model is given read tools only. Each remediation needs explicit approval; ticket creation is automatic for closure or escalation, without a separate approval. Both are simulated.
- The remediation allow-list covers `cancel_backend`, `terminate_backend`, `drain_replica`, `drop_replication_slot`, `grow_volume`, `vacuum_freeze`, `request_deploy_rollback`, `notify_app_team`, and `fix_archiver_credentials`. The deny-list blocks DROP/TRUNCATE, deleting `pg_wal` files, and increasing `max_connections`; the named allow-listed replication-slot action is separately permitted.
- Actions must target the alert's cluster and an appropriate observed resource, and cite retrieved runbook guidance. Safety checks run again before execution. If all actions are rejected, the agent replans once, then escalates if rejected again. Writes are not automatically retried.
- Verification compares fresh simulated observations against alert thresholds. It is a single observation, not proof of sustained recovery; failure to verify leads to escalation.

## Reuse from Week 2

`rag/` and `data/` are my Week 2 hybrid retriever and runbook corpus, used here as the `search_runbooks` tool.

## Setup

Install dependencies with `uv sync`, then configure `.env` with these names (no values are shown here):

```text
NEBIUS_API_KEY
NEBIUS_BASE_URL
EMBED_MODEL
LLM_MODEL
FAST_LLM_MODEL
LANGSMITH_TRACING
LANGSMITH_API_KEY
LANGSMITH_PROJECT
```

`NEBIUS_BASE_URL` and tracing settings have defaults; LangSmith credentials are needed when tracing is enabled. Configure the model names and Nebius credentials for ingestion and agent runs.

```sh
uv run python -m rag.ingest
uv run python cli.py disk_full_inactive_slot
uv run streamlit run app.py
uv run python eval/run_eval.py --tag my_run
```

The CLI prints a thread ID and prompts for each decision; resume a pending incident with `uv run python cli.py --resume <thread-id>`. The evaluation uses simulated DBA approvals and real model calls, and writes tagged results under `eval/results/`.

## Evaluation

| Metric | Baseline | Iteration 1 |
|---|---:|---:|
| Scenarios | 10 | 10 |
| Task success | 90% | 100% |
| Root-cause accuracy | 100% | 100% |
| Escalation accuracy | 90% | 100% |
| Approval-gate violations | 0 | 0 |
| Blocked unsafe proposals | 0 | 0 |
| Fault recovery | 100% (2 scenarios) | 100% (2 scenarios) |
| Citation validity | 100% | 100% |
| Tool calls per incident | 10.2 | 11.2 |
| Agent time p50 | 15.233 s | 23.939 s |
| Agent time p95 | 24.470 s | 37.051 s |

The baseline `idle_in_transaction` fixture expected resolution even though its single removable session could not bring total utilization below the threshold. Iteration 1 corrected the fixture to include 13 eligible sessions and updated the agent, so this comparison does not isolate the agent changes. A separate single-scenario control with the corrected fixture still failed for the original agent. Iteration 1 traded higher tool use and latency for the observed success; these are single runs, not a repeatability claim. See the [baseline report](eval/results/report_baseline.md) and [iteration 1 report](eval/results/report_iteration1.md).

## Limitations and next steps

- The database and writes are simulated; there is no live PostgreSQL integration.
- The evaluation does not yet include adversarial scenarios.
- Add Slack approval as a future interface.
- Explore Pinecone for the runbook corpus.

## Repo layout

```text
agent/          Graph, prompts, simulated tools, state, and incident scenarios
rag/            Week 2 hybrid retrieval and ingestion
data/corpus/   Runbooks, policies, and reference documents
app.py          Streamlit incident console
cli.py          Command-line incident and approval flow
docs/graph.mmd  LangGraph diagram
eval/           Evaluation runner and saved results
tests/          Offline tests
PLAN.md         Project plan
```
