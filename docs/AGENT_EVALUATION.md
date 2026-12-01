# Agent evaluation

## Framework decision: why not Agno (yet)

The review asked whether Agno (or another evaluation framework) adds value.

* **LangGraph stays the agent runtime.** The assessment agent needs an explicit
  state machine (tool calls, a bounded validate-and-retry loop, a final policy
  guard). That is what LangGraph is for, and it already runs inside an Orkes
  worker ("bring your own agent").
* **Agno is primarily an agent framework.** Its evaluation features (accuracy,
  performance and reliability evals) are designed around Agno agents. Using
  them would mean wrapping or re-implementing the agent in a second framework.
  Two overlapping agent frameworks would make the POC harder to explain and
  maintain without measuring anything we cannot already measure.
* **What we need is domain-specific.** Policy compliance (did a mandatory rule
  survive?), approval recall, evidence that cites real facts, and tool-call
  correctness against our own tools are not generic metrics. A small in-repo
  harness (`agents/evaluation/evaluate.py`, ~250 lines) measures exactly these
  and runs offline in CI.
* **Upgrade path.** The harness emits JSON per assessment. The same rows can be
  sent to an observability/eval service (LangSmith, Agno evals, Arize Phoenix)
  later if the team wants dashboards over time. The deck's "an Agno agent could
  take the same slot" still holds: any agent that returns the
  `AssessmentAnswer` schema can replace the LangGraph node.

## What is measured

Benchmark: `agents/evaluation/benchmark.yaml`. It holds 20 cases, every
acquired-bank system in both mergers, each with an expected recommendation,
risk level, required approval groups, the evidence facts a good answer should
cite, and a written rationale.

| Metric | Definition |
|---|---|
| recommendation_accuracy | final KEEP/REPLACE/MIGRATE equals expected |
| risk_accuracy | final risk level equals expected |
| approval_recall | required approval groups include the expected ones |
| brier_score, expected_calibration_error | confidence vs correctness |
| evidence_completeness | share of expected fact keys cited as evidence |
| structured_validity / raw_llm_valid_rate | final outputs valid / raw LLM answers parsed and schema-valid |
| consistency | identical recommendation across repetitions |
| policy_compliance / policy_overrides | mandatory rule decision preserved / times the guard had to override the agent |
| tool_call_correctness | the agent called exactly the expected tools |
| unsupported_evidence_items | evidence citing facts that do not exist (hallucination proxy) |
| validation_retries | answers rejected by the validator |
| latency, tokens, cost | per assessment, from provider usage and configured prices |

Run it:

```bash
python -m agents.evaluation.evaluate --inprocess                       # none + stub, 3 repetitions
LLM_PROVIDER=openai LLM_MODEL=... LLM_API_KEY=... python -m agents.evaluation.evaluate --inprocess --providers openai --repetitions 5
```

## Results (this build)

`reports/evaluation/latest.md`, 20 cases x 3 repetitions:

| Metric | none (deterministic analyst) | stub (LLM code path, test double) |
|---|---|---|
| recommendation_accuracy | 1.00 | 1.00 |
| risk_accuracy | 1.00 | 1.00 |
| approval_recall | 1.00 | 1.00 |
| brier_score / ECE | 0.028 / 0.105 | 0.027 / 0.108 |
| evidence_completeness | 1.00 | 1.00 |
| structured_validity | 1.00 | 1.00 |
| consistency | 1.00 | 1.00 |
| policy_compliance | 1.00 | 1.00 |
| tool_call_correctness | 1.00 | 1.00 |
| unsupported_evidence_items | 0 | 0 |
| latency mean / p95 | 9.7 / 12 ms | 16.3 / 20 ms |

### How to read these numbers (important)

* **No real LLM was evaluated.** No API key was available while building. The
  `stub` provider is a deterministic test double. It proves the LLM plumbing
  works (prompt, JSON parsing, schema validation, retries, guard, token
  accounting); it says nothing about any real model.
* **The `none` result is not an independent measurement.** The benchmark
  expectations and the deterministic analyst were written by the same author,
  so 100% mainly shows they are consistent with each other. The benchmark
  should be reviewed by the team's architects. Its real use is to compare a
  real LLM against those reviewed expectations.
* Calibration (ECE ~0.1) shows under-confidence: correct answers with
  confidence 0.65 to 0.85 (interface conversions, unresolved dependencies).
  That is deliberate, since those cases must reach an architect.

### A finding the evaluation produced

The first evaluation run (`reports/evaluation/evaluation-20261119-185129.*`)
found two stub-mode mismatches:
* B-FEDLINE expected MEDIUM, got LOW.
* B-WIRE expected HIGH, got MEDIUM.

Cause: the LLM tagged the uncatalogued FedLine terminal as `wire_transfers`.
That made its capability count as known, which removed B-WIRE's "unresolved
dependency" protection.

Fix: an LLM-inferred capability is now provisional. Dependencies on it stay
unresolved, and the system itself needs architecture review under new rule
R-016 (`config/rules.yaml`, `backend/rules.py`). The re-run passes. This is the
kind of regression the harness exists to catch.
