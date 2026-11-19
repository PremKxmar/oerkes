# Agent evaluation report

Generated 2026-11-19T18:52:07+00:00 - benchmark agents\evaluation\benchmark.yaml - 3 repetition(s).

Provider `none` = deterministic analyst inside the LangGraph agent (no LLM). Provider `stub` = test double that exercises the LLM code path; it is **not** a language model, so its numbers say nothing about any real model. Run with a configured provider for real-model results.

| Metric | none | stub |
|---|---|---|
| cases | 20 | 20 |
| repetitions | 3 | 3 |
| assessments | 60 | 60 |
| agent_assessments | 27 | 30 |
| recommendation_accuracy | 1.0 | 1.0 |
| recommendation_accuracy_review_cases | 1.0 | 1.0 |
| risk_accuracy | 1.0 | 1.0 |
| approval_recall | 1.0 | 1.0 |
| brier_score | 0.028 | 0.0272 |
| expected_calibration_error | 0.105 | 0.1075 |
| evidence_completeness | 1.0 | 1.0 |
| structured_validity | 1.0 | 1.0 |
| raw_llm_valid_rate | None | 1.0 |
| consistency | 1.0 | 1.0 |
| policy_compliance | 1.0 | 1.0 |
| policy_overrides | 0 | 0 |
| tool_call_correctness | 1.0 | 1.0 |
| unsupported_evidence_items | 0 | 0 |
| validation_retries | 0 | 0 |
| latency_ms_mean | 9.7 | 16.3 |
| latency_ms_p95 | 12 | 20 |
| llm_calls | 0 | 30 |
| tokens_in | 0 | 14325 |
| tokens_out | 0 | 4185 |
| cost_usd | 0 | 0.0 |

## Mismatches (none)

- none

## Mismatches (stub)

- none
