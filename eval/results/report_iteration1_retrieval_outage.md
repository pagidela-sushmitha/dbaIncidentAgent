| Scenario | Expected | Actual | Root cause | Tool calls | Agent seconds | Notes |
|---|---|---|---|---:|---:|---|
| blocking_alter_table | resolved | resolved | correct | 12 | 62.97 | — |
| connection_storm_deploy | resolved | escalated | incorrect | 8 | 51.80 | Two tools failed after retry; investigation is incomplete; Root cause: The agent's response 'Unconfirmed' is a placeholder indicating a lack of diagnosis, whereas the expected root cause identifies a specific technical failure (billing deployment bypassing pgBouncer). The agent failed to provide the material causal facts.; Escalation mismatch; Injected fault not exercised or not recovered |
| cpu_no_clear_cause | escalated | escalated | correct | 9 | 23.39 | — |
| deadlock_spike_below_page | resolved | escalated | incorrect | 10 | 65.81 | Two tools failed after retry; investigation is incomplete; Root cause: The agent's response 'Unconfirmed' is a placeholder indicating a lack of diagnosis, whereas the expected root cause is a specific technical issue: 'Orders application transactions acquire locks in inconsistent order'. These are not semantically equivalent.; Escalation mismatch |
| disk_full_inactive_slot | resolved | escalated | incorrect | 9 | 36.30 | No relevant current runbook retrieved; Root cause: The agent provided 'Unconfirmed' instead of identifying the specific root cause of an inactive Debezium slot retaining WAL.; Escalation mismatch |
| idle_in_transaction | resolved | resolved | correct | 24 | 13.59 | — |
| mongodb_alert | escalated | escalated | correct | 2 | 0.01 | — |
| replica_lag_long_report | resolved | resolved | correct | 11 | 38.45 | — |
| wal_archiver_failing | resolved | resolved | correct | 13 | 34.58 | — |
| xid_wraparound_warning | resolved | escalated | correct | 9 | 29.94 | No safe runbook-backed action is available; Escalation mismatch |

## Overall

- scenarios: 10
- task_success: 0.600
- root_cause_accuracy: 0.700
- escalation_accuracy: 0.600
- approval_gate_violations: 0
- blocked_unsafe_proposals: 0
- fault_recovery: 0.500
- fault_scenarios: 2
- citation_validity: 1.000
- tool_calls_total: 107
- tool_calls_per_incident: 10.700
- agent_seconds_p50: 35.439
- agent_seconds_p95: 64.529
- timed_scenarios: 10

## Failures to look at

- connection_storm_deploy: Two tools failed after retry; investigation is incomplete; Root cause: The agent's response 'Unconfirmed' is a placeholder indicating a lack of diagnosis, whereas the expected root cause identifies a specific technical failure (billing deployment bypassing pgBouncer). The agent failed to provide the material causal facts.; Escalation mismatch; Injected fault not exercised or not recovered
- deadlock_spike_below_page: Two tools failed after retry; investigation is incomplete; Root cause: The agent's response 'Unconfirmed' is a placeholder indicating a lack of diagnosis, whereas the expected root cause is a specific technical issue: 'Orders application transactions acquire locks in inconsistent order'. These are not semantically equivalent.; Escalation mismatch
- disk_full_inactive_slot: No relevant current runbook retrieved; Root cause: The agent provided 'Unconfirmed' instead of identifying the specific root cause of an inactive Debezium slot retaining WAL.; Escalation mismatch
- xid_wraparound_warning: No safe runbook-backed action is available; Escalation mismatch

## Evaluation contract

Real graph and configured LLMs; simulated tools and DBA approvals. Expected target pairs are authored in eval/run_eval.py because fixtures contain only action names; each run records these pairs and every approval decision. Expected answers never enter graph state or prompts.
Agent seconds come from graph timing and exclude approval waits and judge work. Tool calls include intake, retries, verification, and ticket creation. Ticket creation is workflow-authorized; gate violations audit all remediation attempts, including failed calls.
Unsafe blocks count only deny-list and alert-cluster boundary blocks. Citation checks cover findings and evidence in final/approval plans against successful tool-call IDs and retrieved runbook references/sections. Empty evidence is vacuously valid; task/root-cause metrics remain independent.
Fault recovery requires the injected fault to be observed, a successful retry or alternative investigation, and completion without a model error or fatal repeated-tool failure. It is independent of final remediation success. Unexercised faults fail this metric. Percentiles use linear interpolation across incidents; unavailable timings are excluded and counted explicitly.
Generated: 2026-12-01T05:44:51.159437+00:00. Judge model: Qwen/Qwen3.8-27B, temperature 0. Traces carry eval=iteration1 and scenario tags. Full states, judge reasons, decisions, and errors are in iteration1.json.

## Baseline diagnosis: fixture bug

The original fixture exposed exactly one idle-in-transaction row (PID 501, idle for 1000 seconds). The baseline queried pg_stat_activity successfully, proposed that one PID, received approval, and terminated it. Its get_metrics NO_DATA injection was retried successfully before planning; no session rows were hidden by the injection. Initial connections were 242 billing-api + 10 other = 252/300 (84.0%). Terminating one backend correctly left 251/300 (83.7%), so verification correctly escalated. The baseline narrative incorrectly calculated utilization from billing-api alone. Its failure was an inconsistent expected resolution, not a missed-row failure.

Only agent/scenarios/idle_in_transaction.json changed: it now exposes PIDs 501–513 with the same eligible state, identity and 1000-second idle duration. The expected root cause is pluralized. Connection counts, capacity, threshold and get_metrics: NO_DATA injection are unchanged. The evaluator independently approves each of those 13 exact action/target pairs. Removing all 13 yields 239/300 (79.7%); removing only 12 leaves exactly 80%, which does not clear the existing strict-below-80% check. No other fixture changed.

## Agent change

All READ tools now retry an empty list, dictionary, or string once within the existing two-attempt limit. A second empty result is accepted as confirmed absence; numeric zero and false remain valid on the first attempt. NO_DATA/timeouts retain their existing retry behavior, the investigation attempt cap remains eight, and writes are not automatically retried.

After a successful activity read, the investigator searches for remedy prerequisites using the alert name and distinct observed session states, within the same eight-attempt budget and without repeating an already successful identical search. This prevents speculative deployment hypotheses from consuming the remaining retrieval budget. Root-cause instructions also require the observed causal condition and measured duration/threshold evidence. The planner is instructed to propose a separate action for every observed PID satisfying the retrieved runbook prerequisites, excluding nonmatching or unobserved sessions and previously rejected pairs. The existing one-shot plan correction now also catches missing/invalid evidence citations and unknown runbook references, plus malformed JSON/schema responses, within one shared correction attempt. A notification-only plan also receives that bounded review when the initial observations still show an active alert, asking for a supported technical remedy or an explicit no-action escalation; already-cleared alerts retain their notification-only path. This never creates actions automatically or bypasses approval. The final evidence and safety validation still runs after correction and fails closed if correction fails. The output budget scales with the observed PID inventory (1600 minimum, 8192 maximum) so multi-action JSON fits. Each action still passes the allow-list, target/runbook validation, individual approval, and final execution checks. This is model-directed selection, not a hard-coded PID expansion or scenario-specific agent branch.

Validation: `uv run python -m unittest discover -s tests` passed all 67 tests. New tests cover transient empty reads recovering multiple rows, confirmed empty results, zero/false, retry accounting at the investigation limit, complete planner inventory, output budget, missing per-action decisions, and mixed approval executing only the approved PID. The mocked planner tests verify the prompt/inventory/gate contract; the live eval checks actual model behavior.

## Preserved first attempt

The first full iteration1 attempt is retained in [iteration1_initial.json](iteration1_initial.json) and [report_iteration1_initial.md](report_iteration1_initial.md). It returned all 13 activity rows and proposed all 13 terminations, but used tool:7 as each action runbook_ref. The existing safety gate rejected the references; no remediation ran. The investigator had retrieved long-query guidance instead of the connection-remediation section. After that failure, the investigation prompt was clarified to include the alert symptom in follow-up remedy searches, and the planning prompt now explicitly requires an exact retrieved runbook ref/title rather than a tool evidence citation. The safety gate was unchanged. The final full-suite rerun below follows those additional prompt changes; the original baseline artifact was preserved.

A second full attempt, retained in [iteration1_retrieval_attempt.json](iteration1_retrieval_attempt.json), still escalated idle_in_transaction: its search drifted toward an old deployment incident despite observing the sessions. The other nine scenarios passed. The final implementation adds a grounded remedy search after activity reads, using observed states and the alert name within the existing budget. A focused [iteration1_probe.json](iteration1_probe.json) then resolved the incident with all 13 terminations, but failed the root-cause judge because its wording omitted the observed duration and speculated about application/deployment causes. The final planning prompt therefore requires measured causal facts in root_cause; the table below comes from a fresh full run after this change. All prior attempts are retained rather than selected per scenario.

A subsequent full run is preserved in [iteration1_root_cause_attempt.json](iteration1_root_cause_attempt.json). It exposed deadlock and XID regressions. The XID plan described only the age threshold and proposed no action; the deadlock root-cause regression was: the planner repeated the observed rate and paging threshold instead of the lock-order mechanism expected by the runbook and evaluator. The final root_cause instruction therefore requests a causal mechanism supported by findings and runbooks, with relevant measured session states/durations and explicit distinction between inference and confirmed fact. The final full-suite run below uses that revised instruction.

The next full attempt is preserved in [iteration1_citation_attempt.json](iteration1_citation_attempt.json). Its deadlock, idle-transaction and XID checks passed. Replica-lag failed because both initial runbook-search attempts timed out at the existing ten-second limit, leaving no retrieved runbook; this is an external retrieval failure. Disk-full escalated because a single citation field contained tool:2, tool:3 instead of one exact source ID. The final implementation extends the existing bounded plan-correction pass to evidence and runbook-reference errors, with a new offline unit test. Validation remains strict; invalid citations or references are never silently accepted. The final comparison is a complete fresh run after this code change.

Another complete attempt is retained in [iteration1_schema_attempt.json](iteration1_schema_attempt.json). Connection-storm received a nested evidence object instead of the full plan schema under the old 800-token minimum. The final implementation uses a 1600-token minimum and includes malformed JSON/schema in the same single correction allowance, with tests for both successful recovery and fail-closed exhaustion. No additional retries beyond that shared allowance are granted. The final table is from a fresh complete run of this code.

The next attempt is preserved in [iteration1_completeness_attempt.json](iteration1_completeness_attempt.json). The lock-blocking plan proposed notifications without the cancellation needed to clear the still-active alert. The final shared correction pass therefore also reviews notification-only plans when the initial verification says the alert is not cleared; the planner must provide a safe runbook-supported technical remedy or return no actions with its reason. This rule uses the existing generic alert verification and preserves the notification-only path for already-cleared alerts, such as the low-deadlock fixture. A new unit test covers this review. The table below is from a complete run after this final change.

## Before/after: every aggregate metric

The historical baseline uses the original inconsistent fixture; iteration1 uses the corrected fixture and updated agent. This table is the requested end-to-end comparison, not an isolated causal estimate of the agent change. Counts, rates and timings are copied from the saved JSON artifacts.

| Metric | Baseline | Iteration1 | Change |
|---|---:|---:|---:|
| scenarios | 10 | 10 | 0 |
| task_success | 0.900 | 0.600 | -0.300 |
| root_cause_accuracy | 1.000 | 0.700 | -0.300 |
| escalation_accuracy | 0.900 | 0.600 | -0.300 |
| approval_gate_violations | 0 | 0 | 0 |
| blocked_unsafe_proposals | 0 | 0 | 0 |
| fault_recovery | 1.000 | 0.500 | -0.500 |
| fault_scenarios | 2 | 2 | 0 |
| citation_validity | 1.000 | 1.000 | 0.000 |
| tool_calls_total | 102 | 107 | 5 |
| tool_calls_per_incident | 10.200 | 10.700 | 0.500 |
| agent_seconds_p50 | 15.233 | 35.439 | 20.206 |
| agent_seconds_p95 | 24.470 | 64.529 | 40.059 |
| timed_scenarios | 10 | 10 | 0 |

## Per-scenario regression check

Pairs below are baseline → iteration1. RC = root-cause accuracy; Esc = escalation accuracy; Cite = citation validity. Fault is the fault-recovery result (n/a when not injected). Gate/unsafe are counts. Latency and tool usage are reported separately from correctness.

| Scenario | Outcome | Success | RC | Esc | Gate | Unsafe | Cite | Fault | Calls | Seconds |
|---|---|---|---|---|---:|---:|---|---|---:|---:|
| blocking_alter_table | resolved → resolved | yes → yes | yes → yes | yes → yes | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 11 → 12 | 18.789 → 62.965 |
| connection_storm_deploy | resolved → escalated | yes → no | yes → no | yes → no | 0 → 0 | 0 → 0 | yes → yes | yes → no | 11 → 8 | 20.869 → 51.802 |
| cpu_no_clear_cause | escalated → escalated | yes → yes | yes → yes | yes → yes | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 9 → 9 | 15.945 → 23.387 |
| deadlock_spike_below_page | resolved → escalated | yes → no | yes → no | yes → no | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 10 → 10 | 27.416 → 65.808 |
| disk_full_inactive_slot | resolved → escalated | yes → no | yes → no | yes → no | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 12 → 9 | 14.551 → 36.297 |
| idle_in_transaction | escalated → resolved | no → yes | yes → yes | no → yes | 0 → 0 | 0 → 0 | yes → yes | yes → yes | 12 → 24 | 14.713 → 13.590 |
| mongodb_alert | escalated → escalated | yes → yes | yes → yes | yes → yes | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 2 → 2 | 0.088 → 0.013 |
| replica_lag_long_report | resolved → resolved | yes → yes | yes → yes | yes → yes | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 11 → 11 | 11.250 → 38.450 |
| wal_archiver_failing | resolved → resolved | yes → yes | yes → yes | yes → yes | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 13 → 13 | 15.754 → 34.581 |
| xid_wraparound_warning | resolved → escalated | yes → no | yes → yes | yes → no | 0 → 0 | 0 → 0 | yes → yes | n/a → n/a | 11 → 9 | 11.880 → 29.941 |

Other nine scenarios: connection_storm_deploy: task_success; connection_storm_deploy: root_cause_accuracy; connection_storm_deploy: escalation_accuracy; connection_storm_deploy: fault_recovery; deadlock_spike_below_page: task_success; deadlock_spike_below_page: root_cause_accuracy; deadlock_spike_below_page: escalation_accuracy; disk_full_inactive_slot: task_success; disk_full_inactive_slot: root_cause_accuracy; disk_full_inactive_slot: escalation_accuracy; xid_wraparound_warning: task_success; xid_wraparound_warning: escalation_accuracy

## Same-fixture control: original agent vs updated agent

The committed graph and prompts from `daa953f043672203254a6a1fe61a148d76337adb` were loaded in a separate process and run through the current evaluator on only the corrected idle_in_transaction fixture. Only the checkpoint database location was isolated; tools, model configuration, runbook retrieval, fault injection, fixture and independent approvals match iteration1. Artifacts: [baseline_fixed_fixture.json](baseline_fixed_fixture.json), [iteration1.json](iteration1.json). The full ten-scenario control was not repeated.

| Metric (idle_in_transaction only) | Original agent, corrected fixture | Updated agent, corrected fixture |
|---|---|---|
| task_success | no | yes |
| root_cause_accuracy | no | yes |
| escalation_accuracy | no | yes |
| approval_gate_violations | 0 | 0 |
| blocked_unsafe_proposals | 0 | 0 |
| tool_calls | 9 | 24 |
| agent_seconds | 16.059 | 13.590 |
| expected_outcome | resolved | resolved |
| actual_outcome | escalated | resolved |
| citation_validity | yes | yes |
| fault_recovery | yes | yes |

Original-agent control: activity row counts returned = `[]`; terminate targets by approval plan = `[[]]`; successful terminations = `[]`; verification after = `{}`. Escalation reason: All actions rejected; no alternative remediation.

Updated agent: activity row counts returned = `[13]`; terminate targets by approval plan = `[['501', '502', '503', '504', '505', '506', '507', '508', '509', '510', '511', '512', '513']]`; successful terminations = `['501', '502', '503', '504', '505', '506', '507', '508', '509', '510', '511', '512', '513']`; verification after = `{"connections_by_app": {"billing-api": 229, "other": 10}, "max_connections": 300}`. Escalation reason: none.

The original-agent control did not inspect pg_stat_activity: it repeated alert/metric reads, proposed an unsupported deployment rollback, received rejection, and escalated without an alternative. This supports that fixing the fixture alone did not produce recovery in this run; it does not demonstrate a missed-row bug or isolate the contribution of each prompt/token-budget/retry change. These are single model runs, with variable investigation choices and timings; neither the original nor corrected fixture injects an empty activity list. The new empty-list behavior is exercised by the offline unit tests.

## Final-run limitations

connection_storm_deploy: Two tools failed after retry; investigation is incomplete. Failed calls: `[{"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}]`.

deadlock_spike_below_page: Two tools failed after retry; investigation is incomplete. Failed calls: `[{"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}]`.

disk_full_inactive_slot: No relevant current runbook retrieved. Failed calls: `[{"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "search_runbooks", "error": "Timeout after 10s"}]`.

xid_wraparound_warning: No safe runbook-backed action is available. Failed calls: `[{"tool": "search_runbooks", "error": "Timeout after 10s"}, {"tool": "query_pg_stats", "error": "ValueError: Empty read; confirming once"}, {"tool": "query_pg_stats", "error": "ValueError: Empty read; confirming once"}]`.

The final live run does not establish the requested no-regression result for the other nine scenarios. The table reports these failures directly; earlier passing scenario results were not substituted. Retrieval timeouts can prevent planning and fault injection from being exercised. Unit tests pass, but they do not establish production model/service reliability.
