# Absorbing an acquired bank's tech stack: final POC

*Technical pitch, second review. Updates `orkes_poc_workflows_v3.pdf`. One section per slide.*

---

## 1. What the first review asked for

* "The banks are Python dictionaries": the POC needs real systems with SQL databases and APIs.
* "How does Orkes actually reach a bank?"
* "Where is the agentic AI beyond one compare step? Where is the LLM?"
* "Why 42 runs? Why a maximum of 5 iterations?"
* "Show a whole merger: risk, plan, approvals, failures, rollback, the final status."
* "Prove a second merger is only configuration."

---

## 2. First review vs final implementation

| Area | First review | Final |
|---|---|---|
| Banks | in-memory dict, one shared shape | 4 banks, each its own **PostgreSQL** database and **API process**, two different schema families and contracts |
| Databases | none | 5 databases: **15 tables per bank, 21 in the control plane**, FKs, indexes, **Alembic** migrations |
| Orkes path | workers -> mock HTTP | workers poll Orkes -> adapter -> bank API -> SQL; HTTP task path with tunnel; failureWorkflow -> event -> POC 1 |
| Workflows | 12 (old names, old statuses) | the deck's 12 with its outputs (RECOVERED/FALLBACK/ESCALATED, MATCHED/EXCEPTIONS, ...) and HUMAN tasks |
| Decisions | MIGRATE/REHOST/KEEP by capability lookup | **KEEP/REPLACE/MIGRATE** per system: 10 traceable assessment rules + LangGraph agent + policy guard |
| Planning | waves fixed by component type | **dependency-aware** waves, wave-size cap, architecture review with **edit-and-approve** |
| LLM | 1 step, OpenAI only | **7 integration points**, provider-neutral (OpenAI-compatible, Anthropic), JSON-schema validated, never executes anything |
| Approvals | WAIT, skippable with `autoApprove` | 9 gate types, approver identity enforced, comments and edits recorded, **escalation and fail-safe timeout**, no auto-approve flag |
| Reconciliation | hash compare of 3 entities | field-level compare after code/date/amount mapping, **control totals**, classification, auto-fix limit, exception queue |
| Rollback | cleared everything in the target | removes **only the wave's tagged rows**, archives them first, restores routes, **verifies** |
| Reporting | text in workflow output | 19-section report in SQL, REST API, **dashboard**, JSON/CSV/Markdown |
| Tests | 8 worker tests + static checks | **89 tests**: unit, PostgreSQL integration, **18 end-to-end** scenario runs of the 12 definitions |

---

## 3. Architecture

```
Orkes: 12 workflows  <--poll (outbound HTTPS)-->  workers  --adapter-->  Bank A API -- bank_a (PostgreSQL)
                                                    |                    Bank B API -- bank_b (PostgreSQL)
                                                    |-- rules, planner, mappings, LangGraph agent, LLM provider
                                                    '-- merger_control (PostgreSQL): plans, approvals, heals, recon, audit
                                     dashboard + control API: approvals, reports
```

* Orkes never needs inbound access to the banks.
* Deterministic rules decide what is mandatory; the agent recommends; Orkes orchestrates; people approve.

---

## 4. Two real banks that disagree

| | Bank A (acquirer) | Bank B (acquired) |
|---|---|---|
| Core | Atlas Core 12, PostgreSQL 16 | LegacyCore 8.2, Oracle 12c (end of support) |
| Customer | `date_of_birth` DATE | `dob` text `DD/MM/YYYY` |
| Accounts | `CHECKING`, NUMERIC balance | `CHK`, balance in cents |
| Transactions | signed amount | amount + `D/C` flag, `BPY` channel code |
| Inventory API | `applications[]`, camelCase, page tokens | `sys_catalog[]`, tiers, offset/limit |

Deliberate gaps a real estate has:
* a system with no capability tag
* an uncatalogued FedLine terminal
* SFTP vs REST
* a regulatory hold

---

## 5. Agentic assessment, with hard boundaries

```
rules (R-001..R-020) --conclusive--> recommendation
        '--otherwise--> LangGraph: gather_context(tools) -> score_risk -> reason(LLM) -> validate (<=3 tries) -> policy_guard
```

* "The acquirer's core stays" and "the acquired core is never migrated automatically" are **mandatory rules**. The agent cannot override them.
* Evidence must cite real facts. Invalid answers are retried, then the deterministic analyst is used.
* Low confidence, core-linked items or LLM-inferred capabilities go to **architecture review**.

**Demo result (mrg-042), 26 systems:**
* 20 decided by rules, 6 by the agent.
* B-CORE: MIGRATE, HIGH.
* B-LOS: MIGRATE in a later wave (core-linked).
* B-WIRE, B-FEDLINE, B-AML: retained.

---

## 6. The generated plan

| Wave | Contents | Gate |
|---|---|---|
| 1 Foundation | identity, certificates, logs, hosting: REPLACE | change board |
| 2 Core data + integrations | B-CORE data, bill-pay, ACH, VPN | change board; reconcile customers, accounts, balances, transactions |
| 3 Apps / integrations | card link, online banking | change board |
| 4 Core-linked | loan origination | change board; reconcile loans |

The order is built from the dependency graph (loans reference core customers), not hard-coded.

---

## 7. Cut over, heal, reconcile (the deck's wave-2 story, now real)

* **401** on bill-pay onboarding: POC 5 rotates the credential from the secret store and retries. **RECOVERED**.
* **422** on customers (`13/11/1996` is not a date): POC 5 proposes the mapping, data governance approves it, the load is retried. **RECOVERED**.
* **12 transactions** silently dropped: POC 6 finds them. "All 12 have channel BILL_PAY; incident: B-BILLPAY CREDENTIAL_EXPIRED". POC 5 replays them and the second check is **MATCHED**.

**Final status: COMPLETED.** 50 workflow executions, 7 approvals, 6.3 s on the local executor, 36 s over the live HTTP stack.

---

## 8. When it cannot be fixed

**Scenario `rollback`:** the token service is down.
1. POC 5 cannot recover, so the change board approves a **fallback**.
2. The wave fails, so the change board approves a **rollback**.
3. 738 migrated rows are archived and removed, routes are restored, and the result is verified.
4. Wave 1 stays.

**Final status: ROLLED_BACK.**

Other scenarios:

| Scenario | What happens | Final status |
|---|---|---|
| `exceptions` | 3 corrupted emails auto-fixed; an unmappable loan goes to the recon team, who accept it | COMPLETED_WITH_EXCEPTIONS |
| `unsafe` | the architect rejects the plan; nothing is migrated | BLOCKED |
| no answer before the deadline | escalated, then timed out | BLOCKED (fail-safe) |

---

## 9. Second merger: configuration only

Bank C acquires Bank D. Changed: one merger YAML and one mapping file.
* MM/DD/YYYY dates
* DDA/SAV/CD codes
* a safe-deposit system with no equivalent
* wave size 3
* sign-off only at HIGH

Same 12 workflows, workers and rules. Result: **COMPLETED** (35 executions).

---

## 10. The two questions from the first review

* **42 runs** = the number of workflow executions in one first-round `demo` merger. Reproduced from the old commit: 1 + 1 + 13 + 1 + 1 + 13 + 3 + 1 + 2 + 6 = 42 (happy 35, rollback 30). It is not a limit.
* **Max 5** does not exist in the first-round code. The real limits now are separately named:

| Limit | Value |
|---|---|
| agent reasoning attempts | 3 |
| LangGraph recursion limit | 25 |
| LLM transport retries | 2 |
| Orkes task retries | 2 |
| transient retries in POC 5 | 3 |
| repair rounds | 3 |
| auto-fix limit | 250 |
| approval escalation | after 24 h |

  Each limit's behaviour when reached is documented and tested.

---

## 11. Agent evaluation

20-case benchmark, 14 metrics. They include accuracy, calibration, evidence completeness, policy compliance, tool-call correctness, unsupported evidence, latency, tokens and cost.

**Value:** the harness caught a real safety regression. An LLM-inferred capability lowered B-WIRE's risk. It led to new rule R-016: an inferred capability is provisional until an architect confirms it.

**Honesty:** no real LLM was evaluated yet (no key). Agno was not added: it is a second agent framework, and our metrics are domain-specific.

---

## 12. Live demo script (8 minutes)

1. `python -m scripts.run_stack`, open the dashboard. Show two banks, two contracts, five databases.
2. Start `demo` with **"wait for people"**. Approve:
   * the architecture review (show the agent's reasoning and rule IDs)
   * the program sign-off
   * wave 1
3. Wave 2:
   * Watch the 401 heal itself.
   * Approve the date mapping as `dana.data`.
   * Show the 12 missing transactions being explained and replayed.
4. Finish. Show the final status, report download and audit trail.
5. Run `rollback` with scripted approvals. Show restored routes and the rollback record.
6. Run `mrg-077`. Same workflows, different bank.

---

## 13. What is left, and what we need

* **Orkes: done.** All 7 scenarios and the failureWorkflow chain pass on an Orkes developer cluster (5.6.2), with real HUMAN tasks. Next: create the approver groups so tasks are assigned to people in the Orkes inbox (`--assign-groups`).
* **LLM key**, to evaluate a real model against the benchmark (architects to review the benchmark).
* **Later:**
  * BUSINESS_RULE sheets (CSV export exists)
  * cutover-window scheduling with WAIT `until`
  * Kinective sandbox adapter
  * SSO for the dashboard
