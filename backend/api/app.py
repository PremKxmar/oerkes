"""Control-plane API and dashboard.

    python -m backend.api.app              # http://127.0.0.1:8100  (dashboard at /)

Read endpoints serve the merger report from the control-plane database.
Write endpoints (approvals, starting runs) need X-Control-Key when
CONTROL_API_KEY is set.

Approvals
  ORCHESTRATOR=local  the decision is written to approval_records; the local
                      executor (DatabaseApprover) sees it and the workflow resumes.
  ORCHESTRATOR=orkes  the decision is written AND the Orkes HUMAN/WAIT task of that
                      workflow is completed through the Orkes API, which resumes it.
"""
from __future__ import annotations

import hmac
import os
import threading
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

from backend.adapters.bank_client import client_for
from backend.config import list_mergers, load_merger
from backend.reporting import SECTIONS, build_report, markdown, section_csv
from backend.store import Store, all_mergers, ensure_schema
from scripts.env import load_env

load_env()
STATIC = Path(__file__).resolve().parent / "static"
app = FastAPI(title="Merger control plane", version="2.0")
RUNS: dict[str, dict] = {}


def require_key(x_control_key: str | None = Header(default=None)):
    key = os.getenv("CONTROL_API_KEY", "")
    if key and not (x_control_key and hmac.compare_digest(key, x_control_key)):
        raise HTTPException(401, "missing or invalid X-Control-Key")


def store(merger_id: str) -> Store:
    try:
        cfg = load_merger(merger_id)
    except FileNotFoundError:
        raise HTTPException(404, f"unknown merger {merger_id}")
    ensure_schema(cfg.control_plane.database_url)
    return Store(cfg)


@app.get("/")
def dashboard():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"status": "UP", "orchestrator": os.getenv("ORCHESTRATOR", "local")}


@app.get("/api/mergers")
def mergers():
    configured = list_mergers()
    rows = {}
    for mid in configured:
        try:
            st = store(mid)
            rows[mid] = st.merger() or {"merger_id": mid, "status": "NOT_STARTED"}
        except Exception as e:     # a merger whose env is incomplete still shows up
            rows[mid] = {"merger_id": mid, "status": "CONFIG_INCOMPLETE", "error": str(e)[:200]}
    return {"mergers": list(rows.values()), "orchestrator": os.getenv("ORCHESTRATOR", "local")}


@app.get("/api/mergers/{merger_id}/report")
def report(merger_id: str):
    return build_report(store(merger_id))


@app.get("/api/mergers/{merger_id}/report.md", response_class=PlainTextResponse)
def report_md(merger_id: str):
    return PlainTextResponse(markdown(build_report(store(merger_id))), headers={
        "Content-Disposition": f'attachment; filename="{merger_id}-report.md"'})


@app.get("/api/mergers/{merger_id}/report.json")
def report_json(merger_id: str):
    return JSONResponse(build_report(store(merger_id)), headers={
        "Content-Disposition": f'attachment; filename="{merger_id}-report.json"'})


@app.get("/api/mergers/{merger_id}/report/{section}.csv", response_class=PlainTextResponse)
def report_csv(merger_id: str, section: str):
    if section not in SECTIONS:
        raise HTTPException(404, f"unknown section; choose from {SECTIONS}")
    return PlainTextResponse(section_csv(build_report(store(merger_id)), section), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{merger_id}-{section}.csv"'})


@app.get("/api/mergers/{merger_id}/approvals")
def approvals(merger_id: str, status: str | None = None):
    st = store(merger_id)
    rows = st.approvals(status)
    for r in rows:
        r["eligible_approvers"] = st.eligible_approvers(r["approval_group"], r["escalation_level"])
    return {"approvals": rows}


class DecisionIn(BaseModel):
    approved: bool
    by: str
    comment: str = ""
    edits: list[dict] = []


@app.post("/api/mergers/{merger_id}/approvals/{approval_id:path}/decision", dependencies=[Depends(require_key)])
def decide(merger_id: str, approval_id: str, d: DecisionIn):
    st = store(merger_id)
    rec = st.approval(approval_id)
    if rec is None:
        raise HTTPException(404, "unknown approval")
    if rec["status"] != "PENDING":
        raise HTTPException(409, f"approval already {rec['status']} by {rec['decided_by']}")
    try:
        out = st.decide_approval(approval_id, approved=d.approved, by=d.by, comment=d.comment, edits=d.edits,
                                 channel="DASHBOARD")
    except PermissionError as e:
        raise HTTPException(403, str(e))
    if os.getenv("ORCHESTRATOR", "local") == "orkes":
        from scripts.conductor_api import Conductor
        Conductor().complete_approval(out["workflow_id"], out["task_ref"],
                                      {"approved": d.approved, "by": d.by, "comment": d.comment, "edits": d.edits})
    return out


@app.get("/api/banks/{merger_id}/{bank_id}/health")
def bank_health(merger_id: str, bank_id: str):
    cfg = load_merger(merger_id)
    if bank_id not in cfg.banks:
        raise HTTPException(404, "bank not in this merger")
    ok, detail = client_for(cfg, bank_id).is_healthy()
    return {"bank": bank_id, "healthy": ok, "detail": detail, "api": cfg.bank(bank_id).api_base_url}


class RunIn(BaseModel):
    scenario: str = "demo"
    approvals: str = "interactive"     # interactive: wait for people in the dashboard | auto: scripted approvers (demo only)


@app.post("/api/mergers/{merger_id}/runs", dependencies=[Depends(require_key)])
def start_run(merger_id: str, r: RunIn):
    """Local orchestrator only. With Orkes, start runs with scripts/start.py."""
    if os.getenv("ORCHESTRATOR", "local") != "local":
        raise HTTPException(400, "runs are started in Orkes (python -m scripts.start); this endpoint drives the local executor")
    if any(v["status"] == "RUNNING" and v["merger"] == merger_id for v in RUNS.values()):
        raise HTTPException(409, "a run of this merger is already in progress")
    from orchestration.runtime import DatabaseApprover, ScriptedApprover, make_conductor, merger_event
    from scripts.scenarios import prepare
    notes = prepare(merger_id, r.scenario)
    run_id = str(uuid.uuid4())
    approver = DatabaseApprover(poll_seconds=1.0) if r.approvals == "interactive" else ScriptedApprover()
    RUNS[run_id] = {"run_id": run_id, "merger": merger_id, "scenario": r.scenario, "approvals": r.approvals,
                    "status": "RUNNING", "setup": notes}

    def go():
        try:
            run = make_conductor(approver).run("poc1_orchestrator", merger_event(merger_id), merger_id)
            RUNS[run_id].update(status=run.status, output=run.output)
        except Exception as e:
            RUNS[run_id].update(status="ERROR", error=str(e))
    threading.Thread(target=go, daemon=True, name=f"merger-{run_id}").start()
    return RUNS[run_id]


@app.get("/api/runs")
def runs():
    return {"runs": list(RUNS.values())}


@app.get("/api/all-mergers")
def history():
    url = os.getenv("MERGER_DATABASE_URL", "")
    return {"mergers": all_mergers(url) if url else []}


def main():
    import uvicorn
    from orchestration.inprocess import use_network_banks
    use_network_banks()
    uvicorn.run(app, host=os.getenv("CONTROL_HOST", "127.0.0.1"), port=int(os.getenv("CONTROL_PORT", "8100")), log_level="warning")


if __name__ == "__main__":
    main()
