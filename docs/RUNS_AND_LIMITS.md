# "42 runs" and "maximum iteration 5": what they were, and every limit now

## What "42 runs" was

**42 is the number of workflow executions in one end-to-end `demo` run of the
first-round implementation.** It is not a setting, a retry count or a test
count. It is what the Orkes execution list shows after one merger, because
every SUB_WORKFLOW and every dynamically forked child is its own execution.

Evidence: `scripts/count_baseline_runs.py` checks out the baseline commit
(`80df01c`) and runs *its own* workflow JSON and workers on the local executor
(output in `docs/evidence/baseline_run_counts.json`):

| Baseline workflow | demo | happy | rollback |
|---|---|---|---|
| poc1_merger_orchestrator | 1 | 1 | 1 |
| poc2_stack_assessment | 1 | 1 | 1 |
| poc2_assess_capability (one per Bank B capability) | 13 | 13 | 13 |
| shared_governance | 1 | 1 | 1 |
| poc1_execute_plan | 1 | 1 | 1 |
| migrate_component (one per Bank B component) | 13 | 13 | 9 |
| poc5_self_heal (2 failed items + 1 record replay) | 3 | 0 | 2 |
| verify_and_repair | 1 | 1 | 0 |
| poc6_reconcile (check, repair, re-check) | 2 | 1 | 0 |
| poc6_compare_batch (3 entities per check) | 6 | 3 | 0 |
| rollback_wave / failure_to_event | 0 | 0 | 1 / 1 |
| **Total** | **42** | **35** | **30** |

The only occurrence of the literal 42 in the baseline code is unrelated:
`random.Random(42)` seeding the mock data, and the merger id `mrg-042`.

## What "maximum iteration 5" was

**No limit of 5 exists anywhere in the first-round code** (`git grep` over the
baseline commit finds only "POC 5" names). The limits that did exist were:

* `run.maxRepairRounds: 3` in the merger YAML: the `verify_and_repair` DO_WHILE
  repairs at most 3 times, so at most 4 reconciliation passes run.
* `retryCount: 2` on every task definition: each worker task is attempted at most 3 times.
* The wave loop is bounded by the number of waves (3 in the baseline).

The baseline agent had no iteration loop at all (a straight
`profile -> decide -> check` graph). The value 5 most likely came from the
discussion or from LangGraph defaults, not from this code; we do not claim
otherwise.

## Every limit in the final implementation

All are separate, explicitly named settings in `config/mergers/<id>.yaml`
(except where noted).

| Setting | Default | What it bounds | When reached | Reliability / time / cost |
|---|---|---|---|---|
| `agent.max_reasoning_iterations` | 3 | LangGraph `reason -> validate` attempts per system | the deterministic analyst's answer is used, marked `AGENT_HEURISTIC_FALLBACK`, low confidence forces architecture review | each attempt is one LLM call: worst case 3 calls per undecided system (the 7-8 agent systems in mrg-042 -> at most ~24 calls) |
| `agent.langgraph_recursion_limit` | 25 | total graph steps; a safety net, never the normal exit (a run with 3 attempts takes 9 steps) | `GraphRecursionError` caught, deterministic fallback, architecture review required | protects against an edge bug looping forever |
| `llm.max_retries` | 2 | transport retries of one LLM call (timeouts, 429, 5xx) | the call fails; caller degrades to rules / a person | up to 3 HTTP attempts, exponential backoff capped at 4 s |
| `llm.timeout_seconds` | 30 | one LLM HTTP call | treated as a transport failure | bounds latency |
| `retry_policies.orkes_task.retry_count` | 2 (EXPONENTIAL_BACKOFF, 2 s) | Orkes retries of a failed worker task (written into the task definitions by `scripts/deploy.py`) | the task fails; adapter tasks are optional, so the item is handed to POC 5 as TRANSIENT | 3 attempts per task |
| `retry_policies.self_heal.transient_max_attempts` | 3 (`backoff_seconds` 0.2, doubling) | POC 5 retries of a TRANSIENT failure after Orkes' own retries | health check fails -> fallback approval or escalation | ~1.4 s of waiting in the demo config |
| `reconciliation.max_repair_rounds` | 3 | repairs inside `verify_and_repair` (the deck's "max 3 rounds") | EXCEPTIONS -> rollback decision by the change board | at most 3 repairs and 4 reconciliation passes |
| `reconciliation.auto_fix_limit` | 250 (mrg-077: 100) | discrepancies POC 6 may fix or replay without a person | everything goes to the exception queue | prevents mass automatic changes |
| `migration.wave_size` | 4 (mrg-077: 3) | items per wave | next wave | smaller blast radius per change-board decision |
| `migration.max_high_risk_per_wave` | 3 | HIGH-risk items per wave | governance REJECT (G-002) | - |
| `approvals.timeout_minutes` + `escalate_to` | 1440 | how long an approval waits before escalating | escalation; end of chain = TIMED_OUT = rejected | fail-safe: silence never approves |
| `evaluation.repetitions` | 3 | repetitions per benchmark case | - | consistency metric |
| Local executor DO_WHILE guard (code) | 100 | iterations of any loop in the local executor | workflow fails | tests only |

## Measured executions of the final implementation

`python -m scripts.measure_runs` (output: `docs/evidence/final_run_counts.json`, local executor, in-process banks on PostgreSQL):

| Scenario | Final status | Workflow executions | Tasks | Approvals | Self-heals | Time |
|---|---|---|---|---|---|---|
| mrg-042 happy | COMPLETED | 40 | 327 | 6 | 0 | 4.9 s |
| mrg-042 demo (deck story) | COMPLETED | 50 | 426 | 7 | 3 | 6.3 s |
| mrg-042 transient | COMPLETED | 41 | 342 | 6 | 1 | 5.0 s |
| mrg-042 exceptions | COMPLETED_WITH_EXCEPTIONS | 50 | 437 | 9 | 3 | 5.9 s |
| mrg-042 rollback | ROLLED_BACK | 29 | 242 | 7 | 2 | 4.4 s |
| mrg-042 unsafe (review rejects) | BLOCKED | 16 | 88 | 1 | 0 | 1.0 s |
| mrg-077 demo (second merger) | COMPLETED | 35 | 317 | 6 | 3 | 4.2 s |

Why the demo is now 50 rather than 42: 14 overlap groups instead of 13
(capabilities are now grouped from the actual inventory, which gained an AML
system and the uncatalogued FedLine terminal), 11 executable items instead of 13
(3 systems are now retained), reconciliation runs per wave with data (2
verify_and_repair runs), and batches are planned by key range (13
compare-batch runs). Over the live HTTP stack the same demo took 36 s.
