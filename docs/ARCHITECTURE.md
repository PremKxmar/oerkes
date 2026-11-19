# Architecture

Diagrams are Mermaid (rendered by GitHub and most Markdown viewers). Every box
names the module that implements it.

## 1. Overall system

```mermaid
flowchart LR
  subgraph Orkes["Orkes Conductor (cloud) - or the local executor in tests"]
    WF["12 workflows<br/>workflows/defs/*.json"]
  end
  subgraph Workers["Worker process (bank network / laptop)<br/>python -m workers.main"]
    W1["POC 1 workers"]:::w
    W2["POC 2 workers + LangGraph agent"]:::w
    W5["POC 5 workers"]:::w
    W6["POC 6 workers"]:::w
    WM["migrate / rollback / events"]:::w
    AD["backend/adapters/bank_client.py"]
    RL["rules engine, planner,<br/>transform, LLM provider"]
  end
  subgraph Banks["Mock banks (own process, own DB)"]
    BA["Bank A API :8101<br/>modern contract"] --- DA[("bank_a<br/>PostgreSQL")]
    BB["Bank B API :8102<br/>legacy contract"] --- DB[("bank_b<br/>PostgreSQL")]
  end
  CP[("merger_control<br/>PostgreSQL")]
  API["Control API + dashboard :8100<br/>backend/api/app.py"]
  LLM["LLM provider<br/>(optional: OpenAI-compatible / Anthropic)"]
  WF -- "tasks (workers poll over HTTPS)" --> Workers
  Workers -- "results" --> WF
  AD -- "REST + X-API-Key" --> BA & BB
  Workers -- "plans, approvals, heals, recon, audit" --> CP
  RL -. "structured JSON prompts" .-> LLM
  API --> CP
  API -- "complete HUMAN task" --> Orkes
  People(("Approvers")) --> API
  classDef w fill:#eef,stroke:#88a
```

## 2. Bank -> database -> API -> Orkes connectivity

```mermaid
sequenceDiagram
  participant O as Orkes (cloud)
  participant W as Worker (poller)
  participant A as Bank adapter
  participant API as Bank B API (FastAPI)
  participant DB as bank_b (PostgreSQL)
  participant C as merger_control
  W->>O: GET /tasks/poll/batch/poc2_fetch_inventory (outbound HTTPS)
  O-->>W: task {correlationId: mrg-042, bankId: bank_b}
  W->>A: client_for(cfg, "bank_b").inventory()
  A->>API: GET /bank-b/inventory (X-API-Key from env/secret)
  API->>DB: SELECT applications, technology_systems, dependencies, integrations
  DB-->>API: rows
  API-->>A: {"sys_catalog": [...]} (legacy contract)
  A-->>W: normalised systems (one schema for both banks)
  W->>C: INSERT inventory_snapshots, audit_events
  W->>O: POST /tasks {status: COMPLETED, outputData}
  Note over W,O: retryable error -> task FAILED -> Orkes retries (task def)<br/>business error (401/422) -> returned as data -> POC 5
```

Orkes Cloud never calls the banks or the workers: workers poll outbound. The
only inbound path is the optional HTTP health-check task in POC 5, which needs a
public URL (see ORKES_INTEGRATION.md).

## 3. The twelve workflows

```mermaid
flowchart TB
  F[failure_to_event<br/>failureWorkflow of 11 workflows] -->|INTEGRATION_FAILURE| O
  O[poc1_orchestrator<br/>route + govern + finalize] -->|MERGER_MIGRATION| S2[poc2_stack_assessment]
  S2 -->|dynamic fork| AC[poc2_assess_capability<br/>rules -> LangGraph agent]
  O --> G[shared_governance<br/>AUTO / APPROVE / REJECT]
  O --> E[poc1_execute_plan<br/>DO_WHILE per wave]
  E -->|dynamic fork| M[migrate_integration]
  E -->|dynamic fork, failures| H[poc5_self_heal]
  E --> V[verify_and_repair<br/>DO_WHILE max repairs]
  V --> R[poc6_reconcile]
  R -->|dynamic fork| CB[poc6_compare_batch]
  V --> H
  E --> RB[rollback_wave]
  O -->|SELF_HEAL| H
  O -->|RECONCILIATION| V
  O -->|ROLLBACK| RB
```

| # | Workflow | Orkes features | Returns |
|---|---|---|---|
| 1 | poc1_orchestrator | SIMPLE, SWITCH, INLINE, HUMAN, SUB_WORKFLOW, TERMINATE | merger status: COMPLETED / COMPLETED_WITH_EXCEPTIONS / BLOCKED / ROLLED_BACK / FAILED |
| 2 | poc1_execute_plan | DO_WHILE, HUMAN, FORK_JOIN_DYNAMIC, SWITCH, SUB_WORKFLOW, TERMINATE | PLAN_EXECUTED / COMPLETED_WITH_EXCEPTIONS / ROLLED_BACK / BLOCKED |
| 3 | shared_governance | SIMPLE, SWITCH, HUMAN | AUTO / APPROVED / REJECTED |
| 4 | verify_and_repair | DO_WHILE, SUB_WORKFLOW, SWITCH, INLINE | MATCHED / EXCEPTIONS |
| 5 | poc2_stack_assessment | FORK_JOIN, FORK_JOIN_DYNAMIC, SWITCH, HUMAN | PLAN_READY / BLOCKED |
| 6 | poc2_assess_capability | SIMPLE, SWITCH | ASSESSED (KEEP/REPLACE/MIGRATE per system) |
| 7 | poc5_self_heal | SWITCH, INLINE, HUMAN, HTTP | RECOVERED / FALLBACK / ESCALATED |
| 8 | poc6_reconcile | FORK_JOIN_DYNAMIC, SWITCH, HUMAN | MATCHED / FIXED / NEEDS_REPAIR / EXCEPTIONS |
| 9 | poc6_compare_batch | FORK_JOIN, INLINE | MATCHED / MISMATCH + control totals |
| 10 | migrate_integration | SWITCH, optional SIMPLE | MIGRATED / FAILED (+ error for POC 5) |
| 11 | rollback_wave | SIMPLE | ROLLED_BACK / ROLLBACK_INCOMPLETE |
| 12 | failure_to_event | SWITCH, SUB_WORKFLOW, HUMAN | EVENT_PUBLISHED / DUPLICATE_IGNORED |

All share the contract in `contract/` and the merger id as `correlationId`.

## 4. POC 1 execution sequence (one merger)

```mermaid
sequenceDiagram
  participant Ev as Event
  participant O as poc1_orchestrator
  participant P2 as poc2_stack_assessment
  participant G as shared_governance
  participant X as poc1_execute_plan
  participant People
  Ev->>O: MERGER_ASSESSMENT (correlationId mrg-042)
  O->>O: receive (dedupe), match playbook (rule P-001)
  O->>P2: assess
  P2->>People: architecture review (HUMAN)
  People-->>P2: approve / edit / reject
  P2-->>O: PLAN_READY (or BLOCKED)
  O->>G: govern plan
  G->>People: program-owner sign-off when risk >= threshold
  G-->>O: APPROVED / AUTO / REJECTED
  loop each wave
    X->>People: change board (HUMAN)
    X->>X: migrate items in parallel, heal failures, verify
    alt wave OK
      X->>X: close wave
    else
      X->>People: rollback decision
      X->>X: rollback_wave or accept with exceptions
    end
  end
  O->>O: finalize: merger status + report saved to SQL
```

## 5. POC 2 agentic assessment

```mermaid
flowchart LR
  inv[Bank A + Bank B inventories] --> norm[normalise + keyword tags]
  norm --> deps[dependency graph]
  deps --> tag["LLM tags untagged systems<br/>(only inside the taxonomy, >= threshold,<br/>marked provisional: R-016)"]
  tag --> grp[overlap groups]
  grp --> rules{"deterministic rules<br/>config/rules.yaml"}
  rules -- conclusive --> fin
  rules -- not conclusive --> agent
  subgraph agent["LangGraph agent (agents/assessment_agent.py)"]
    g1[gather_context<br/>tools] --> g2[score_risk] --> g3[reason<br/>LLM or heuristic] --> g4{validate}
    g4 -- "invalid, attempts < max" --> g3
    g4 --> g5[policy_guard]
  end
  agent --> fin[finalize: re-check mandatory rules, persist]
  fin --> plan[dependency-aware waves<br/>backend/planner.py]
  plan --> rev{core-linked or<br/>low confidence?}
  rev -- yes --> human[architecture review HUMAN<br/>approve / edit / reject]
  rev -- no --> pub[publish plan]
  human --> pub
```

## 6. POC 5 self-healing

```mermaid
flowchart LR
  inc[incident] --> ctx[gather context:<br/>logs + health of both banks]
  ctx --> cls{error-class rules}
  cls -- known --> rec
  cls -- unknown --> llm["LLM diagnosis<br/>class + action from the safe list only,<br/>confidence >= 0.75 else ESCALATE"]
  llm --> rec{recover by class}
  rec -- TRANSIENT --> r1[backoff, retry x3]
  rec -- AUTH --> r2[rotate credential<br/>secret from env / Orkes secret]
  rec -- ROUTING --> r3[planned endpoint]
  rec -- MAPPING --> r4[propose mapping] --> ap1[data-governance HUMAN] --> r4b[activate]
  rec -- DATA_SYNC --> r5[replay records]
  r1 & r2 & r3 & r4b & r5 --> hc[health check:<br/>re-run the operation + HTTP task]
  hc -- healthy --> OK[RECOVERED]
  hc -- not healthy, cutover --> ap2[fallback HUMAN] --> FB[FALLBACK: old route restored]
  hc -- otherwise --> ap3[on-call HUMAN] --> ES[ESCALATED]
```

## 7. POC 6 reconciliation

```mermaid
flowchart LR
  scope[scope: entities, wave] --> plan[key-range batches]
  plan --> fork[[poc6_compare_batch x n]]
  fork --> b1[fetch old core + map codes/dates/cents] & b2[fetch new core rows tagged source_system]
  b1 & b2 --> cmp[match by business key,<br/>compare fields, counts, totals]
  cmp --> agg[aggregate control totals]
  agg --> cl{discrepancy rules}
  cl -- unclassified --> ex[LLM explanation<br/>may only assign SYNC_GAP / SAFE_FIELD_DRIFT]
  cl & ex --> res{resolve}
  res -- safe drift <= auto_fix_limit --> fix[correct in place: FIXED]
  res -- sync gap --> rep[NEEDS_REPAIR -> POC 5 replay]
  res -- unsafe / unexplained --> q[exception queue HUMAN]
```

## 8. Human approval flow

```mermaid
sequenceDiagram
  participant WF as Workflow
  participant Open as governance_open_approval
  participant H as HUMAN task (Orkes) / WAIT (OSS)
  participant DB as approval_records
  participant UI as Dashboard / CLI / Orkes UI
  participant Rec as governance_record_decision
  WF->>Open: subject, group, details
  Open->>DB: PENDING, due_at, escalation chain
  WF->>H: pause
  UI->>DB: decision (approver must be in the group or its escalation chain)
  UI->>H: complete task (Orkes API) - local executor polls DB instead
  alt deadline passes
    DB->>DB: escalate to next group; at chain end TIMED_OUT = rejected
  end
  H-->>Rec: output
  Rec->>DB: final record (who, when, comment, edits, channel)
  Rec-->>WF: {approved, by, comment, edits}
```

Gates: architecture review (core-linked, low-confidence, LLM-inferred, unresolved
dependency), program sign-off (plan risk >= threshold), change board per wave,
data-mapping changes, fallback during cutover, rollback decision, reconciliation
exception queue, on-call escalation, review of any LLM-suggested playbook.

## 9. LLM integration points

| Workflow / worker | Purpose | Prompt | Output schema | Guard |
|---|---|---|---|---|
| poc2_stack_assessment / poc2_tag_capabilities | tag systems keywords could not tag; list missing metadata | capability_tagging | CapabilityTag | taxonomy only, confidence >= review threshold, tag is provisional (R-016) |
| poc2_assess_capability / poc2_assessment_agent | compatibility, risk reasoning, KEEP/REPLACE/MIGRATE, sequencing | capability_assessment | AssessmentAnswer | validator (facts must exist), bounded retries, policy guard |
| poc1_orchestrator / poc1_suggest_playbook | playbook for unknown event types | event_routing | PlaybookSuggestion | allowed playbooks only, always human-reviewed |
| poc5_self_heal / poc5_llm_diagnose | diagnose unknown failures | failure_diagnosis | Diagnosis | safe actions only, confidence >= 0.75, no execution |
| poc5_self_heal / poc5_propose_mapping | mapping proposal when the mapping file has none | mapping_proposal | MappingProposal | always needs data-governance approval |
| poc6_reconcile / poc6_llm_explain | explain unclassified discrepancies | discrepancy_explanation | DiscrepancyExplanations | may only assign SYNC_GAP / SAFE_FIELD_DRIFT; else exception |
| shared_governance / governance_summarize_evidence | briefing for the approver | governance_summary | GovernanceSummary | non-binding; verdict computed first |

No LLM is called where rules decide: rules run first everywhere, and with
`LLM_PROVIDER=none` every path still completes (unknowns go to a person).

## 10. Database relationships

```mermaid
erDiagram
  mergers ||--o{ merger_banks : has
  mergers ||--o{ inventory_snapshots : captured
  mergers ||--o{ normalized_systems : assessed
  mergers ||--o{ dependency_edges : graph
  mergers ||--o{ assessments : recommends
  mergers ||--o{ migration_plans : plans
  migration_plans ||--o{ migration_waves : contains
  migration_waves ||--o{ migration_items : contains
  mergers ||--o{ approval_records : gates
  mergers ||--o{ heal_attempts : heals
  mergers ||--o{ failure_events : events
  reconciliation_runs ||--o{ reconciliation_batches : batches
  reconciliation_batches ||--o{ reconciliation_discrepancies : finds
  mergers ||--o{ rollback_records : rollbacks
  mergers ||--o{ field_mapping_registry : mappings
  mergers ||--o{ workflow_executions : runs
  mergers ||--o{ audit_events : audit
  mergers ||--o{ llm_calls : llm
  mergers ||--o{ merger_reports : reports
```

Bank databases (each bank its own database): `bank_profile`, `applications`,
`technology_systems`, `integrations`, `system_dependencies` (FK both ends to
applications), `integration_routes` (current + previous endpoint),
`api_credentials` (fingerprints only), `fault_injections`, `idempotency_keys`,
`api_request_log`, `rollback_archive`, plus the data tables of the family:

| Modern (Bank A, C) | Legacy (Bank B, D) | Differences the mapping resolves |
|---|---|---|
| customers(customer_id, first_name, last_name, date_of_birth DATE, ...) | clients(client_ref, full_name, dob TEXT) | name split, DD/MM/YYYY or MM/DD/YYYY |
| accounts(..., product_type, balance NUMERIC) | deposit_accounts(acct_type_cd, ledger_bal_cents BIGINT) | CHK->CHECKING, cents->decimal |
| loans(..., interest_rate NUMERIC) | loan_book(int_rate_bps INT) | basis points -> rate |
| transactions(amount signed, txn_type, channel) | txn_journal(amt_cents, dr_cr_ind, chan_cd) | sign from D/C, BPY->BILL_PAY |

Migrated rows carry `source_system`, `source_ref` (unique together) and
`migration_batch_id` (indexed): this is what makes ingest idempotent and
rollback safe.

## 11. Failure and rollback sequence

```mermaid
sequenceDiagram
  participant X as poc1_execute_plan
  participant M as migrate_integration
  participant H as poc5_self_heal
  participant People
  participant R as rollback_wave
  participant A as Bank A
  participant B as Bank B
  X->>M: B-BILLPAY
  M->>A: onboard integration
  A-->>M: 401 CREDENTIAL_EXPIRED
  M-->>X: FAILED (data, not an exception)
  X->>H: incident
  H->>A: rotate credential
  A-->>H: 503 token service down
  H->>People: fallback?
  People-->>H: approved (carol.cab)
  H->>B: restore old route
  H-->>X: FALLBACK
  X->>People: rollback decision
  People-->>X: approved
  X->>R: wave 2
  R->>B: restore every repointed route
  R->>A: offboard integrations; remove rows with this wave's batch ids (archived first)
  R->>A: verify: tagged rows = 0, routes on original endpoints
  R-->>X: ROLLED_BACK (wave 1 stays closed)
```

A crash (not a business error) fails the workflow instead; its
`failureWorkflow` (`failure_to_event`) records a de-duplicated event and starts
`poc1_orchestrator`, which routes it to POC 5 or a person. Runs that are
children of `poc1_execute_plan` are left to the parent (`PARENT_HANDLES`) so an
item is never healed twice.

## Deterministic facts used by the rules

`side, capability, capability_known, capability_inferred, criticality, is_core,
stateless, has_equivalent, equivalent_ids, interface_compatible,
database_platform_change, end_of_support_components, data_entities, has_data,
record_count, dependencies, dependency_count, core_linked,
unresolved_dependencies, regulatory_tags, regulatory_hold,
unmapped_required_fields, mapping_coverage, missing_metadata`
(`backend/rules.py:system_facts`).

## Risk methodology

Score 0-100 = criticality (critical 30 / high 20 / medium 10) + core-linked 15 +
4 per dependency (max 16) + interface mismatch 10 + database platform change 8 +
20 x unmapped share of required fields + unresolved dependency 25 + regulatory 8
+ data volume (2 per 1,000 records, max 8). MEDIUM >= 35, HIGH >= 65. Final risk
= max(score level, rule floor, agent level): the agent can raise risk, never
lower it. All weights and thresholds are in the merger YAML.

## Migration planning methodology

`backend/planner.py`: MIGRATE/REPLACE items only; sequencing class (FOUNDATION,
CORE_DATA, INTEGRATION, BUSINESS_APP, CORE_LINKED) from the agent or the facts;
`data_reference` dependencies strictly earlier, other dependencies same wave or
earlier; topological order with priority (class, risk, id); waves capped at
`migration.wave_size`; reconciliation scope per wave = entities of its data
items (+ balances). Cycles are reported, not guessed.
