"""Helpers shared by every worker.

A worker receives a Conductor Task (input_data, workflow_instance_id, task_id),
loads the merger config named by `correlationId`, does its job through the
bank adapter / control-plane store, and returns a dict that becomes the task
output. Raising an exception fails the task and Conductor retries it
according to the task definition (retryable errors); NonRetryableException
fails it terminally.
"""
from __future__ import annotations

import hashlib
import json
import logging

from conductor.client.worker.exception import NonRetryableException

from agents.llm import client_for as llm_client_for
from backend.adapters.bank_client import BankAPIError, client_for
from backend.config import MergerConfig, load_merger
from backend.store import Store

log = logging.getLogger("merger.workers")

__all__ = ["I", "env", "wf_id", "task_id", "bank", "llm", "digest", "contract", "Transient", "NonRetryableException",
           "BankAPIError", "raise_if_retryable"]


class Transient(Exception):
    """Raise to fail the task so Conductor retries it (task-def retry policy)."""


def I(task) -> dict:                # noqa: E743 - short name reads well in workers
    return task.input_data or {}


def wf_id(task) -> str:
    return getattr(task, "workflow_instance_id", None) or I(task).get("_workflowId") or "local"


def task_id(task) -> str:
    return getattr(task, "task_id", None) or "local-task"


def env(task) -> tuple[MergerConfig, Store]:
    cid = I(task).get("correlationId")
    if not cid:
        raise NonRetryableException("correlationId is required in every task input")
    try:
        cfg = load_merger(cid)
    except FileNotFoundError as e:
        raise NonRetryableException(str(e))
    return cfg, Store(cfg)


def bank(cfg: MergerConfig, bank_id: str):
    return client_for(cfg, bank_id)


def llm(cfg: MergerConfig, store: Store):
    return llm_client_for(cfg, store)


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:12]


def raise_if_retryable(e: BankAPIError):
    """Transient bank errors fail the task (Conductor retries); business errors
    are returned to the workflow as data for POC 5."""
    if e.retryable:
        raise Transient(f"{e.bank_id} {e.code}: {e.message}") from e


def contract(correlation_id: str, status: str, risk: str = "LOW", evidence: list | None = None,
             action_type: str = "NONE", **action) -> dict:
    """The shared output of every workflow (contract/response.schema.json)."""
    return {"status": status, "recommendedAction": {"type": action_type, **action}, "risk": risk,
            "evidence": [str(e) for e in (evidence or [])], "correlationId": correlation_id}
