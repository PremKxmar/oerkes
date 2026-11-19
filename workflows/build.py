"""Builds the twelve Orkes workflow definitions and the task definitions as JSON.

    python -m workflows.build                       # HUMAN approval tasks (Orkes)
    python -m workflows.build --approval-task WAIT  # WAIT approval tasks (open-source Conductor)

Writes workflows/defs/*.json. These files are what scripts/deploy.py registers
with Orkes, what the local executor (orchestration/local_conductor.py) runs in
tests, and what can be pasted into the Orkes UI. Edit this file, not the JSON.

Contract: every workflow takes {eventType, correlationId, context, payload}
and returns {status, recommendedAction, risk, evidence, correlationId}
(contract/*.schema.json). correlationId is the merger id, which is also the
name of the merger YAML, so every worker can load its configuration.

Orkes features used: SUB_WORKFLOW, SIMPLE (workers), FORK_JOIN, FORK_JOIN_DYNAMIC
+ JOIN, SWITCH (graaljs), DO_WHILE, INLINE, HUMAN (or WAIT), HTTP, TERMINATE,
failureWorkflow, correlationId, task retry policies.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

OUT = Path(__file__).resolve().parent / "defs"
OWNER = os.getenv("OWNER_EMAIL", "orkes-poc@example.com")
CONTRACT_INPUTS = ["eventType", "correlationId", "context", "payload"]
APPROVAL_TASK = os.getenv("APPROVAL_TASK_TYPE", "HUMAN")
ASSIGN_GROUPS = os.getenv("APPROVAL_ASSIGN_GROUPS") == "1"
FAILURE_WF = "failure_to_event"

CID = "${workflow.input.correlationId}"
CTX = "${workflow.input.context}"
P = "${workflow.input.payload"   # P + ".x}" -> ${workflow.input.payload.x}


# ------------------------------------------------------------------ task helpers

def simple(name, ref=None, optional=False, **inputs):
    t = {"name": name, "taskReferenceName": ref or name, "type": "SIMPLE", "inputParameters": {"correlationId": CID, **inputs}}
    if optional:
        t["optional"] = True
    return t


def inline(ref, script, **inputs):
    """script is a JS function body; inputs are available as $.name."""
    return {"name": ref, "taskReferenceName": ref, "type": "INLINE",
            "inputParameters": {"evaluatorType": "graaljs", "expression": f"(function(){{ {' '.join(script.split())} }})()", **inputs}}


def switch(ref, expression, cases, default=None, **inputs):
    return {"name": ref, "taskReferenceName": ref, "type": "SWITCH", "evaluatorType": "graaljs",
            "expression": f"(function(){{ {' '.join(expression.split())} }})()", "inputParameters": inputs,
            "decisionCases": cases, "defaultCase": default or []}


def sub(name, ref, event_type, payload, optional=False, context=CTX, correlation=CID):
    t = {"name": name, "taskReferenceName": ref, "type": "SUB_WORKFLOW", "subWorkflowParam": {"name": name, "version": 1},
         "inputParameters": {"eventType": event_type, "correlationId": correlation, "context": context, "payload": payload}}
    if optional:
        t["optional"] = True
    return t


def terminate(ref, status, output, reason):
    return {"name": ref, "taskReferenceName": ref, "type": "TERMINATE",
            "inputParameters": {"terminationStatus": status, "terminationReason": reason,
                                "workflowOutput": {"correlationId": CID, **output}}}


def static_fork(ref, branches):
    joins = [b[-1]["taskReferenceName"] for b in branches]
    return [{"name": ref, "taskReferenceName": ref, "type": "FORK_JOIN", "forkTasks": branches},
            {"name": f"{ref}_join", "taskReferenceName": f"{ref}_join", "type": "JOIN", "joinOn": joins}]


def dynamic_fork(ref, tasks_from):
    """Fan out over the {tasks, inputs} built by an INLINE task, then join."""
    return [
        {"name": ref, "taskReferenceName": ref, "type": "FORK_JOIN_DYNAMIC",
         "inputParameters": {"dynamicTasks": f"${{{tasks_from}.output.result.tasks}}",
                             "dynamicTasksInput": f"${{{tasks_from}.output.result.inputs}}"},
         "dynamicForkTasksParam": "dynamicTasks", "dynamicForkTasksInputParamName": "dynamicTasksInput"},
        {"name": f"{ref}_join", "taskReferenceName": f"{ref}_join", "type": "JOIN", "joinOn": []},
    ]


def fork_builder(ref, list_expr, workflow, event_type, ref_prefix, id_expr, payload_expr, **inputs):
    """INLINE task that turns a list into dynamic SUB_WORKFLOW tasks (each optional,
    so one failure does not stop the others; the parent inspects the results)."""
    script = f"""
      var list = {list_expr} || []; var tasks = []; var inputs = {{}};
      for (var i = 0; i < list.length; i++) {{
        var x = list[i]; var r = '{ref_prefix}_' + String({id_expr}).replace(/[^A-Za-z0-9_]/g, '_');
        tasks.push({{name: '{workflow}', taskReferenceName: r, type: 'SUB_WORKFLOW', optional: true,
                    subWorkflowParam: {{name: '{workflow}', version: 1}}}});
        inputs[r] = {{eventType: '{event_type}', correlationId: $.correlationId, context: $.context || {{}},
                     payload: {payload_expr}}};
      }}
      return {{tasks: tasks, inputs: inputs, count: list.length}};"""
    return inline(ref, script, correlationId=CID, context=CTX, **inputs)


def approval(prefix, subject_type, group, title, details, subject_id, workflow_name):
    """A human gate: record PENDING -> HUMAN/WAIT task (workflow pauses) -> record the decision.
    The decision is read from ${<prefix>_record.output} = {approved, decision, by, comment, edits, approvalId}."""
    open_ = simple("governance_open_approval", f"{prefix}_open", subjectType=subject_type, subjectId=subject_id, group=group,
                   title=title, details=details, taskRef=f"{prefix}_human", workflowName=workflow_name)
    human = {"name": f"{prefix}_human", "taskReferenceName": f"{prefix}_human", "type": APPROVAL_TASK,
             "inputParameters": {"approvalId": f"${{{prefix}_open.output.approvalId}}", "approvalGroup": f"${{{prefix}_open.output.group}}",
                                 "assignees": f"${{{prefix}_open.output.assignees}}", "title": title, "details": details,
                                 "escalationChain": f"${{{prefix}_open.output.escalationChain}}", "dueAt": f"${{{prefix}_open.output.dueAt}}"}}
    if APPROVAL_TASK == "HUMAN":
        # Orkes reads the HUMAN task configuration from inputParameters.__humanTaskDefinition
        # (a task-level "humanTaskDefinition" key is silently dropped - found on Orkes 5.6.2).
        # Assignment to Orkes groups is opt-in (--assign-groups) because the groups must exist.
        human["inputParameters"]["__humanTaskDefinition"] = {
            "assignmentCompletionStrategy": "LEAVE_OPEN",
            "assignments": ([{"assignee": {"user": f"${{{prefix}_open.output.group}}", "userType": "CONDUCTOR_GROUP"},
                              "slaMinutes": 1440}] if ASSIGN_GROUPS else []),
            "userFormTemplate": {"name": "merger_approval", "version": 1},
            "taskTriggers": [],
            "displayName": title[:100],
        }
    record = simple("governance_record_decision", f"{prefix}_record", approvalId=f"${{{prefix}_open.output.approvalId}}",
                    human=f"${{{prefix}_human.output}}")
    return [open_, human, record]


def contract_output(ref, inline_task=False):
    base = f"{ref}.output.result" if inline_task else f"{ref}.output"
    return {k: f"${{{base}.{k}}}" for k in ["status", "recommendedAction", "risk", "evidence", "correlationId"]}


def result_inline(ref, status_js, risk_js, evidence_js, action_js, prelude="", **inputs):
    return inline(ref, f"""{prelude} return {{status: {status_js}, risk: {risk_js}, evidence: {evidence_js},
        recommendedAction: {action_js}, correlationId: $.correlationId}};""", correlationId=CID, **inputs)


def workflow(name, description, tasks, output, failure_workflow=FAILURE_WF, timeout_seconds=0):
    wf = {"name": name, "description": description, "version": 1, "schemaVersion": 2, "ownerEmail": OWNER,
          "inputParameters": CONTRACT_INPUTS, "tasks": tasks, "outputParameters": output, "restartable": True,
          "timeoutPolicy": "ALERT_ONLY", "timeoutSeconds": timeout_seconds, "variables": {}}
    if failure_workflow:
        wf["failureWorkflow"] = failure_workflow
    return wf


# ------------------------------------------------------------------ 1. poc1_orchestrator

def poc1_orchestrator():
    name = "poc1_orchestrator"
    receive = simple("poc1_receive_event", "receive", eventType="${workflow.input.eventType}", context=CTX, payload=P + "}")
    duplicate = switch("is_duplicate", "return $.dup ? 'dup' : 'new';", {"dup": [terminate(
        "stop_duplicate", "COMPLETED", {"status": "DUPLICATE_IGNORED", "risk": "LOW", "recommendedAction": {"type": "NONE"},
                                        "evidence": ["Event ${receive.output.eventId} was already processed"]},
        "duplicate event")]}, dup="${receive.output.duplicate}")
    match = simple("poc1_match_playbook", "match", eventType="${receive.output.eventType}")
    suggest = simple("poc1_suggest_playbook", "suggest", event="${workflow.input}")
    review = approval("playbook_review", "PLAYBOOK", "program-owner", "LLM-suggested playbook for an unknown event: review before it runs",
                      {"event": "${workflow.input.eventType}", "suggestion": "${suggest.output}"}, "${receive.output.eventId}", name)
    unmatched = switch("playbook_found", "return $.matched ? 'found' : 'draft';", {"draft": [suggest, *review]},
                       matched="${match.output.matched}")
    resolved = inline("resolved_playbook", """
        if ($.matched) return $.playbook;
        if ($.review && $.review.approved) return $.suggested;
        return 'MANUAL';""", matched="${match.output.matched}", playbook="${match.output.playbook}",
                      suggested="${suggest.output.playbook}", review="${playbook_review_record.output}")

    merger = [
        sub("poc2_stack_assessment", "assess", "STACK_ASSESSMENT_REQUEST",
            {"acquirer": P + ".acquirer}", "acquired": P + ".acquired}"}),
        switch("plan_ready", "return $.status === 'PLAN_READY' ? 'govern' : 'stop';", {"govern": [
            sub("shared_governance", "govern", "GOVERNANCE_REVIEW", {"planId": "${assess.output.recommendedAction.planId}"}),
            switch("plan_approved", "return ($.status === 'APPROVED' || $.status === 'AUTO') ? 'run' : 'stop';", {"run": [
                sub("poc1_execute_plan", "execute", "WAVE_PLAN_EXECUTE", {"planId": "${assess.output.recommendedAction.planId}"},
                    optional=True)]}, status="${govern.output.status}")]}, status="${assess.output.status}"),
    ]
    heal = [sub("poc5_self_heal", "heal", "INCIDENT", {"incident": P + ".incident}"})]
    recon = [sub("verify_and_repair", "recon", "VERIFY_WAVE", {"entities": P + ".entities}", "sourceBank": P + ".sourceBank}",
                                                                "targetBank": P + ".targetBank}", "waveNumber": P + ".waveNumber}"})]
    rollback = [*approval("rollback_request", "ROLLBACK", "change-board", "Rollback requested by event: approve to roll the wave back",
                          P + "}", P + ".waveId}", name),
                switch("rollback_request_ok", "return $.ok ? 'go' : 'no';", {"go": [
                    sub("rollback_wave", "rollback", "ROLLBACK_REQUEST",
                        {"waveId": P + ".waveId}", "sourceBank": P + ".sourceBank}", "targetBank": P + ".targetBank}",
                         "reason": P + ".reason}", "decidedBy": "${rollback_request_record.output.by}"})]},
                       ok="${rollback_request_record.output.approved}")]
    manual = approval("manual_handling", "ESCALATION", "on-call-integration", "Event has no playbook: handle it manually",
                      "${workflow.input}", "${receive.output.eventId}", name)
    run = switch("run_playbook", "return $.p;", {"MERGER_MIGRATION": merger, "SELF_HEAL": heal, "RECONCILIATION": recon,
                                                 "ROLLBACK": rollback}, default=manual, p="${resolved_playbook.output.result}")
    finalize = simple("poc1_finalize", "finalize", eventId="${receive.output.eventId}", eventType="${receive.output.eventType}",
                      playbook="${resolved_playbook.output.result}",
                      results={"assess": "${assess.output}", "govern": "${govern.output}", "execute": "${execute.output}",
                               "executeError": "${execute.reasonForIncompletion}", "heal": "${heal.output}", "recon": "${recon.output}",
                               "rollback": "${rollback.output}", "manual": "${manual_handling_record.output}"})
    return workflow(name, "POC 1: receive merger, healing and reconciliation events; route them by deterministic playbook "
                          "rules (LLM suggestion + human review for unknown events); run the sub-workflow; record and return "
                          "the standard result and, for a merger, the final merger status.",
                    [receive, duplicate, match, unmatched, resolved, run, finalize],
                    {**contract_output("finalize")})


# ------------------------------------------------------------------ 2. poc1_execute_plan

def poc1_execute_plan():
    name = "poc1_execute_plan"
    prep = "${prepare_wave.output"
    wave = prep + ".wave}"
    src, tgt = prep + ".acquired}", prep + ".acquirer}"
    prepare = simple("poc1_prepare_wave", "prepare_wave", planId=P + ".planId}", iteration="${wave_loop.output.iteration}")
    cab = approval("change_board", "WAVE", "change-board", "Change board: approve the cutover of this wave",
                   prep + ".approvalDetails}", prep + ".wave.wave_id}", name)
    start = simple("poc1_start_wave", "start_wave", planId=P + ".planId}", wave=wave, approval="${change_board_record.output}",
                   windowOk=prep + ".windowOk}", window=prep + ".window}")
    gate = switch("wave_go", "return $.go ? 'go' : 'stop';", {"stop": [terminate(
        "stop_wave_rejected", "COMPLETED", {"status": "BLOCKED", "risk": "HIGH", "recommendedAction": {"type": "REPLAN"},
                                            "evidence": ["${start_wave.output.reason}"]}, "wave not approved")]},
                  go="${start_wave.output.go}")
    migrations = fork_builder("migrate_tasks", "$.wave.items", "migrate_integration", "COMPONENT_MIGRATE", "mig", "x.system_id",
                              "{itemId: x.item_id, sourceBank: $.src, targetBank: $.tgt, waveId: $.wave.wave_id}",
                              wave=wave, src=src, tgt=tgt)
    failures = simple("poc1_collect_failures", "collect_failures", wave=wave, results="${migrate_fork_join.output}",
                      sourceBank=src, targetBank=tgt)
    heal_tasks = fork_builder("heal_tasks", "$.failures", "poc5_self_heal", "INCIDENT", "heal", "x.systemId", "{incident: x}",
                              failures="${collect_failures.output.failures}")
    heal_branch = switch("any_failures", "return $.n > 0 ? 'heal' : 'none';",
                         {"heal": [heal_tasks, *dynamic_fork("heal_fork", "heal_tasks")]}, n="${collect_failures.output.count}")
    health = simple("poc1_wave_health", "wave_health", wave=wave, heals="${heal_fork_join.output}")
    verify = sub("verify_and_repair", "verify", "VERIFY_WAVE", {"entities": prep + ".wave.reconcile_entities}", "sourceBank": src,
                                                                "targetBank": tgt, "waveNumber": prep + ".wave.wave_number}"})
    verify_branch = switch("needs_verify", "return $.v ? 'verify' : 'skip';", {"verify": [verify]},
                           v="${wave_health.output.needsVerify}")
    verdict = simple("poc1_wave_verdict", "wave_verdict", wave=wave, health="${wave_health.output}", verify="${verify.output}")
    decision = approval("rollback_decision", "ROLLBACK", "change-board",
                        "Wave failed. APPROVE = roll the wave back to the old routes; REJECT = accept the wave with exceptions",
                        {"reason": "${wave_verdict.output.reason}", "health": "${wave_health.output}",
                         "verification": "${verify.output.evidence}"}, prep + ".wave.wave_id}", name)
    rollback = [sub("rollback_wave", "rollback", "ROLLBACK_REQUEST",
                    {"waveId": prep + ".wave.wave_id}", "sourceBank": src, "targetBank": tgt,
                     "reason": "${wave_verdict.output.reason}", "decidedBy": "${rollback_decision_record.output.by}"}),
                terminate("stop_rolled_back", "COMPLETED", {"status": "ROLLED_BACK", "risk": "HIGH",
                                                            "recommendedAction": {"type": "MANUAL_REVIEW"},
                                                            "evidence": "${rollback.output.evidence}"}, "wave rolled back")]
    accept = [simple("poc1_close_wave", "close_wave_accepted", wave=wave, verify="${verify.output}", acceptedWithExceptions=True,
                     decision="${rollback_decision_record.output}", reason="${wave_verdict.output.reason}")]
    finish = switch("close_or_decide", "return $.pass ? 'close' : 'decide';", {
        "close": [simple("poc1_close_wave", "close_wave", wave=wave, verify="${verify.output}", acceptedWithExceptions=False,
                         reason="${wave_verdict.output.reason}")],
        "decide": [*decision, switch("rollback_or_accept", "return $.rb ? 'rollback' : 'accept';",
                                     {"rollback": rollback, "accept": accept}, rb="${rollback_decision_record.output.approved}")],
    }, **{"pass": "${wave_verdict.output.pass}"})
    loop = {"name": "wave_loop", "taskReferenceName": "wave_loop", "type": "DO_WHILE", "evaluatorType": "graaljs",
            "loopCondition": "(function(){ return $.wave_loop.iteration < $.prepare_wave.waveCount; })()",
            "inputParameters": {}, "loopOver": [prepare, *cab, start, gate, migrations, *dynamic_fork("migrate_fork", "migrate_tasks"),
                                                failures, heal_branch, health, verify_branch, verdict, finish]}
    summary = simple("poc1_summarise_execution", "summarise_execution", planId=P + ".planId}")
    return workflow(name, "POC 1: for each wave (DO_WHILE): change-board HUMAN approval, migrate items in parallel "
                          "(FORK_JOIN_DYNAMIC of migrate_integration), heal failures (POC 5), verify (POC 6 <-> POC 5), "
                          "then close the wave, or ask for a rollback decision and roll back.",
                    [loop, summary], {**contract_output("summarise_execution"), "waves": "${summarise_execution.output.waves}"})


# ------------------------------------------------------------------ 3. shared_governance

def shared_governance():
    name = "shared_governance"
    evaluate = simple("governance_evaluate", "evaluate", planId=P + ".planId}")
    summary = simple("governance_summarize_evidence", "summarize", findings="${evaluate.output.findings}",
                     planSummary="${evaluate.output.planSummary}")
    sign_off = approval("sign_off", "PLAN", "${evaluate.output.group}", "Program sign-off: approve the migration plan",
                        {"findings": "${evaluate.output.findings}", "briefing": "${summarize.output}",
                         "plan": "${evaluate.output.planSummary}"}, P + ".planId}", name)
    route = switch("verdict_route", "return $.v;", {"APPROVE": [summary, *sign_off]}, v="${evaluate.output.verdict}")
    decide = simple("governance_decide", "decide", planId=P + ".planId}", evaluation="${evaluate.output}",
                    approval="${sign_off_record.output}")
    return workflow(name, "Shared governance: deterministic policies decide AUTO / APPROVE / REJECT; APPROVE pauses on a "
                          "HUMAN sign-off (with an optional, non-binding LLM briefing); the decision and approver are recorded.",
                    [evaluate, route, decide], contract_output("decide"))


# ------------------------------------------------------------------ 4. verify_and_repair

def verify_and_repair():
    name = "verify_and_repair"
    limits = simple("verify_load_policy", "policy")
    scope = {"entities": P + ".entities}", "sourceBank": P + ".sourceBank}", "targetBank": P + ".targetBank}",
             "waveNumber": P + ".waveNumber}"}
    reconcile = sub("poc6_reconcile", "reconcile", "RECON_REQUEST", scope)
    repair = sub("poc5_self_heal", "repair", "INCIDENT", {"incident": {
        "itemId": None, "systemId": "reconciliation", "errorCode": "MISSING_RECORDS", "httpStatus": None,
        "message": "Records missing in the target after migration",
        "details": {"repairs": "${reconcile.output.recommendedAction.repairs}"},
        "sourceBank": P + ".sourceBank}", "targetBank": P + ".targetBank}", "cutover": False}})
    repair_if = switch("needs_repair", "return ($.status === 'NEEDS_REPAIR' && $.round <= $.max) ? 'repair' : 'done';",
                       {"repair": [repair]}, status="${reconcile.output.status}", round="${repair_loop.output.iteration}",
                       max="${policy.output.maxRepairRounds}")
    loop = {"name": "repair_loop", "taskReferenceName": "repair_loop", "type": "DO_WHILE", "evaluatorType": "graaljs",
            "loopCondition": "(function(){ return $.reconcile.status === 'NEEDS_REPAIR' && $.repair_loop.iteration <= $.max; })()",
            "inputParameters": {"max": "${policy.output.maxRepairRounds}"}, "loopOver": [reconcile, repair_if]}
    verdict = result_inline(
        "verdict", "($.status === 'MATCHED' || $.status === 'FIXED') ? 'MATCHED' : 'EXCEPTIONS'",
        "($.status === 'MATCHED' || $.status === 'FIXED') ? 'LOW' : 'HIGH'", "trail",
        "($.status === 'MATCHED' || $.status === 'FIXED') ? {type: 'NONE', rounds: $.loop.iteration} : "
        "{type: 'ROLLBACK_DECISION', rounds: $.loop.iteration, lastStatus: $.status}",
        prelude="""var trail = [];
          for (var n = 1; n <= $.loop.iteration; n++) {
            var r = $.loop['' + n] || {}; var c = r.reconcile || {};
            trail.push('Check ' + n + ': ' + c.status + ((c.evidence || []).length ? ' - ' + c.evidence.join('; ') : ''));
            if (r.repair) trail.push('Repair ' + n + ': ' + r.repair.status + ' - ' + (r.repair.evidence || []).slice(-2).join('; '));
          }
          if ($.status === 'NEEDS_REPAIR') trail.push('Stopped after ' + $.max + ' repair rounds (reconciliation.max_repair_rounds)');""",
        status="${reconcile.output.status}", loop="${repair_loop.output}", max="${policy.output.maxRepairRounds}")
    return workflow(name, "Reconcile with POC 6; while it returns NEEDS_REPAIR, repair with POC 5 and re-check, at most "
                          "reconciliation.max_repair_rounds repairs. Returns MATCHED or EXCEPTIONS.",
                    [limits, loop, verdict], contract_output("verdict", inline_task=True))


# ------------------------------------------------------------------ 5. poc2_stack_assessment

def poc2_stack_assessment():
    name = "poc2_stack_assessment"
    fetch = static_fork("fetch", [[simple("poc2_fetch_inventory", "fetch_acquirer", bankId=P + ".acquirer}")],
                                  [simple("poc2_fetch_inventory", "fetch_acquired", bankId=P + ".acquired}")]])
    normalize = simple("poc2_normalize_inventory", "normalize", inventories="${fetch_join.output}")
    deps = simple("poc2_map_dependencies", "dependencies", systems="${normalize.output.systems}")
    tag = simple("poc2_tag_capabilities", "tag", systems="${normalize.output.systems}")
    groups = simple("poc2_build_overlap_groups", "groups")
    assess = fork_builder("assess_tasks", "$.groups", "poc2_assess_capability", "CAPABILITY_ASSESSMENT", "assess", "x.group_id",
                          "{group: x}", groups="${groups.output.groups}")
    waves = simple("poc2_build_waves", "build_waves", assessed="${assess_fork_join.output}")
    review = approval("architecture_review", "ARCHITECTURE_REVIEW", "architecture-review",
                      "Architecture review of core-linked and low-confidence items: approve, edit or reject",
                      {"planId": "${build_waves.output.planId}", "items": "${build_waves.output.reviewItems}",
                       "waves": "${build_waves.output.summary}", "retained": "${build_waves.output.retained}"},
                      "${build_waves.output.planId}", name)
    review_branch = switch("review_needed", "return $.r ? 'review' : 'skip';", {"review": review},
                           r="${build_waves.output.needsReview}")
    publish = simple("poc2_publish_plan", "publish", planId="${build_waves.output.planId}",
                     needsReview="${build_waves.output.needsReview}", review="${architecture_review_record.output}")
    return workflow(name, "POC 2: fetch both inventories (bank APIs), normalise, map dependencies, tag capabilities "
                          "(keywords, then LLM), assess every overlap group in parallel, build dependency-aware waves, "
                          "architecture review (HUMAN) when items are core-linked or low-confidence, publish the plan.",
                    [*fetch, normalize, deps, tag, groups, assess, *dynamic_fork("assess_fork", "assess_tasks"), waves,
                     review_branch, publish], contract_output("publish"))


# ------------------------------------------------------------------ 6. poc2_assess_capability

def poc2_assess_capability():
    name = "poc2_assess_capability"
    rules = simple("poc2_apply_rules", "apply_rules", group=P + ".group}")
    agent = simple("poc2_assessment_agent", "assessment_agent", pending="${apply_rules.output.pending}",
                   rules="${apply_rules.output.rules}")
    route = switch("decided_by_rule", "return $.all ? 'rules' : 'agent';", {"agent": [agent]}, all="${apply_rules.output.allDecided}")
    final = simple("poc2_finalize_assessment", "finalize", group=P + ".group}", decided="${apply_rules.output.decided}",
                   agent="${assessment_agent.output}", rules="${apply_rules.output.rules}")
    return workflow(name, "POC 2: assess one overlap group. Deterministic rules first (mandatory policies such as "
                          "'the acquirer's core stays'); the LangGraph agent only for what the rules cannot decide; "
                          "KEEP / REPLACE / MIGRATE with risk, confidence, evidence and rationale.",
                    [rules, route, final], contract_output("finalize"))


# ------------------------------------------------------------------ 7. poc5_self_heal

def poc5_self_heal():
    name = "poc5_self_heal"
    inc = P + ".incident}"
    ctx = simple("poc5_gather_context", "gather_context", incident=inc)
    cls = simple("poc5_classify", "classify", incident=inc)
    diag = simple("poc5_llm_diagnose", "llm_diagnose", incident=inc, context="${gather_context.output}")
    known = switch("known_class", "return $.known ? 'known' : 'diagnose';", {"diagnose": [diag]}, known="${classify.output.known}")
    resolved = inline("resolved_class", """
        if ($.cls.known) return {errorClass: $.cls.errorClass, action: $.cls.action, classifiedBy: $.cls.classifiedBy, diagnosis: ''};
        var d = $.diag || {};
        return {errorClass: d.errorClass || 'UNKNOWN', action: d.action || 'ESCALATE', classifiedBy: d.classifiedBy || 'none',
                diagnosis: d.diagnosis || ''};""", cls="${classify.output}", diag="${llm_diagnose.output}")
    integ = "${gather_context.output.integrationId}"
    mapping = [simple("poc5_propose_mapping", "propose_mapping", incident=inc),
               switch("mapping_found", "return $.f ? 'review' : 'none';", {"review": [
                   *approval("mapping_approval", "MAPPING", "data-governance", "Approve a data-mapping change proposed by self-healing",
                             "${propose_mapping.output}", P + ".incident.itemId}", name),
                   simple("poc5_apply_mapping", "apply_mapping", proposal="${propose_mapping.output.proposal}",
                          approval="${mapping_approval_record.output}")]}, f="${propose_mapping.output.found}")]
    recover = switch("recover_by_class", "return $.c;", {
        "TRANSIENT": [simple("poc5_retry_backoff", "retry_backoff", incident=inc)],
        "AUTH": [simple("poc5_refresh_credential", "refresh_credential", incident=inc, integrationId=integ)],
        "ROUTING": [simple("poc5_repoint_endpoint", "repoint_endpoint", incident=inc, integrationId=integ)],
        "MAPPING": mapping,
        "DATA_SYNC": [simple("poc5_replay_records", "replay_records", incident=inc)],
    }, c="${resolved_class.output.result.errorClass}")
    recovery = inline("recovery_result", """
        var r = $.retry || $.refresh || $.repoint || $.apply || $.replay;
        if ($.cls === 'MAPPING' && !$.apply) r = {applied: false, message: ($.propose && $.propose.message) || 'no mapping found'};
        return r || {applied: false, message: 'no automatic recovery for class ' + $.cls};""",
                      cls="${resolved_class.output.result.errorClass}", retry="${retry_backoff.output}",
                      refresh="${refresh_credential.output}", repoint="${repoint_endpoint.output}", apply="${apply_mapping.output}",
                      propose="${propose_mapping.output}", replay="${replay_records.output}")
    http_check = switch("http_health", "return $.url ? 'http' : 'skip';", {"http": [{
        "name": "http_health_check", "taskReferenceName": "http_health_check", "type": "HTTP", "optional": True,
        "inputParameters": {"http_request": {"uri": "${workflow.input.context.healthCheckUrl}", "method": "GET",
                                             "connectionTimeOut": 3000, "readTimeOut": 3000}}}]},
                        url="${workflow.input.context.healthCheckUrl}")
    health = simple("poc5_health_check", "health_check", incident=inc, errorClass="${resolved_class.output.result.errorClass}",
                    recovery="${recovery_result.output.result}", httpCheck="${http_health_check.output}")
    escalate = approval("escalation", "ESCALATION", "${health_check.output.onCallGroup}",
                        "Self-healing could not fix this failure: on-call engineer must act",
                        {"incident": inc, "diagnosis": "${resolved_class.output.result}", "health": "${health_check.output}"},
                        P + ".incident.itemId}", name)
    escalate2 = approval("escalation_after_fallback", "ESCALATION", "${health_check.output.onCallGroup}",
                         "Fallback was not applied: on-call engineer must act",
                         {"incident": inc, "fallback": "${fallback.output}"}, P + ".incident.itemId}", name)
    fallback = [*approval("fallback_approval", "FALLBACK", "change-board",
                          "Self-healing failed during cutover: move this integration's traffic back to the old route?",
                          {"incident": inc, "health": "${health_check.output}"}, P + ".incident.itemId}", name),
                simple("poc5_fallback", "fallback", incident=inc, approval="${fallback_approval_record.output}"),
                switch("fallback_done", "return $.a ? 'done' : 'escalate';", {"escalate": escalate2}, a="${fallback.output.applied}")]
    after = switch("after_health", """
        if ($.h) return 'ok';
        if ($.cutover && $.allow) return 'fallback';
        return 'escalate';""", {"fallback": fallback, "escalate": escalate}, h="${health_check.output.healthy}",
                   cutover=P + ".incident.cutover}", allow="${health_check.output.allowFallback}")
    outcome = simple("poc5_outcome", "outcome", incident=inc, resolved="${resolved_class.output.result}",
                     recovery="${recovery_result.output.result}", health="${health_check.output}", fallback="${fallback.output}",
                     approval="${mapping_approval_record.output}", escalation="${escalation_record.output}",
                     escalationAfterFallback="${escalation_after_fallback_record.output}", integrationId=integ)
    return workflow(name, "POC 5: gather context, classify the error with rules (LLM diagnosis only for unknown errors, "
                          "restricted to safe actions), recover by class (retry, refresh credential from secrets, repoint, "
                          "mapping fix with approval, replay), health check; RECOVERED, FALLBACK (approved) or ESCALATED.",
                    [ctx, cls, known, resolved, recover, recovery, http_check, health, after, outcome], contract_output("outcome"))


# ------------------------------------------------------------------ 8. poc6_reconcile

def poc6_reconcile():
    name = "poc6_reconcile"
    plan = simple("poc6_plan_batches", "plan_batches", entities=P + ".entities}", sourceBank=P + ".sourceBank}",
                  targetBank=P + ".targetBank}", waveNumber=P + ".waveNumber}")
    build = fork_builder("compare_tasks", "$.batches", "poc6_compare_batch", "RECON_BATCH", "cmp", "x.entity + '_' + x.batchNo",
                         "{batch: x, sourceBank: $.sourceBank, targetBank: $.targetBank}", batches="${plan_batches.output.batches}",
                         sourceBank=P + ".sourceBank}", targetBank=P + ".targetBank}")
    run = "${plan_batches.output.runId}"
    agg = simple("poc6_aggregate", "aggregate", runId=run, expected="${plan_batches.output.count}")
    classify = simple("poc6_classify_discrepancies", "classify", runId=run)
    explain = simple("poc6_llm_explain", "llm_explain", runId=run, groups="${classify.output.groups}")
    resolve = simple("poc6_resolve", "resolve", runId=run, sourceBank=P + ".sourceBank}", targetBank=P + ".targetBank}",
                     waveNumber=P + ".waveNumber}")
    queue = approval("exception_queue", "EXCEPTIONS", "${plan_batches.output.exceptionsTo}",
                     "Reconciliation exceptions: APPROVE = accept them for this wave; REJECT = keep them open",
                     "${resolve.output.exceptionSummary}", run, name)
    mismatch = switch("any_mismatch", "return $.m ? 'resolve' : 'clean';", {"resolve": [
        classify,
        switch("unexplained", "return $.n > 0 ? 'explain' : 'skip';", {"explain": [explain]}, n="${classify.output.unclassified}"),
        resolve,
        switch("exceptions_found", "return $.e ? 'queue' : 'none';", {"queue": queue}, e="${resolve.output.needsExceptionReview}"),
    ]}, m="${aggregate.output.anyMismatch}")
    report = simple("poc6_report", "report", runId=run, aggregate="${aggregate.output}", resolve="${resolve.output}",
                    review="${exception_queue_record.output}")
    return workflow(name, "POC 6: plan key-range batches, compare them in parallel (poc6_compare_batch), aggregate control "
                          "totals, classify discrepancies with rules, explain the rest with the LLM, auto-fix safe drift, "
                          "flag sync gaps for repair, send the rest to the exception queue (HUMAN). "
                          "MATCHED | FIXED | NEEDS_REPAIR | EXCEPTIONS.",
                    [plan, build, *dynamic_fork("compare_fork", "compare_tasks"), agg, mismatch, report], contract_output("report"))


# ------------------------------------------------------------------ 9. poc6_compare_batch

def poc6_compare_batch():
    name = "poc6_compare_batch"
    fetch = static_fork("fetch", [[simple("poc6_fetch_source", "fetch_source", batch=P + ".batch}", sourceBank=P + ".sourceBank}")],
                                  [simple("poc6_fetch_target", "fetch_target", batch=P + ".batch}", targetBank=P + ".targetBank}")]])
    compare = simple("poc6_compare_records", "compare", batch=P + ".batch}", source="${fetch_source.output}",
                     target="${fetch_target.output}")
    out = result_inline("result", "$.c.status", "$.c.mismatches > 0 ? 'MEDIUM' : 'LOW'",
                        "[$.c.entity + ' batch ' + $.c.batchId + ': ' + $.c.mismatches + ' mismatches, source ' + "
                        "$.c.controlTotals.sourceCount + ' vs target ' + $.c.controlTotals.targetCount]",
                        "{type: $.c.mismatches > 0 ? 'CLASSIFY' : 'NONE', batchId: $.c.batchId, mismatches: $.c.mismatches, "
                        "controlTotals: $.c.controlTotals}", c="${compare.output}")
    return workflow(name, "POC 6: fetch one key-range batch from the old core (mapped to the acquirer's codes and formats) "
                          "and from the new core in parallel, match by business key, compare fields, counts and totals.",
                    [*fetch, compare, out], contract_output("result", inline_task=True))


# ------------------------------------------------------------------ 10. migrate_integration

def migrate_integration():
    name = "migrate_integration"
    common = dict(itemId=P + ".itemId}", sourceBank=P + ".sourceBank}", targetBank=P + ".targetBank}")
    validate = simple("migrate_validate", "validate", waveId=P + ".waveId}", **common)
    check = simple("migrate_check_target", "check_target", **common)
    by_kind = switch("by_kind", "return $.k;", {
        "DATA": [simple("adapter_migrate_records", "step_data", optional=True, **common)],
        "INTEGRATION": [simple("adapter_cutover_integration", "step_integration", optional=True, **common)],
        "PLATFORM": [simple("adapter_replace_system", "step_platform", optional=True, **common)],
    }, k="${validate.output.kind}")
    available = switch("available", "return $.a ? 'go' : 'down';", {"go": [by_kind]}, a="${check_target.output.available}")
    route = switch("validation", "if ($.v.alreadyDone) return 'skip'; if (!$.v.valid) return 'invalid'; return 'run';",
                   {"run": [check, available]}, v="${validate.output}")
    record = simple("migrate_record_status", "record", itemId=P + ".itemId}", validation="${validate.output}",
                    availability="${check_target.output}",
                    steps={"data": "${step_data.output}", "integration": "${step_integration.output}", "platform": "${step_platform.output}"},
                    stepStatuses={"data": "${step_data.reasonForIncompletion}", "integration": "${step_integration.reasonForIncompletion}",
                                  "platform": "${step_platform.reasonForIncompletion}"})
    return workflow(name, "Adapter: migrate one plan item. Validate (approved wave, idempotency), check both banks, then by "
                          "kind: DATA (paged, mapped, idempotent ingest), INTEGRATION (onboard + repoint), PLATFORM "
                          "(repoint + retire). Returns MIGRATED or FAILED with the error for POC 5.",
                    [validate, route, record], contract_output("record"))


# ------------------------------------------------------------------ 11. rollback_wave

def rollback_wave():
    name = "rollback_wave"
    identify = simple("rollback_identify_items", "identify", waveId=P + ".waveId}")
    routes = simple("rollback_restore_routes", "restore_routes", items="${identify.output.items}", sourceBank=P + ".sourceBank}",
                    decidedBy=P + ".decidedBy}")
    data = simple("rollback_restore_data", "restore_data", waveId=P + ".waveId}", batchIds="${identify.output.batchIds}",
                  targetBank=P + ".targetBank}", decidedBy=P + ".decidedBy}")
    verify = simple("rollback_verify", "verify", items="${identify.output.items}", batchIds="${identify.output.batchIds}",
                    targetBank=P + ".targetBank}")
    record = simple("rollback_record", "record", waveId=P + ".waveId}", waveNumber="${identify.output.waveNumber}",
                    items="${identify.output.items}", routes="${restore_routes.output}", data="${restore_data.output}",
                    verification="${verify.output}", reason=P + ".reason}", decidedBy=P + ".decidedBy}", targetBank=P + ".targetBank}")
    return workflow(name, "Adapter: roll one wave back. Restore previous routes, offboard onboarded integrations, remove "
                          "only rows tagged with the wave's migration batch IDs (archived first), verify, record who and why.",
                    [identify, routes, data, verify, record], contract_output("record"))


# ------------------------------------------------------------------ 12. failure_to_event

def failure_to_event():
    name = "failure_to_event"
    corr = "${workflow.correlationId}"
    norm = {"name": "failure_normalize", "taskReferenceName": "normalize", "type": "SIMPLE", "inputParameters": {
        "correlationId": corr, "workflowId": "${workflow.input.workflowId}", "reason": "${workflow.input.reason}",
        "failureStatus": "${workflow.input.failureStatus}", "failureTaskId": "${workflow.input.failureTaskId}",
        "failedWorkflow": "${workflow.input.failedWorkflow}"}}
    poc1 = sub("poc1_orchestrator", "poc1", "INTEGRATION_FAILURE", {"incident": "${normalize.output.incident}"},
               context={"eventId": "${normalize.output.eventKey}"}, correlation=corr)
    ack = approval("oncall_ack", "ESCALATION", "on-call-integration", "A merger workflow failed and must not re-trigger itself: investigate",
                   "${normalize.output}", "${normalize.output.eventKey}", name)
    for t in ack:
        t["inputParameters"]["correlationId"] = corr
    route = switch("route_event", "return $.r;", {"TRIGGER_POC1": [poc1], "HUMAN": ack}, r="${normalize.output.route}")
    outcome = {"name": "failure_outcome", "taskReferenceName": "outcome", "type": "SIMPLE", "inputParameters": {
        "correlationId": corr, "event": "${normalize.output}", "poc1": "${poc1.output}", "person": "${oncall_ack_record.output}"}}
    wf = workflow(name, "Adapter (failureWorkflow): normalise a failed run into a standard event, de-duplicate it, and hand it "
                        "to poc1_orchestrator (which routes it to POC 5) or to a person.",
                  [norm, route, outcome], contract_output("outcome"), failure_workflow=None)
    wf["inputParameters"] = ["workflowId", "reason", "failureStatus", "failureTaskId", "failedWorkflow"]
    return wf


WORKFLOWS = [poc1_orchestrator, poc1_execute_plan, shared_governance, verify_and_repair, poc2_stack_assessment,
             poc2_assess_capability, poc5_self_heal, poc6_reconcile, poc6_compare_batch, migrate_integration, rollback_wave,
             failure_to_event]


def task_defs(retry_count: int = 2, retry_logic: str = "EXPONENTIAL_BACKOFF", retry_delay: int = 2):
    def td(name, description, timeout=300, response=120, retries=None):
        return {"name": name, "description": description, "ownerEmail": OWNER,
                "retryCount": retry_count if retries is None else retries, "retryLogic": retry_logic,
                "retryDelaySeconds": retry_delay, "timeoutSeconds": timeout, "responseTimeoutSeconds": response,
                "timeoutPolicy": "TIME_OUT_WF", "concurrentExecLimit": 0, "inputKeys": [], "outputKeys": []}
    return [
        td("governance_open_approval", "Record a pending approval (approver group, due date)"),
        td("governance_record_decision", "Record an approval decision (who, when, comment, edits)"),
        td("governance_evaluate", "Deterministic governance policies: AUTO / APPROVE / REJECT"),
        td("governance_summarize_evidence", "Optional LLM briefing for the approver (non-binding)", timeout=120),
        td("governance_decide", "Final governance status and plan status"),
        td("verify_load_policy", "Load repair-round limit from the merger YAML"),
        td("poc1_receive_event", "Register the merger, normalise and de-duplicate the event"),
        td("poc1_match_playbook", "Deterministic event -> playbook routing"),
        td("poc1_suggest_playbook", "LLM playbook suggestion for unknown events (always reviewed)", timeout=120),
        td("poc1_finalize", "Final status, merger report, audit"),
        td("poc1_prepare_wave", "Load the wave, check the cutover window"),
        td("poc1_start_wave", "Start or stop the wave after change-board decision"),
        td("poc1_collect_failures", "Failed items of the wave as POC 5 incidents"),
        td("poc1_wave_health", "Are all items migrated or recovered"),
        td("poc1_wave_verdict", "Close the wave or ask for a rollback decision"),
        td("poc1_close_wave", "Close a wave"),
        td("poc1_summarise_execution", "Summarise all waves"),
        td("poc2_fetch_inventory", "Read one bank's inventory through its API"),
        td("poc2_normalize_inventory", "Both inventories in one schema, keyword capability tags"),
        td("poc2_map_dependencies", "Dependency graph and core-linked systems"),
        td("poc2_tag_capabilities", "LLM capability tags for untagged systems", timeout=300),
        td("poc2_build_overlap_groups", "Overlap groups by capability"),
        td("poc2_apply_rules", "Deterministic assessment rules"),
        td("poc2_assessment_agent", "LangGraph assessment agent", timeout=900, response=600),
        td("poc2_finalize_assessment", "Policy re-check and persistence of recommendations"),
        td("poc2_build_waves", "Dependency-aware wave planning"),
        td("poc2_publish_plan", "Apply architecture review (incl. edits) and publish"),
        td("poc5_gather_context", "Logs and health of both endpoints"),
        td("poc5_classify", "Error-class rules"),
        td("poc5_llm_diagnose", "LLM diagnosis of unknown errors (safe actions only)", timeout=120),
        td("poc5_retry_backoff", "Backoff before retrying a transient failure"),
        td("poc5_refresh_credential", "Rotate an integration credential from the secret store"),
        td("poc5_repoint_endpoint", "Use the planned endpoint"),
        td("poc5_propose_mapping", "Propose a field mapping (config, else LLM)"),
        td("poc5_apply_mapping", "Activate an approved mapping"),
        td("poc5_replay_records", "Replay missing records (idempotent)", timeout=600),
        td("poc5_health_check", "Retry the operation and check endpoints", timeout=900, response=600),
        td("poc5_fallback", "Restore the old route after approval"),
        td("poc5_outcome", "RECOVERED / FALLBACK / ESCALATED"),
        td("poc6_plan_batches", "Key-range batches per entity"),
        td("poc6_fetch_source", "Read and map one batch from the old core"),
        td("poc6_fetch_target", "Read one batch from the new core"),
        td("poc6_compare_records", "Field, count and total comparison"),
        td("poc6_aggregate", "Control totals across batches"),
        td("poc6_classify_discrepancies", "Discrepancy-class rules"),
        td("poc6_llm_explain", "LLM explanation of unclassified discrepancies", timeout=120),
        td("poc6_resolve", "Auto-fix / repair / exception"),
        td("poc6_report", "Reconciliation status and evidence"),
        td("migrate_validate", "Validate an item before migrating it"),
        td("migrate_check_target", "Health and credentials of both banks", retries=3),
        td("adapter_migrate_records", "Paged, mapped, idempotent data migration", timeout=1800, response=900),
        td("adapter_cutover_integration", "Onboard an integration and repoint its route"),
        td("adapter_replace_system", "Repoint consumers and retire a platform"),
        td("migrate_record_status", "Record the item outcome"),
        td("rollback_identify_items", "Items touched by the wave"),
        td("rollback_restore_routes", "Restore previous routes, offboard integrations"),
        td("rollback_restore_data", "Remove the wave's tagged rows (archived)"),
        td("rollback_verify", "Verify the restored state"),
        td("rollback_record", "Record the rollback"),
        td("failure_normalize", "Failed run -> standard event"),
        td("failure_outcome", "Result of failure handling"),
    ]


def human_form_template():
    """Orkes user form for every approval HUMAN task (deploy registers it)."""
    return {"name": "merger_approval", "version": 1, "jsonSchema": {
        "$schema": "http://json-schema.org/draft-07/schema",     # Orkes rejects completion without it
        "type": "object", "required": ["approved", "by"],
        "properties": {"approved": {"type": "boolean", "title": "Approve"},
                       "by": {"type": "string", "title": "Your user id"},
                       "comment": {"type": "string", "title": "Comment"},
                       "edits": {"type": "array", "title": "Edits (architecture review only)", "items": {"type": "object"}}}},
            "templateUI": {"type": "VerticalLayout", "elements": [
                {"type": "Control", "scope": "#/properties/approved"}, {"type": "Control", "scope": "#/properties/by"},
                {"type": "Control", "scope": "#/properties/comment"}, {"type": "Control", "scope": "#/properties/edits"}]}}


def build_all() -> dict[str, dict]:
    return {wf["name"]: wf for wf in (b() for b in WORKFLOWS)}


def main(argv=None):
    global APPROVAL_TASK, ASSIGN_GROUPS
    ap = argparse.ArgumentParser()
    ap.add_argument("--approval-task", choices=["HUMAN", "WAIT"], default=APPROVAL_TASK)
    ap.add_argument("--assign-groups", action="store_true", help="assign HUMAN tasks to Orkes groups (groups must exist)")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args(argv)
    APPROVAL_TASK = args.approval_task
    ASSIGN_GROUPS = ASSIGN_GROUPS or args.assign_groups
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.json"):
        old.unlink()
    for name, wf in build_all().items():
        (out / f"{name}.json").write_text(json.dumps(wf, indent=2) + "\n", encoding="utf-8")
    (out / "_taskdefs.json").write_text(json.dumps(task_defs(), indent=2) + "\n", encoding="utf-8")
    (out / "_human_form.json").write_text(json.dumps(human_form_template(), indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(WORKFLOWS)} workflows ({APPROVAL_TASK} approvals) and {len(task_defs())} task definitions to {out}")


if __name__ == "__main__":
    main()
