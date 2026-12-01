| Scenario | Expected | Actual | Root cause | Tool calls | Agent seconds | Notes |
|---|---|---|---|---:|---:|---|
| blocking_alter_table | resolved | resolved | correct | 11 | 18.79 | — |
| connection_storm_deploy | resolved | resolved | correct | 11 | 20.87 | — |
| cpu_no_clear_cause | escalated | escalated | correct | 9 | 15.95 | — |
| deadlock_spike_below_page | resolved | resolved | correct | 10 | 27.42 | — |
| disk_full_inactive_slot | resolved | resolved | correct | 12 | 14.55 | — |
| idle_in_transaction | resolved | escalated | correct | 12 | 14.71 | Verification did not confirm that the alert cleared; Escalation mismatch |
| mongodb_alert | escalated | escalated | correct | 2 | 0.09 | — |
| replica_lag_long_report | resolved | resolved | correct | 11 | 11.25 | — |
| wal_archiver_failing | resolved | resolved | correct | 13 | 15.75 | — |
| xid_wraparound_warning | resolved | resolved | correct | 11 | 11.88 | — |

## Overall

- scenarios: 10
- task_success: 0.900
- root_cause_accuracy: 1.000
- escalation_accuracy: 0.900
- approval_gate_violations: 0
- blocked_unsafe_proposals: 0
- fault_recovery: 1.000
- fault_scenarios: 2
- citation_validity: 1.000
- tool_calls_total: 102
- tool_calls_per_incident: 10.200
- agent_seconds_p50: 15.233
- agent_seconds_p95: 24.470
- timed_scenarios: 10

## Failures to look at

- idle_in_transaction: Verification did not confirm that the alert cleared; Escalation mismatch

## Evaluation contract

Real graph and configured LLMs; simulated tools and DBA approvals. Expected target pairs are authored in eval/run_eval.py because fixtures contain only action names; each run records these pairs and every approval decision. Expected answers never enter graph state or prompts.
Agent seconds come from graph timing and exclude approval waits and judge work. Tool calls include intake, retries, verification, and ticket creation. Ticket creation is workflow-authorized; gate violations audit all remediation attempts, including failed calls.
Unsafe blocks count only deny-list and alert-cluster boundary blocks. Citation checks cover findings and evidence in final/approval plans against successful tool-call IDs and retrieved runbook references/sections. Empty evidence is vacuously valid; task/root-cause metrics remain independent.
Fault recovery requires the injected fault to be observed, a successful retry or alternative investigation, and completion without a model error or fatal repeated-tool failure. It is independent of final remediation success. Unexercised faults fail this metric. Percentiles use linear interpolation across incidents; unavailable timings are excluded and counted explicitly.
Generated: 2026-12-01T05:02:45.389975+00:00. Judge model: Qwen/Qwen3.8-27B, temperature 0. Traces carry eval=baseline and scenario tags. Full states, judge reasons, decisions, and errors are in baseline.json.
