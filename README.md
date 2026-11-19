# Bank merger automation on Orkes: SQL, LangGraph and agentic AI (POC)

When Bank A acquires Bank B, Bank B's technology estate has to be absorbed.
That means its core banking, customer and loan systems, payment integrations,
identity, network and the data in them. This POC automates that integration
with **Orkes Conductor** orchestrating **twelve workflows**.

The design separates four kinds of decision-maker:
* **Deterministic rules** make the mandatory decisions.
* A **LangGraph agent** (optionally LLM-backed) reasons about risk and recommends KEEP / REPLACE / MIGRATE.
* **People** approve every high-impact action.
* **Mock banks** are real services: REST APIs backed by their own PostgreSQL databases.

It is set up for a merger through configuration. A second merger (Bank C acquires Bank D) runs on the same twelve workflows with configuration changes only.

| Document | Contents |
|---|---|
| [docs/GAP_ANALYSIS.md](docs/GAP_ANALYSIS.md) | first-round implementation vs requirements, design conflicts |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 11 diagrams, workflow table, LLM integration points, risk and planning methodology, database |
| [docs/ORKES_INTEGRATION.md](docs/ORKES_INTEGRATION.md) | how Orkes reaches the banks, what is implemented / simulated / needs an account |
| [docs/RUNS_AND_LIMITS.md](docs/RUNS_AND_LIMITS.md) | the "42 runs" and "max iteration 5" questions, with evidence; every limit |
| [docs/AGENT_EVALUATION.md](docs/AGENT_EVALUATION.md) | evaluation framework choice (Agno), metrics, results and their limits |
| [docs/IMPLEMENTATION_SUMMARY.md](docs/IMPLEMENTATION_SUMMARY.md) | requirement-by-requirement status with test evidence |
| [docs/PITCH_FINAL.md](docs/PITCH_FINAL.md) | updated technical pitch: first review vs final implementation |

## 1. Business problem

The two banks run different cores, loan systems, payment links, identity and
hosting. Their data schemas, codes and API contracts also differ. The acquirer
must decide what to keep, replace or migrate. It must then sequence the moves by
dependency, get approvals, cut over without breaking integrations, repair what
breaks, prove that old and new records agree, and roll back cleanly when they
do not.

## 2. Solution architecture

```
Orkes (12 workflows)  <--poll-->  workers (Python)  --adapter-->  Bank A API -- bank_a (PostgreSQL)
                                     |   |                       Bank B API -- bank_b (PostgreSQL)
                                     |   +-- rules engine, planner, transform, LangGraph agent, LLM provider
                                     +-- merger_control (PostgreSQL): plans, approvals, heals, recon, audit, report
control API + dashboard (:8100) -- reads merger_control, records approvals, completes Orkes HUMAN tasks
```

Diagrams: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## 3. Technology stack

Python 3.12. Orkes Conductor / conductor-python 2.0 (workers). FastAPI + uvicorn
(bank APIs, control API). PostgreSQL 16 with SQLAlchemy 2 and Alembic. LangGraph
1.2 (agent). Pydantic 2 (config and structured-output validation). httpx. V8 via
mini-racer (local executor). pytest. Optional LLM: any OpenAI-compatible endpoint
or Anthropic.

## 4. The twelve workflows

| Workflow | Job |
|---|---|
| `poc1_orchestrator` | receive events, de-duplicate, route by playbook rules (LLM suggestion + human review for unknown events), run the playbook, record the final merger status and report |
| `poc1_execute_plan` | per wave: change-board approval, parallel migration, POC 5 for failures, POC 6 verification, close or rollback decision |
| `shared_governance` | deterministic policies -> AUTO / APPROVE / REJECT; sign-off with approver identity |
| `verify_and_repair` | POC 6 then POC 5, at most `max_repair_rounds` (3) -> MATCHED / EXCEPTIONS |
| `poc2_stack_assessment` | both inventories via the bank APIs, normalise, dependencies, capability tags, parallel assessment, waves, architecture review, publish |
| `poc2_assess_capability` | rules first, LangGraph agent for the rest -> KEEP / REPLACE / MIGRATE with risk, confidence, evidence |
| `poc5_self_heal` | classify (rules, then a restricted LLM), recover (retry, credential refresh, repoint, mapping fix with approval, replay), health check -> RECOVERED / FALLBACK / ESCALATED |
| `poc6_reconcile` | batches, parallel compare, control totals, classify, explain, auto-fix / repair / exception queue -> MATCHED / FIXED / NEEDS_REPAIR / EXCEPTIONS |
| `poc6_compare_batch` | one key-range batch: old core mapped to the acquirer's codes vs new core, field by field |
| `migrate_integration` | one plan item: validate, check both banks, migrate data / cut over integration / replace platform, idempotently |
| `rollback_wave` | restore routes, remove only this wave's tagged rows (archived first), verify, record |
| `failure_to_event` | failureWorkflow: failed run -> de-duplicated event -> POC 1 (or a person) |

## 5. End-to-end flow (deck demo, scenario `demo`)

1. **Assess.** 26 systems are assessed: 12 Bank A, 14 Bank B.
   * Rules decide 20 of them; the agent decides 6.
   * Bank B's core must MIGRATE (rule R-011, HIGH risk).
   * Its loan system migrates in a later wave because it references core data (core-linked, so an architect confirms).
   * Wire desk, FedLine and AML are retained.
2. **Plan.** Four dependency-aware waves are built. The architecture review and the program-owner sign-off approve them.
3. **Wave 1.** Identity, certificates, logs and hosting are replaced. It closes clean.
4. **Wave 2.** Core data plus bill-pay and ACH:
   * Bill-pay onboarding returns **401**. POC 5 rotates the credential from the secret store and retries: **RECOVERED**.
   * The customer load is rejected with **422** because dates are DD/MM/YYYY. POC 5 proposes the mapping, data governance approves it, and the load is retried: **RECOVERED**.
   * POC 6 finds **12 missing transactions**, all BILL_PAY, linked to the bill-pay incident. POC 5 replays them and the second reconciliation **MATCHES**.
5. **Waves 3 and 4** close.
6. **Final status: COMPLETED.** The report is stored in SQL and shown in the dashboard.

## 6. Database architecture

Five PostgreSQL databases: one per bank (`bank_a` ... `bank_d`) and
`merger_control`. Alembic manages three migration lines (`migrations/`):
modern bank schema, legacy bank schema, and control plane. Tables, keys and
relationships are listed in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#10-database-relationships).

## 7. Mock banking environment

`banks/` holds the mock banks.
* **Bank A** (acquirer) has a modern contract: camelCase, page tokens, ISO dates, decimals, ingest endpoints.
* **Bank B** (acquired) has a legacy contract: `sys_catalog`, offset/limit pages, `DD/MM/YYYY` dates, cents, `CHK/SAV/MMA` codes, D/C indicators.

Every bank API has API-key authentication, validation, pagination, typed errors
with a `retryable` flag, transaction-safe writes, idempotency keys, fault
injection (admin key) and an API request log.

The data is synthetic and deterministic. Its deliberate inconsistencies are:
* a missing capability tag
* an uncatalogued system
* end-of-support databases
* SFTP vs REST and SOAP vs REST mismatches
* a regulatory hold
* mixed-case emails
* scenario faults

## 8. Orkes integration

Workers poll Orkes outbound, so Orkes Cloud never needs to reach localhost. The
only inbound path is the optional HTTP task, which needs a tunnel. See
[docs/ORKES_INTEGRATION.md](docs/ORKES_INTEGRATION.md), which also covers the
honest status of HUMAN tasks on a real cluster.

## 9-12. LLM, LangGraph agent, rule engine, risk

* LLM integration points (7) and their guards: [ARCHITECTURE.md section 9](docs/ARCHITECTURE.md#9-llm-integration-points).
* Agent graph: `gather_context -> score_risk -> reason -> validate (retry up to agent.max_reasoning_iterations) -> policy_guard` (`agents/assessment_agent.py`).
* Rules: `config/rules.yaml` (assessment rules R-001 to R-020, error classes, discrepancy classes, playbooks, governance policies). Each rule is traceable by its ID and the facts it used.
* Risk score: 0-100 from configurable weights. Final risk = max(score level, rule floor, agent level).

## 13. Migration planning

`backend/planner.py`: topological, dependency-aware, sequencing classes, wave-size
cap, reconciliation scope per wave. Architects can *edit and approve*
(`[{"system_id": "B-ACH", "action": "KEEP"}]`, `{"min_wave": n}`); edits that
contradict a mandatory rule are refused.

## 14. Human-in-the-loop

Every gate is: record PENDING, then HUMAN task (the workflow pauses), then record
the decision. The decision captures approver identity (checked against the
group), timestamp, comment and edits.
* **Escalation:** after the deadline the request escalates to the next group. At the end of the chain it times out and is treated as rejected.
* **Where to decide:** the dashboard, `scripts/approve.py`, or the Orkes UI.
* **Local mode:** the local executor's `DatabaseApprover` blocks until a person decides. This is the clearly labelled local alternative to Orkes HUMAN tasks.

## 15-16. Self-healing and reconciliation

See the POC 5 and POC 6 diagrams in [ARCHITECTURE.md](docs/ARCHITECTURE.md).
The LLM can only pick from `self_heal.safe_actions`. Mapping changes and
fallback always need a person. Reconciliation auto-fixes are capped by
`auto_fix_limit` and only touch rows that came from the acquired bank.

## 17. Agent evaluation

[docs/AGENT_EVALUATION.md](docs/AGENT_EVALUATION.md):
* 20-case benchmark, 14 metrics.
* Why not Agno.
* What the current numbers do and do not show: no real LLM has been evaluated yet.

## 18. Configuration-driven mergers

| File | Contents |
|---|---|
| `config/mergers/<id>.yaml` | one per merger; validated by `python -m backend.config validate <id>` |
| `config/rules.yaml` | shared rules |
| `config/mappings/<pair>.yaml` | field and code mappings for one bank pair |

`mrg-077` differs from `mrg-042` only in configuration: other banks,
MM/DD/YYYY dates, other codes, wave size 3, sign-off only at HIGH, auto-fix limit 100.

## 19. Setup

Windows, macOS or Linux with Python 3.12. Docker is optional.

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt   # (bin/ on macOS/Linux)
python -m scripts.init_env            # .env with random API keys and secrets
python -m scripts.local_postgres start   # PostgreSQL 16 via pgserver; writes DB URLs to .env
                                         # (or: docker compose up -d postgres)
python -m scripts.setup_database      # Alembic migrations for all 5 databases + seed data
python -m workflows.build             # regenerate workflows/defs (already committed)
```

## 20. Tests

```bash
python -m pytest                      # 89 tests: unit, integration (PostgreSQL), 18 end-to-end
python -m pytest tests/end_to_end -k scenario_6     # one scenario
```

Tests create their own databases (`test_*`) through the Alembic migrations and
never read `.env`. Last run: **89 passed** (`docs/evidence/test_results.txt`).

## 21. Demo

Local executor, everything on one machine:

```bash
python -m scripts.run_stack           # Bank A-D on :8101-8104, control API + dashboard on :8100
# browser: http://127.0.0.1:8100  ->  choose scenario, "Start local run", approve in "Pending approvals"
python -m scripts.start --local --scenario demo --auto        # same run, scripted approvals, in the terminal
python -m scripts.start --local --scenario rollback --auto
python -m scripts.start --local --merger mrg-077 --scenario demo --auto
python -m agents.evaluation.evaluate --inprocess
```

Scenarios: `happy`, `demo`, `exceptions`, `rollback`, `transient`, `unsafe`
(`scripts/scenarios.py`).

On Orkes (needs an application key in `.env`; see the checklist in
[ORKES_INTEGRATION.md](docs/ORKES_INTEGRATION.md#first-run-on-the-cluster-checklist)):

```bash
python -m scripts.deploy
python -m workers.main &              # plus: python -m scripts.run_stack
python -m scripts.start --scenario demo
python -m scripts.show --wait
python -m scripts.approve --yes --by carol.cab
python -m scripts.show --sync         # copy the execution tree into SQL
```

### Verification log (this build)

| What | Result |
|---|---|
| Test suite | 89 passed against PostgreSQL 16.2 |
| Live stack: 4 banks + control API, separate processes and ports, real HTTP | `demo` merger COMPLETED in 36 s |
| HTTP task | POC 5 health-check task called the live Bank A server (200); an unreachable URL handled as an optional failure |
| Interactive approvals over the live control API (`mrg-077`) | 6 gates, each paused until the named approver decided; COMPLETED |
| Alembic | all 5 databases built from empty by the migrations (15 tables per bank, 21 control-plane, + version tables) |
| Baseline "42 runs" | reproduced from commit `80df01c` (`docs/evidence/baseline_run_counts.json`) |
| Orkes cluster (Orkes 5.6.2) | all 7 scenarios + the failureWorkflow chain PASS on developer.orkescloud.com (see docs/ORKES_INTEGRATION.md) |

## 22. Limitations and future scope

* **Orkes:** verified on an Orkes developer cluster (5.6.2): all scenarios, HUMAN tasks, retries and failureWorkflow. Two cluster-only fixes came out of it (HUMAN config under `inputParameters.__humanTaskDefinition`; `$schema` in the form). Group assignment of HUMAN tasks is opt-in (`--assign-groups`) and was not tested because the groups do not exist in that account.
* **No real LLM evaluated.** Provider code for OpenAI-compatible endpoints and Anthropic is unit-tested against mocked HTTP. Run the evaluation with a key to get model numbers.
* **Not in use: BUSINESS_RULE, LLM_CHAT_COMPLETE, AI prompt templates and Orkes event handlers.** Rules and LLM calls run in workers (documented trade-off). A CSV export for business-rule sheets is provided.
* **docker-compose.yml** is written but was not run (no Docker on the build machine). The same services were run as processes.
* **Local executor parallelism:** fork branches run sequentially; Orkes runs them in parallel.
* **Mock banks are synthetic.** The Kinective adapter slot is the `BankClient` subclass pattern in `backend/adapters/bank_client.py`.
* **Future work:**
  * reconciliation TIMING class (wait and recheck)
  * cutover-window scheduling with Orkes WAIT `until`
  * per-item partial rollback
  * authentication for the dashboard (SSO) instead of a shared control key
