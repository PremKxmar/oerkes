"""Orkes workers, one module per owner:

poc1.py        event intake, playbook routing, wave lifecycle, final status
poc2.py        inventories, normalisation, tagging, rules, LangGraph agent, plan
poc5.py        self-healing: classify, diagnose, recover, health check, fallback
poc6.py        reconciliation: batches, compare, classify, explain, resolve, report
migrate.py     migrate_integration (data / integration / platform) and its operations
rollback.py    rollback_wave
governance.py  approvals (open / record decision) and shared_governance
events.py      failure_to_event
common.py      shared helpers and the output contract
"""
