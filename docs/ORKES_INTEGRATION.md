# Orkes integration: how it connects, and what is verified

## How Orkes reaches the banks

```
Orkes workflow --(task queue)--> worker polls over outbound HTTPS --> bank adapter --> bank REST API --> bank PostgreSQL
                 <--(task result)-- worker POST /tasks                                    (each bank its own process + DB)
```

1. **How Orkes reaches the backend.** It does not. Workers (`python -m workers.main`, conductor-python SDK) poll Orkes over outbound HTTPS with an application key (`CONDUCTOR_AUTH_KEY/SECRET`). This is why Orkes Cloud can drive banks that sit on a laptop or inside a bank network without any inbound firewall rule or tunnel.
2. **Which service receives the request.** The worker registered for the task name (60 task definitions in `workflows/defs/_taskdefs.json`, one Python function each in `workers/*.py`).
3. **Which API endpoints are called.** Through `backend/adapters/bank_client.py` only, for example:
   `GET /bank-b/inventory`, `GET /bank-b/txn-journal?offset&limit&from_key&to_key`, `POST /bank-a/migrate/{entity}` (Idempotency-Key), `POST /bank-a/migrate/rollback`, `POST /bank-a/integrations/onboard`, `POST /bank-a/integrations/{id}/credentials/rotate`, `PUT /bank-b/integrations/{id}/route`, `GET /bank-a/logs`, `GET /{bank}/health`.
4. **Which database is queried.** The bank's own database (`bank_a`, `bank_b`, ...). Workers additionally write results to `merger_control`.
5. **How the response returns to Orkes.** The worker's return value becomes the task's `outputData`; later tasks read it with `${ref.output...}`; each workflow returns the shared contract.
6. **How workflow results are stored.** Business results are written by the workers to `merger_control` while they run (plans, items, approvals, heals, discrepancies, rollbacks, audit, report). Execution metadata is copied with `python -m scripts.show --sync` (Orkes API -> `workflow_executions`, `engine=ORKES`); the local executor records it directly (`engine=LOCAL_EXECUTOR`).
7. **How failures propagate.** Transient bank errors (timeouts, 5xx, 429) raise in the worker, so the task fails and Orkes retries it with the task definition's policy (`retry_policies.orkes_task`, default 2 retries, exponential). Business errors (401, 422, 404) are returned as data and handed to POC 5. A configuration error raises `NonRetryableException` (terminal), the workflow fails, and its `failureWorkflow` (`failure_to_event`) turns it into an event for POC 1.

### The one inbound path: HTTP tasks

`poc5_self_heal` contains an Orkes `HTTP` task (`http_health_check`) that runs when `context.healthCheckUrl` is set. Orkes executes HTTP tasks from its own servers, so **the URL must be reachable from Orkes Cloud**. For a laptop demo, expose the bank with a tunnel and pass the public URL:

```bash
cloudflared tunnel --url http://127.0.0.1:8101        # or: ngrok http 8101
python -m scripts.start --scenario demo --health-url https://<tunnel-host>/bank-a/health
```

Without `healthCheckUrl` the SWITCH skips the HTTP task and the worker-based health check is used.

## Configuration: YAML vs Orkes environment variables, secrets, business rules

| Setting | In this repo | In Orkes |
|---|---|---|
| Bank endpoints | `banks.*.api_base_url: ${BANK_A_API_URL}` | worker environment; for HTTP tasks Orkes environment variables (`${workflow.env.bank_a}`) |
| Credentials, partner secrets | `${BANK_A_API_KEY}`, `self_heal.secret_refs` -> env | Orkes secrets (`${workflow.secrets.X}` for HTTP tasks) or the worker host's secret store |
| Rules (assessment, error classes, discrepancies, playbooks) | `config/rules.yaml`, evaluated by workers | BUSINESS_RULE spreadsheets once hosted at a URL the cluster can reach: `python -m backend.rules export-csv out/` produces the sheets |
| Approver groups, escalation | `approvals.groups` | HUMAN task assignment policies (`humanTaskDefinition.assignments`, SLA minutes) |
| LLM instructions | `agents/prompts/*.yaml` | Orkes AI prompt templates (not deployed; see below) |
| Waves, windows, limits, tolerances | merger YAML | same file, read by workers through `correlationId` |

## Verified on Orkes

| Scenario (Orkes 5.6.2, developer.orkescloud.com) | Orkes status | Merger status | Executions | Time |
|---|---|---|---|---|
| mrg-042 demo (401 + mapping + 12 missing transactions) | COMPLETED | COMPLETED | 50 | 217 s |
| mrg-042 happy | COMPLETED | COMPLETED | 40 | 149 s |
| mrg-042 exceptions | COMPLETED | COMPLETED_WITH_EXCEPTIONS | 50 | 203 s |
| mrg-042 rollback | COMPLETED | ROLLED_BACK | 29 | 120 s |
| mrg-042 transient (Orkes task retries, then POC 5) | COMPLETED | COMPLETED | 41 | 162 s |
| mrg-042 unsafe (architect rejects) | COMPLETED | BLOCKED | 16 | 47 s |
| mrg-077 demo (second merger) | COMPLETED | COMPLETED | 35 | 152 s |
| failureWorkflow chain (worker crash) | rollback_wave FAILED -> failure_to_event -> poc1_orchestrator -> poc5_self_heal | ESCALATED | 4 | - |

Every human gate was a real Orkes HUMAN task, completed through the Orkes human-task API by `scripts/orkes_e2e.py`
(decisions recorded with approver identity in `approval_records`). Evidence: `docs/evidence/orkes_e2e_*.json`,
`docs/evidence/orkes_failure_chain.txt`. Execution counts on Orkes equal the local executor's for every scenario.

Fixes the cluster forced (not visible in local tests):

* Orkes silently drops a task-level `humanTaskDefinition`; it must be `inputParameters.__humanTaskDefinition`.
* Completing a HUMAN task fails with `Schema tag not present` unless the form's JSON Schema has `$schema`.
* The human-task API claims a task once; `complete_approval` now skips the claim when it is already claimed.

## What is implemented, simulated, or needs an Orkes account

| Capability | Status | Evidence |
|---|---|---|
| Workflow definitions (12), sub-workflows, SIMPLE workers | Implemented; definitions generated and statically validated; executed end to end by the local executor | `tests/unit/test_workflow_definitions.py`, `tests/end_to_end/*` |
| FORK_JOIN, FORK_JOIN_DYNAMIC + JOIN, SWITCH (graaljs), DO_WHILE, INLINE, TERMINATE | Implemented; JavaScript evaluated with V8 in the local executor | same |
| HUMAN tasks (assignment to groups, SLA, user form `merger_approval`) | Implemented and **verified on Orkes 5.6.2**: tasks pause, are claimed and completed through `/human/tasks/{id}/claim` and `/update?complete=true` | all Orkes scenario runs. Group assignment (`--assign-groups`) not tested: groups must exist |
| WAIT tasks (OSS Conductor) | Implemented as a build option | built and validated in tests |
| HTTP task | Implemented; executed locally against a live bank server | `scripts.start --health-url` run (see README "Verification log") |
| failureWorkflow | Implemented (`failure_to_event` on 11 workflows); **verified on Orkes** | e2e test + `docs/evidence/orkes_failure_chain.txt` |
| Task retries / retry logic | Task definitions carry the YAML retry policy; **verified on Orkes** (retryCount 0 -> 1 -> 2, then optional failure -> POC 5) | e2e test + Orkes `transient` run |
| correlationId | Merger id on every run, inherited by sub-workflows | all e2e tests |
| Secrets / environment variables in Orkes | Documented mapping; workers read env | not configured on a cluster |
| BUSINESS_RULE tasks | Not used (needs hosted sheet); CSV export provided | `backend/rules.py export-csv` |
| LLM_CHAT_COMPLETE / AI prompt templates | Not used; LLM calls are made by workers through `agents/llm.py` (provider-neutral, testable offline) | documented trade-off |
| Event handlers / webhooks | `failure_to_event` POSTs to `exception_handling.failure_webhook_url` when set; Orkes event handlers not configured | - |
| Execution monitoring | Orkes UI; `scripts/show.py` tree + sync into SQL; dashboard | - |

## First run on the cluster (checklist)

1. Orkes UI > Applications: create an application with *worker* and *metadata* permissions, create an access key, put it in `.env`.
2. `python -m scripts.deploy --dry-run`, then `python -m scripts.deploy`. If the human form template call fails, create `merger_approval` from `workflows/defs/_human_form.json` in the UI, or deploy with `--approval-task WAIT`.
3. Create groups `architecture-review`, `change-board`, `program-owner`, `data-governance`, `recon-team`, `on-call-integration` (and the escalation groups) and add users.
4. Start banks and workers: `python -m scripts.run_stack` and `python -m workers.main` (same machine or network).
5. `python -m scripts.start --scenario demo`; watch in the Orkes UI or `python -m scripts.show --wait`; approve in the Orkes UI, the dashboard (`ORCHESTRATOR=orkes`) or `python -m scripts.approve --yes --by carol.cab`.
6. `python -m scripts.show --sync` to copy the execution tree into `workflow_executions`.
