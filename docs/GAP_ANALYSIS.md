# Gap analysis: first-round implementation vs. required final POC

Baseline = git commit `80df01c` ("Baseline: first-round implementation as received").
Sources compared: `orkes_poc_workflows_v3.pdf` (11 pages, read in full), the baseline
repository (every file read), and the manager's review requirements.

Legend for "Existing": **Done** = works, **Partial** = exists but incomplete,
**Mock** = only simulated in memory, **Missing** = not present.

| # | Requirement | Existing implementation (baseline) | Missing functionality | Proposed modification (implemented in this round) |
|---|---|---|---|---|
| 1 | SQL-backed Bank A / Bank B | **Mock**: `mock_banks/server.py` keeps both banks in a Python dict (`state`), data from `random.Random(42)` | No database, no schemas, no persistence, no FK/indexes | `banks/models.py` (two schema families, 21 tables), PostgreSQL databases `bank_a`, `bank_b` (+ `bank_c`, `bank_d` for merger 2), Alembic migrations, `scripts/seed_data.py` |
| 2 | Different schemas per bank | **Missing**: both banks share one record shape | No field-name / format / code differences | Bank A = "modern" schema (ISO dates, decimal balances, `CHECKING`); Bank B = "legacy" schema (`DD/MM/YYYY`, cents, `CHK`, `dr_cr_ind`) |
| 3 | Independently accessible bank APIs | **Partial**: one FastAPI process serves `/{bank}/...` | No auth, pagination, validation, idempotency, error contract | `banks/service.py` app factory; each bank runs as its own process/port (`python -m banks.run bank_a`) with API-key auth, cursor/offset pagination, typed errors (retryable flag), transaction-safe ingest, `Idempotency-Key` |
| 4 | Control-plane database (plans, waves, approvals, recon, audit) | **Missing**: results only live in Conductor execution JSON | No plans/waves/items/approvals/discrepancies/audit tables | `backend/models.py` (17 tables) in `merger_control` DB, written by workers |
| 5 | Orkes -> worker -> bank API -> SQL path | **Partial**: workers poll Conductor and call the mock API over HTTP | No SQL at the end; Orkes-to-localhost question unanswered in code | Workers (outbound polling, works with Orkes Cloud without inbound access) -> `backend/adapters/bank_client.py` -> bank API -> PostgreSQL. Optional HTTP task path documented with tunnel. See `docs/ORKES_INTEGRATION.md` |
| 6 | 12 workflows with deck names and outputs | **Partial**: 12 workflows exist; names differ (`poc1_merger_orchestrator`, `migrate_component`), statuses differ from the deck (`HEALED` vs `RECOVERED/FALLBACK/ESCALATED`, `VERIFIED` vs `MATCHED/EXCEPTIONS`, `MIGRATE/REHOST/KEEP` vs `KEEP/REPLACE/MIGRATE`) | Event routing/playbooks, LLM fallback routing, architecture review, health checks, fallback, exception queue, control totals, field compare, batch planning | Rebuilt `workflows/build.py` with the user's 12 names: `poc1_orchestrator`, `poc1_execute_plan`, `shared_governance`, `verify_and_repair`, `poc2_stack_assessment`, `poc2_assess_capability`, `poc5_self_heal`, `poc6_reconcile`, `poc6_compare_batch`, `migrate_integration`, `rollback_wave`, `failure_to_event` |
| 7 | failureWorkflow mechanism | **Partial**: `failure_to_event` only logs/POSTs a webhook | Does not trigger POC 1; no dedup; no loop protection | `failure_to_event` normalises, de-duplicates (unique event key), routes to `poc1_orchestrator` (INTEGRATION_FAILURE) or a person; never re-triggers itself or POC 1 |
| 8 | YAML configuration | **Partial**: `config/mergers/mrg-042.yaml` (banks, 4 rules, waves by type, runbooks) | No schema validation, no env refs, no risk weights, thresholds, mappings, tolerances, approval groups, windows, LLM, audit | `config/mergers/*.yaml` validated by Pydantic (`backend/config.py`), `config/rules.yaml`, `config/mappings/*.yaml`, `${ENV}` substitution |
| 9 | Deterministic rule engine | **Partial**: capability -> fixed answer lookup | No conditions, no mandatory policies, no traceability | `backend/rules.py`: ordered rules with conditions on facts, mandatory flag, approvals, risk floors, explanation strings with rule IDs |
| 10 | LangGraph agentic assessment | **Partial**: 3-node graph (`profile -> decide -> check`), 3 inputs, MIGRATE/REHOST/KEEP, OpenAI-only | No dependencies, compatibility, risk score, confidence, evidence, structured schema, policy guard, iteration limit | `agents/assessment_agent.py`: gather_context (tools) -> score_risk -> reason (LLM or heuristic) -> validate (Pydantic, bounded retries) -> policy_guard |
| 11 | Agentic migration planning | **Missing**: waves are fixed by component *type* in YAML | No dependency ordering, wave size, risk-aware sequencing | `backend/planner.py`: topological, dependency-aware waves with wave-size cap and late placement of core-linked/high-risk items |
| 12 | LLM across workflows | **Partial**: only POC 2 agent, only when `OPENAI_API_KEY` set | No provider abstraction, no structured-output validation, no token/cost logging | `agents/llm.py` (providers: `none`, `openai` (any OpenAI-compatible endpoint), `anthropic`, `stub` for tests); used in POC 1 routing, POC 2 tagging + assessment, POC 5 diagnosis, POC 6 explanation, governance evidence summary |
| 13 | Agent evaluation | **Missing** | No benchmark, metrics, report | `agents/evaluation/` benchmark + harness (accuracy, calibration, schema validity, consistency, policy compliance, tool-call correctness, unsupported evidence, latency, tokens, cost) |
| 14 | "42 runs" / "max iteration 5" explanation | **Missing** | No documented meaning | `docs/RUNS_AND_LIMITS.md`, reproduced by running the baseline definitions in the local executor |
| 15 | Human-in-the-loop | **Partial**: WAIT tasks; `autoApprove` flag can skip every gate | No HUMAN tasks, no approver identity stored, no escalation/timeout, no edit-and-approve, gates skippable | HUMAN tasks (WAIT variant for OSS), approval records in SQL with identity/comment/timestamps, escalation chain, timeout = fail-safe reject, edit-and-approve for architecture review; `autoApprove` removed |
| 16 | Reporting & dashboard | **Partial**: `poc1_cutover_report` returns text in workflow output | No persisted report, no API, no UI, no exports | `backend/reporting.py`, control-plane API (`backend/api/app.py`), dashboard (`backend/api/static/index.html`), JSON/CSV/Markdown export |
| 17 | Rollback | **Mock**: clears dict entries | Deletes everything in the target (unsafe), no route restore, no verification | Only rows tagged with the wave's migration batch IDs are removed, after being archived; routes restored from `previous_endpoint`; verified; recorded |
| 18 | Tests | **Partial**: 8 worker tests + static JSON checks | No SQL, no API, no end-to-end execution of workflow definitions | Unit + integration (real PostgreSQL) + end-to-end (12 workflow JSON definitions executed by the local executor) for the 8 required scenarios |
| 19 | Second merger by config only | **Partial**: claimed in README, never exercised | No second config or banks | `mrg-077`: Bank C acquires Bank D (different inventory, codes, date format), same 12 workflows |
| 20 | Docs, diagrams, updated pitch | **Partial**: README | No architecture diagrams, no first-vs-final comparison | README rewrite, `docs/ARCHITECTURE.md` (Mermaid diagrams), `docs/ORKES_INTEGRATION.md`, `docs/RUNS_AND_LIMITS.md`, `docs/PITCH_FINAL.md` |

## Design conflicts identified (and how they were resolved)

1. **Workflow names.** The deck uses `poc1_insight_to_action` and `migrate_integration`; the baseline
   used `poc1_merger_orchestrator` and `migrate_component`; the review asks for `poc1_orchestrator`
   and `migrate_integration`. The review's names are used. The baseline SIMPLE task called
   `migrate_integration` was renamed (`adapter_cutover_integration`) so a task and a workflow
   no longer share a name.
2. **Decision vocabulary.** Baseline `MIGRATE/REHOST/KEEP` -> deck/review `KEEP/REPLACE/MIGRATE`.
   REHOST is folded into KEEP ("retain and integrate") because the acquirer re-hosting a system
   it keeps is an execution detail, not a different decision.
3. **HUMAN vs WAIT.** The baseline chose WAIT because HUMAN needs Orkes-side setup. The final
   build generates HUMAN tasks by default and can emit WAIT (`--approval-task WAIT`) for OSS
   Conductor. Both are completed through the same approval service.
4. **BUSINESS_RULE tasks.** Orkes BUSINESS_RULE needs a spreadsheet at a URL the cluster can
   reach. Rules are therefore evaluated by workers from `config/rules.yaml`; the same rules are
   exportable as CSV for a BUSINESS_RULE sheet once hosted (documented, not deployed).
5. **LLM_CHAT_COMPLETE tasks.** The deck draws LLM steps as Orkes system tasks. They are
   implemented in workers through a provider abstraction so they are testable offline and
   provider-neutral; the Orkes-native alternative is documented.
6. **No Docker / no Orkes credentials on the build machine.** PostgreSQL is tested through the
   `pgserver` wheel (real PostgreSQL 16). Orkes execution is replaced, for testing only, by a
   local executor that interprets the *same* JSON definitions. Nothing in this repository
   claims an Orkes run that did not happen.
