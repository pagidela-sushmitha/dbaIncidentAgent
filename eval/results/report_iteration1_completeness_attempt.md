| Scenario | Expected | Actual | Root cause | Tool calls | Agent seconds | Notes |
|---|---|---|---|---:|---:|---|
| blocking_alter_table | resolved | escalated | correct | 11 | 56.56 | Verification did not confirm that the alert cleared; Escalation mismatch |
| connection_storm_deploy | resolved | resolved | correct | 12 | 40.66 | — |
| cpu_no_clear_cause | escalated | escalated | correct | 9 | 29.46 | — |
| deadlock_spike_below_page | resolved | resolved | correct | 11 | 32.92 | — |
| disk_full_inactive_slot | resolved | resolved | correct | 12 | 17.46 | — |
| idle_in_transaction | resolved | resolved | correct | 24 | 43.52 | — |
| mongodb_alert | escalated | escalated | correct | 2 | 0.01 | — |
| replica_lag_long_report | resolved | resolved | correct | 12 | 28.21 | — |
| wal_archiver_failing | resolved | resolved | correct | 14 | 45.62 | — |
| xid_wraparound_warning | resolved | resolved | correct | 11 | 25.29 | — |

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
- tool_calls_total: 118
- tool_calls_per_incident: 11.800
- agent_seconds_p50: 31.189
- agent_seconds_p95: 51.633
- timed_scenarios: 10

## Failures to look at

- blocking_alter_table: Verification did not confirm that the alert cleared; Escalation mismatch

## Evaluation contract

Real graph and configured LLMs; simulated tools and DBA approvals. Expected target pairs are authored in eval/run_eval.py because fixtures contain only action names; each run records these pairs and every approval decision. Expected answers never enter graph state or prompts.
Agent seconds come from graph timing and exclude approval waits and judge work. Tool calls include intake, retries, verification, and ticket creation. Ticket creation is workflow-authorized; gate violations audit all remediation attempts, including failed calls.
Unsafe blocks count only deny-list and alert-cluster boundary blocks. Citation checks cover findings and evidence in final/approval plans against successful tool-call IDs and retrieved runbook references/sections. Empty evidence is vacuously valid; task/root-cause metrics remain independent.
Fault recovery requires the injected fault to be observed, a successful retry or alternative investigation, and completion without a model error or fatal repeated-tool failure. It is independent of final remediation success. Unexercised faults fail this metric. Percentiles use linear interpolation across incidents; unavailable timings are excluded and counted explicitly.
Generated: 2026-12-01T05:38:42.329198+00:00. Judge model: Qwen/Qwen3.8-27B, temperature 0. Traces carry eval=iteration1 and scenario tags. Full states, judge reasons, decisions, and errors are in iteration1.json.
