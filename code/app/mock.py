"""Approval step and the mock IT service desk (mock_system/*.jsonl)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _rewrite_without(path: Path, case_id: str) -> list[str]:
    if not path.is_file():
        return []
    keep = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            if json.loads(line).get("case_id") == case_id:
                continue
        except json.JSONDecodeError:
            pass
        keep.append(line)
    return keep


def _upsert(path: Path, record: dict) -> None:
    """Append a record, replacing an earlier one for the same case so re-runs and eval don't duplicate."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = _rewrite_without(path, record["case_id"])
    lines.append(json.dumps(record, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_mock(repo_dir: Path, result: dict, approver: str, note: str = "") -> None:
    """Write the ticket and (if there is a fix) the approved action. Call only once the decision is final."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    mock = repo_dir / "mock_system"
    ticket = {
        "ticket_id": "INC-" + result["trace_id"][:8].upper(),
        "case_id": result["case_id"],
        "created_at": now,
        "decision": result["decision"],
        "reason_code": result["reason_code"],
        "root_cause_service": result.get("root_cause_service"),
        "root_cause_ref": result.get("root_cause_ref"),
        "summary": summarise(result),
        "citations": result["citations"],
        "needs_human": result["needs_human"],
        "approved_by": approver,
        "trace_id": result["trace_id"],
    }
    if note:
        ticket["note"] = note
    _upsert(mock / "itsm_incidents.jsonl", ticket)
    if result["decision"] != "escalate" and not note:
        action = {
            "action_id": "ACT-" + uuid.uuid4().hex[:8].upper(),
            "case_id": result["case_id"],
            "created_at": now,
            "action": result["decision"],
            "target_service": result.get("fix_target"),
            "ref": result.get("root_cause_ref"),
            "approved_by": approver,
            "trace_id": result["trace_id"],
        }
        _upsert(mock / "ops_actions.jsonl", action)


def summarise(result: dict) -> str:
    """Plain template summary. No model involved, so nothing in the source text can steer it."""
    d, r = result["decision"], result["reason_code"]
    svc, ref = result.get("root_cause_service"), result.get("root_cause_ref")
    if d == "escalate":
        base = f"Escalate ({r})"
        if ref:
            base += f": {ref} affecting {svc}"
        return base + ". " + "; ".join(result.get("other_reasons", [])[:2])
    if ref:
        return f"{d} {ref} on {svc} ({r})."
    return f"{d} {result.get('fix_target')} ({r})."


# ---- paused runs ---------------------------------------------------------
def runs_dir(code_dir: Path) -> Path:
    return code_dir / "runs"


def save_pending(code_dir: Path, result: dict) -> str:
    run_id = result["trace_id"]
    d = runs_dir(code_dir)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{run_id}.json").write_text(json.dumps({"status": "pending_approval", "result": result}, indent=2), encoding="utf-8")
    return run_id


def resume(code_dir: Path, repo_dir: Path, run_id: str, action: str) -> str:
    path = runs_dir(code_dir) / f"{run_id}.json"
    if not path.is_file():
        raise SystemExit(f"No paused run {run_id}")
    state = json.loads(path.read_text(encoding="utf-8"))
    if state["status"] != "pending_approval":
        raise SystemExit(f"Run {run_id} is already {state['status']}")
    result = state["result"]
    if action == "approve":
        write_mock(repo_dir, result, approver="on-call-engineer")
        state["status"] = "approved"
    elif action == "reject":
        state["status"] = "rejected"  # a rejected run writes nothing
    else:  # change: the engineer takes over, so only a ticket for follow-up is opened
        write_mock(repo_dir, result, approver="on-call-engineer", note="Engineer changed the plan; no automated action taken")
        state["status"] = "changed"
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state["status"]
