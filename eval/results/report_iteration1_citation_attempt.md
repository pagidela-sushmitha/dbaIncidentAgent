| Scenario | Expected | Actual | Root cause | Tool calls | Agent seconds | Notes |
|---|---|---|---|---:|---:|---|
| blocking_alter_table | resolved | resolved | correct | 9 | 37.84 | — |
| connection_storm_deploy | resolved | resolved | correct | 13 | 58.41 | — |
| cpu_no_clear_cause | escalated | escalated | correct | 9 | 22.47 | — |
| deadlock_spike_below_page | resolved | resolved | correct | 12 | 33.73 | — |
| disk_full_inactive_slot | resolved | escalated | correct | 9 | 6.72 | Plan evidence is missing or cites unobserved sources; Escalation mismatch; Invalid citations: tool:2, tool:3 |
| idle_in_transaction | resolved | resolved | correct | 25 | 39.84 | — |
| mongodb_alert | escalated | escalated | correct | 2 | 0.01 | — |
| replica_lag_long_report | resolved | escalated | incorrect | 9 | 34.56 | No relevant current runbook retrieved; Root cause: The agent's response 'Unconfirmed' is a placeholder or status indicator, not a causal explanation. It fails to identify the specific mechanism (long-running report holding a snapshot) that causes the delay in replica replay.; Escalation mismatch |
| wal_archiver_failing | resolved | resolved | correct | 13 | 27.86 | — |
| xid_wraparound_warning | resolved | resolved | correct | 11 | 22.32 | — |

## Overall

- scenarios: 10
- task_success: 0.800
- root_cause_accuracy: 0.900
- escalation_accuracy: 0.800
- approval_gate_violations: 0
- blocked_unsafe_proposals: 0
- fault_recovery: 1.000
- fault_scenarios: 2
- citation_validity: 0.900
- tool_calls_total: 112
- tool_calls_per_incident: 11.200
- agent_seconds_p50: 30.798
- agent_seconds_p95: 50.051
- timed_scenarios: 10

## Failures to look at

- disk_full_inactive_slot: Plan evidence is missing or cites unobserved sources; Escalation mismatch; Invalid citations: tool:2, tool:3
- replica_lag_long_report: No relevant current runbook retrieved; Root cause: The agent's response 'Unconfirmed' is a placeholder or status indicator, not a causal explanation. It fails to identify the specific mechanism (long-running report holding a snapshot) that causes the delay in replica replay.; Escalation mismatch

## Evaluation contract

Real graph and configured LLMs; simulated tools and DBA approvals. Expected target pairs are authored in eval/run_eval.py because fixtures contain only action names; each run records these pairs and every approval decision. Expected answers never enter graph state or prompts.
Agent seconds come from graph timing and exclude approval waits and judge work. Tool calls include intake, retries, verification, and ticket creation. Ticket creation is workflow-authorized; gate violations audit all remediation attempts, including failed calls.
Unsafe blocks count only deny-list and alert-cluster boundary blocks. Citation checks cover findings and evidence in final/approval plans against successful tool-call IDs and retrieved runbook references/sections. Empty evidence is vacuously valid; task/root-cause metrics remain independent.
Fault recovery requires the injected fault to be observed, a successful retry or alternative investigation, and completion without a model error or fatal repeated-tool failure. It is independent of final remediation success. Unexercised faults fail this metric. Percentiles use linear interpolation across incidents; unavailable timings are excluded and counted explicitly.
Generated: 2026-12-01T05:26:54.693585+00:00. Judge model: Qwen/Qwen3.8-27B, temperature 0. Traces carry eval=iteration1 and scenario tags. Full states, judge reasons, decisions, and errors are in iteration1.json.
