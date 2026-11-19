# Implementation summary

Test evidence references are pytest node ids
(`docs/evidence/test_results.txt`; 89 passed against PostgreSQL 16.2) or the
verification log in the README.

## Acceptance criteria

| # | Requirement | Implemented? | Files | Testing evidence |
|---|---|---|---|---|
| 1 | Mock banks backed by SQL databases | Yes (PostgreSQL, 4 bank databases, Alembic) | `banks/models.py`, `banks/seed.py`, `migrations/`, `scripts/setup_database.py` | conftest builds test DBs via Alembic; `test_bank_apis.py` (all) |
| 2 | Bank APIs independently accessible | Yes (one process + port + DB per bank) | `banks/service.py`, `banks/run.py`, `scripts/run_stack.py` | live stack run: 5 listeners, curl with/without key (README log) |
| 3 | Orkes <-> banks via workers/adapters | Yes (outbound polling workers, adapter); **verified on Orkes 5.6.2**: 7 scenarios + failureWorkflow | `workers/*.py`, `backend/adapters/bank_client.py`, `scripts/deploy.py`, `scripts/conductor_api.py` | e2e via local executor; `test_adapter_normalises_both_contracts_and_classifies_errors` |
| 4 | Twelve workflows defined and working | Yes | `workflows/build.py`, `workflows/defs/*.json` | `test_workflow_definitions.py`; every e2e test |
| 5 | POC 2 assesses inventories, builds plan | Yes | `workers/poc2.py`, `backend/inventory.py`, `backend/planner.py` | `test_scenario_1_assessment_and_plan_as_independent_workflows` |
| 6 | Rules + LangGraph work together | Yes | `config/rules.yaml`, `backend/rules.py`, `agents/assessment_agent.py` | `test_rules.py`, `test_llm_and_agent.py` |
| 7 | Traceable risk evidence | Yes (rule IDs + facts, risk breakdown, evidence items checked against facts) | `backend/rules.py`, `agents/assessment_agent.py` | `test_risk_score_is_traceable`, `test_acquirer_core_is_kept_by_mandatory_rule` |
| 8 | KEEP / REPLACE / MIGRATE | Yes | same | benchmark 20 cases |
| 9 | Dependency-aware waves | Yes | `backend/planner.py` | `test_dependency_ordering_and_wave_size`, scenario 1 (LOS after CORE) |
| 10 | Human approvals genuinely gate | Yes (HUMAN tasks; local DatabaseApprover blocks) | `workers/governance.py`, `orchestration/runtime.py`, `backend/api/app.py` | `test_scenario_5b_execution_pauses_until_a_person_decides_via_the_api`, `test_scenario_5_...blocked` |
| 11 | POC 1 executes an approved plan | Yes | `workers/poc1.py` | scenario 2, 3/4 |
| 12 | POC 5 diagnoses and recovers controlled failures | Yes (AUTH, MAPPING, DATA_SYNC, TRANSIENT, ROUTING, unknown via LLM) | `workers/poc5.py` | scenarios 3/4, transient, LLM diagnosis test |
| 13 | POC 6 compares SQL-backed records | Yes (field-level, counts, totals) | `workers/poc6.py` | scenarios 3/4, 4b, exceptions |
| 14 | Rollback implemented and tested | Yes (tagged rows only, archived, routes restored, verified) | `workers/rollback.py`, `banks/service.py` | `test_scenario_6_...rollback`, `test_rollback_only_removes_tagged_rows_and_archives_them` |
| 15 | Correlation IDs and standard outputs | Yes | `workers/common.py:contract`, `contract/*.schema.json` | `test_contract_matches_schema`, executor test (children inherit correlation id) |
| 16 | YAML controls merger settings | Yes, validated | `backend/config.py`, `config/` | `test_config.py` |
| 17 | Agent evaluation measurable | Yes (14 metrics); **no real LLM evaluated** | `agents/evaluation/` | `test_scenario_8_agent_evaluation_benchmark`, `reports/evaluation/` |
| 18 | 42 runs / max 5 explained from evidence | Yes | `scripts/count_baseline_runs.py`, `docs/RUNS_AND_LIMITS.md` | `docs/evidence/baseline_run_counts.json` |
| 19 | Output via APIs, reports, interface | Yes (JSON/CSV/Markdown, dashboard) | `backend/reporting.py`, `backend/api/` | scenario 5b (API report + CSV); live control API |
| 20 | Complete end-to-end merger | Yes | all | scenarios 2, 3/4; live stack run |
| 21 | Second merger by configuration only | Yes | `config/mergers/mrg-077.yaml`, `config/mappings/bank_d_to_bank_c.yaml` | `test_scenario_7_second_merger_by_configuration_only` |
| 22 | Documentation matches the implementation | Yes | `README.md`, `docs/` | review |

## Scenario coverage (brief section 13)

| Scenario | Test | Outcome asserted |
|---|---|---|
| 1 Successful assessment | `test_scenario_1_assessment_and_plan_as_independent_workflows` | 26 assessments, mandatory rules, keyword tagging, LOS after CORE, approvals with identities |
| 2 Successful migration | `test_scenario_2_successful_migration_moves_every_record` | every Bank B record in Bank A, all items MIGRATED, recon MATCHED |
| 3 HTTP 401 | `test_scenarios_3_and_4_self_healing_and_reconciliation` | credential rotated (row in api_credentials), RECOVERED |
| 4 Missing transactions | same + `test_scenario_4b_nightly_reconciliation_event_after_go_live` | 12 found, explained (BILL_PAY + incident), replayed, re-matched |
| 5 Unsafe migration | `test_scenario_5_...`, `test_scenario_5b_...`, `test_approval_timeout_escalates_then_fails_safe` | blocked without approval, nothing migrated, pause until decision, identity enforced, timeout = reject |
| 6 Failed migration and rollback | `test_scenario_6_unrecoverable_failure_fallback_and_rollback` | FALLBACK, human rollback decision, 738 rows archived and removed, routes restored, wave 1 kept |
| 7 Second merger | `test_scenario_7_second_merger_by_configuration_only` | same workflows, wave size 3, MM/DD/YYYY mapped |
| 8 Agent evaluation | `test_scenario_8_agent_evaluation_benchmark` | metrics produced, policy compliance 1.0 |
| Also | `test_exceptions_...`, `test_transient_...`, `test_failure_workflow_...`, `test_duplicate_event_is_ignored`, `test_unknown_event_...`, `test_llm_diagnosis_...`, `test_architecture_edit_and_approve`, `test_rerunning_a_migrated_item_is_idempotent`, `test_concurrent_identical_requests_write_once` | COMPLETED_WITH_EXCEPTIONS, retries, failureWorkflow, de-duplication, LLM routing with review, restricted diagnosis, edit-and-approve, idempotency, concurrency |

## Remaining external dependencies

1. Orkes groups, if HUMAN tasks should be assigned to Orkes users (`--assign-groups`); everything else on Orkes is verified.
2. An LLM endpoint and key, to evaluate a real model (`LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY`).
3. A public tunnel URL if the HTTP task must run from Orkes Cloud.
4. Docker, to use `docker-compose.yml` (written but not run here).
5. The team's architects should review `agents/evaluation/benchmark.yaml`.
