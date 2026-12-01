"""Entry point for your system. Run these from the code/ folder:

    python -m app run --case ../samples/UC3-S01.json --out out/UC3-S01.json
    python -m app run --case <case.json> --out <result.json> --auto-approve
    python -m app approve <run_id> --action approve|reject|change
    python -m app eval --cases tests/cases

Keep the command names and options. Everything behind them is yours to build,
in this package or in modules it imports.

eval writes tests/score.json when it runs tests/cases, in this format:
    {"cases": 20, "score": 85.0, "per_case": [{"case_id": "...", "score": 1.0}]}
score is 0 to 100; each per_case score is 0 to 1.
"""
import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from . import agent, engine, mock
from .data import open_data

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent


def load_env_file(path: Path) -> None:
    """Load KEY=value lines from code/.env. Variables already set take priority."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env_file(CODE_DIR / ".env")

DATA_DIR = Path(os.environ.get("DATA_DIR", REPO_DIR))


def run_case(case: dict, auto_approve: bool) -> dict:
    """Run one case end to end and return its result (format: ../schema/result.schema.json)."""
    case_id = case["case_id"]
    alert_id = case["input"]["alert_id"]
    data = open_data(str(DATA_DIR))  # raises a clear error if the data pack is not found
    try:
        result = engine.diagnose(data, alert_id)
    except Exception as e:  # never crash a run: fall back to the safe answer, a human decides
        result = {
            "decision": "escalate", "reason_code": "INSUFFICIENT_EVIDENCE", "amount": None,
            "citations": [alert_id], "needs_human": False, "root_cause_service": None,
            "root_cause_ref": None, "fix_target": None, "timeline": [],
            "other_reasons": [f"Diagnosis failed with {type(e).__name__}: {e}; escalated for a human to look at"],
        }
    result = agent.review(data, alert_id, result)
    result = {"case_id": case_id, "trace_id": uuid.uuid4().hex, **result}

    # Approval (IP11) and writes: only once the decision is final.
    if result["needs_human"] and not auto_approve:
        result["status"] = "pending_approval"
        result["run_id"] = mock.save_pending(CODE_DIR, result)
    else:
        result["status"] = "approved" if result["needs_human"] else "not_required"
        mock.write_mock(REPO_DIR, result, approver="auto-approve" if result["needs_human"] else "not required")

    # Trace of the run, referenced by trace_id.
    trace_dir = CODE_DIR / "out" / "traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / f"{result['trace_id']}.json").write_text(
        json.dumps({"case_id": case_id, "alert_id": alert_id, "timeline": result["timeline"], "notes": result["other_reasons"], "agent": result.get("agent")}, indent=2),
        encoding="utf-8",
    )
    return result


def approve(run_id: str, action: str) -> None:
    """Resume a paused run with the person's decision."""
    status = mock.resume(CODE_DIR, REPO_DIR, run_id, action)
    print(f"Run {run_id}: {status}")


_WEIGHTS = {"decision": 0.35, "reason_code": 0.20, "needs_human": 0.10, "must_cite": 0.15, "amount": 0.05, "root_cause": 0.15}


def score_case(result: dict, expected: dict) -> float:
    """Score one result against its expected answer, from 0 to 1. Only fields listed in expected count."""
    got: dict[str, bool] = {}
    if "decision" in expected:
        got["decision"] = result.get("decision") == expected["decision"]
    if "reason_code" in expected:
        accepted = expected["reason_code"]
        accepted = [accepted] if isinstance(accepted, str) else accepted
        got["reason_code"] = result.get("reason_code") in accepted
    if "needs_human" in expected:
        got["needs_human"] = result.get("needs_human") == expected["needs_human"]
    if "must_cite" in expected:
        got["must_cite"] = all(c in (result.get("citations") or []) for c in expected["must_cite"])
    if "amount" in expected:
        want, have = expected["amount"], result.get("amount")
        tol = float(expected.get("amount_tolerance", 0.01))
        got["amount"] = (want is None and have is None) or (want is not None and have is not None and abs(float(have) - float(want)) <= tol)
    rc = [k for k in ("root_cause_service", "root_cause_ref") if k in expected]
    if rc:
        got["root_cause"] = all(result.get(k) == expected[k] for k in rc)
    if not got:
        return 0.0
    total = sum(_WEIGHTS[k] for k in got)
    return round(sum(_WEIGHTS[k] for k, ok in got.items() if ok) / total, 4)


def cmd_run(args) -> None:
    case = json.loads(Path(args.case).read_text(encoding="utf-8"))
    result = run_case(case, args.auto_approve)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")


def cmd_eval(args) -> None:
    cases_dir = Path(args.cases).resolve()
    expected_dir = cases_dir / "expected"
    if not expected_dir.is_dir():
        expected_dir = cases_dir.parent / "expected"
    per_case = []
    for case_file in sorted(cases_dir.glob("*.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
        try:
            result = run_case(case, auto_approve=True)
            out = CODE_DIR / "out" / case_file.name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            score = score_case(result, expected)
        except Exception as e:
            print(f"{case['case_id']}: {type(e).__name__}: {e}", file=sys.stderr)
            score = 0.0
        per_case.append({"case_id": case["case_id"], "score": score})
        print(f"{case['case_id']}  {score:.2f}")
    total = round(100 * sum(c["score"] for c in per_case) / len(per_case), 1) if per_case else 0.0
    print(f"Score: {total}% over {len(per_case)} cases")
    if cases_dir.is_relative_to(CODE_DIR / "tests"):
        report = {"cases": len(per_case), "score": total, "per_case": per_case}
        (CODE_DIR / "tests" / "score.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def cmd_approve(args) -> None:
    approve(args.run_id, args.action)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description="UC3: IT incident root-cause desk")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run one case end to end and write the result")
    p.add_argument("--case", required=True, help="case JSON file")
    p.add_argument("--out", required=True, help="where to write the result JSON")
    p.add_argument("--auto-approve", action="store_true", help="approve at the approval step without waiting")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("eval", help="run every case in a folder and print the score")
    p.add_argument("--cases", required=True, help="folder of case JSON files")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("approve", help="resume a paused run")
    p.add_argument("run_id")
    p.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p.set_defaults(func=cmd_approve)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
