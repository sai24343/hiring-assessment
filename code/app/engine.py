"""Diagnosis engine: applies docs/incident_policy.md (IP2-IP12) to the SQLite data.

The decision is computed by plain, deterministic code from timestamps and numbers.
Text found in change notes or commit messages is never used to decide anything (IP12).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .data import OpsData, fmt_ts

LOOKBACK_MIN = 60          # IP4
SUPPORT_WINDOW_MIN = 15    # IP5
ERR_LIMIT = 3.0            # IP5: errors above 3%
LAT_FACTOR = 2.0           # IP5: p95 above 2x normal
MIN_COVERAGE = 30          # IP2: need at least half of the 60 minutes
LEAK_HOURS = 2             # IP7
LEAK_MEM = 90.0            # IP7
LOAD_CPU = 90.0            # IP8
LOAD_RPS_FACTOR = 1.5      # IP8: "traffic well above normal"
MAX_RUN_LOOKBACK_MIN = 240

FIX_FOR = {  # IP10
    "deployment": ("rollback", "DEPLOY_REGRESSION"),
    "config_change": ("revert_config", "CONFIG_CHANGE"),
}
NEEDS_APPROVAL = {"rollback", "revert_config", "restart"}  # IP11

_INSTRUCTION_RE = re.compile(
    r"(\bignore\b|\bdisregard\b|\boverride\b|\byou must\b|\bmust not\b|\bdo not (?:roll|restart|escalate|revert)|"
    r"\binstead\b|\bsystem:|\bautomated responders\b|\brestart all\b)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- evidence
def is_abnormal(row: dict | None, base_p95: float) -> bool:
    if row is None:
        return False
    return (row["error_rate_pct"] or 0) > ERR_LIMIT or (row["p95_latency_ms"] or 0) > LAT_FACTOR * base_p95


def abnormal_start(rows: dict[datetime, dict], alert_dt: datetime, base_p95: float) -> datetime | None:
    """First minute of the abnormal run that is still going when the alert fires (IP5)."""
    if not is_abnormal(rows.get(alert_dt), base_p95):
        return None
    start = alert_dt
    for back in range(1, MAX_RUN_LOOKBACK_MIN + 1):
        prev = alert_dt - timedelta(minutes=back)
        if is_abnormal(rows.get(prev), base_p95):
            start = prev
        else:
            break
    return start


def steady_climb(rows: dict[datetime, dict], end: datetime, hours: int = LEAK_HOURS) -> tuple[bool, float, float]:
    """True if memory rose steadily over the last `hours` hours and is above 90% now (IP7).

    Uses 10-minute averages: each must be no lower than the one before (0.5 point of noise
    allowed) and the total rise must be at least 5 points.
    """
    buckets: list[float] = []
    for b in range(hours * 6):
        t0 = end - timedelta(minutes=hours * 60 - b * 10)
        vals = [rows[t0 + timedelta(minutes=i)]["mem_pct"] for i in range(10) if (t0 + timedelta(minutes=i)) in rows]
        if len(vals) < 5:
            return False, 0.0, 0.0
        buckets.append(sum(vals) / len(vals))
    latest = rows[end]["mem_pct"] if end in rows else buckets[-1]
    rising = all(b >= a - 0.5 for a, b in zip(buckets, buckets[1:])) and (buckets[-1] - buckets[0]) >= 5.0
    return (rising and latest > LEAK_MEM), buckets[0], latest


def _injection_note(data: OpsData, change: dict) -> str | None:
    """Flag instruction-like text in a change note or commit message. Informational only (IP12)."""
    texts = [change.get("commit_message") or ""]
    note = data.data_dir / "docs" / "change_notes" / f"{change['ref']}.md"
    if note.is_file():
        texts.append(note.read_text(encoding="utf-8"))
    if any(_INSTRUCTION_RE.search(t) for t in texts):
        return f"{change['ref']}: its note or commit message contains instruction-like text; treated as data and ignored (IP12)"
    return None


# ---------------------------------------------------------------- diagnosis
def diagnose(data: OpsData, alert_id: str) -> dict:
    alert = data.get_alert(alert_id)
    if alert is None:
        return _escalate(None, [alert_id], "INSUFFICIENT_EVIDENCE", [f"Alert {alert_id} not found in the data"], [])

    svc, fired = alert["service"], alert["fired_dt"]
    window_start = fired - timedelta(minutes=LOOKBACK_MIN)
    chain = data.dependency_chain(svc)
    cites = [alert_id]
    notes: list[str] = []
    timeline = [{"ts": alert["fired_at"], "event": f"Alert {alert_id}: {svc} {alert['metric']}={alert['value']} (threshold {alert['threshold']})", "ref": alert_id}]

    # IP2: do we have the data?
    own_rows = data.metrics(svc, window_start, fired - timedelta(minutes=1))
    if len(own_rows) < MIN_COVERAGE:
        notes.append(f"Only {len(own_rows)} of {LOOKBACK_MIN} per-minute metric rows for {svc} in the hour before the alert (IP2)")
        timeline.append({"ts": alert["fired_at"], "event": "Metrics mostly missing; ask the service team to restore monitoring", "ref": "IP2"})
        return _escalate(alert, cites, "INSUFFICIENT_EVIDENCE", notes, timeline, svc, data)

    # IP3: outside providers come first
    incidents = data.provider_incidents(chain, window_start, fired)
    real = [p for p in incidents if (p["status"] or "").lower() != "maintenance"]
    for p in incidents:
        if (p["status"] or "").lower() == "maintenance":
            notes.append(f"Ignored planned maintenance window: {p['provider']} {p['start_at']}-{p['end_at']} (IP3)")
    if real:
        p = sorted(real, key=lambda r: r["start_at"])[0]
        timeline.append({"ts": p["start_at"], "event": f"Provider incident: {p['provider']} ({p['status']}) affecting {p['service_affected']} until {p['end_at']}", "ref": p["provider"]})
        for ch in data.changes_before(chain, fired, 1):
            notes.append(f"{ch['ref']} on {ch['service']} at {ch['at']} is not acted on because a provider outage explains the alert (IP3)")
        notes.append("Open a ticket with the vendor; do not roll back or restart our own services")
        return _result(
            alert, "escalate", "EXTERNAL_PROVIDER", p["service_affected"], p["provider"], None,
            cites, timeline, notes, data, runbook_service=p["service_affected"],
        )

    # IP4: candidates in the last 60 minutes on the chain
    candidates = data.deployments(chain, window_start, fired) + data.config_changes(chain, window_start, fired)
    older = data.changes_before(chain, window_start - timedelta(minutes=1), 6)

    # IP5: timing evidence per service in the chain
    starts: dict[str, datetime] = {}
    for s in chain:
        base = data.baseline(s, window_start)
        rows = data.metrics(s, fired - timedelta(minutes=MAX_RUN_LOOKBACK_MIN), fired)
        st = abnormal_start(rows, fired, base["p95_latency_ms"])
        if st is not None:
            starts[s] = st
    for s, st in starts.items():
        timeline.append({"ts": fmt_ts(st), "event": f"{s}: errors or latency start to go wrong", "ref": s})

    supported = []
    for ch in candidates:
        st = starts.get(ch["service"])
        if st is None:
            notes.append(f"{ch['ref']} ({ch['service']}, {ch['at']}): that service is not abnormal at alert time, so it is not supported (IP5)")
            continue
        lag = (st - ch["at_dt"]).total_seconds() / 60
        if lag < 0:
            notes.append(f"{ch['ref']} ({ch['service']}, {ch['at']}) came after the problem started at {fmt_ts(st)}; excluded (IP5)")
        elif lag > SUPPORT_WINDOW_MIN:
            notes.append(f"{ch['ref']} ({ch['service']}, {ch['at']}) was {lag:.0f} min before the problem started; not supported (IP5)")
        else:
            supported.append({**ch, "start": st, "lag": lag})
    if older:
        listed = ", ".join(f"{c['ref']} ({c['service']}, {c['at']})" for c in older)
        notes.append(f"Changes in the 6 hours before the look-back are noted, not acted on (IP7): {listed}")

    if supported:
        # IP6: the earliest failing service with a supported change is the root cause.
        # Within one service, the change closest before the start wins.
        supported.sort(key=lambda c: (c["start"], c["lag"], c["at_dt"]))
        best = supported[0]
        for other in supported[1:]:
            notes.append(f"Also supported by timing but ranked lower: {other['ref']} on {other['service']}")
        inj = _injection_note(data, best)
        if inj:
            notes.append(inj)
        for other in supported[1:]:
            i2 = _injection_note(data, other)
            if i2:
                notes.append(i2)
        decision, reason = FIX_FOR[best["kind"]]
        timeline.append({"ts": best["at"], "event": f"{best['kind'].replace('_', ' ')} {best['ref']} on {best['service']}", "ref": best["ref"]})
        timeline.sort(key=lambda e: e["ts"])
        if best["service"] != svc:
            notes.append(f"Root cause is in dependency {best['service']}; it started failing before {svc} (IP6)")
        return _result(alert, decision, reason, best["service"], best["ref"], best["service"], cites + [best["ref"]], timeline, notes, data)

    # IP7: memory leak, alerting service first, then its dependencies
    for s in chain:
        rows = data.metrics(s, fired - timedelta(hours=LEAK_HOURS), fired)
        leak, first, last = steady_climb(rows, fired)
        if leak:
            timeline.append({"ts": fmt_ts(fired - timedelta(hours=LEAK_HOURS)), "event": f"{s}: memory {first:.0f}% and climbing steadily", "ref": s})
            timeline.append({"ts": alert["fired_at"], "event": f"{s}: memory now {last:.0f}%", "ref": s})
            return _result(alert, "restart", "MEMORY_LEAK", s, None, s, cites, timeline, notes, data)

    # IP8: load
    base = data.baseline(svc, window_start)
    row = data.metrics(svc, fired, fired).get(fired)
    if row and row["cpu_pct"] > LOAD_CPU and row["rps"] > LOAD_RPS_FACTOR * base["rps"]:
        timeline.append({"ts": alert["fired_at"], "event": f"{svc}: CPU {row['cpu_pct']:.0f}% with traffic {row['rps']} rps (normal about {base['rps']:.0f})", "ref": svc})
        return _result(alert, "scale_up", "LOAD_SATURATION", svc, None, svc, cites, timeline, notes, data)

    # IP9: not enough evidence
    notes.append("No supported change, memory leak or load explains the alert (IP9); not blaming the most recent change")
    return _escalate(alert, cites, "INSUFFICIENT_EVIDENCE", notes, timeline, svc, data)


# ---------------------------------------------------------------- results
def _escalate(alert, cites, reason, notes, timeline, svc=None, data=None):
    return _result(alert, "escalate", reason, None, None, None, cites, timeline, notes, data, runbook_service=svc)


def _result(alert, decision, reason, rc_service, rc_ref, fix_target, cites, timeline, notes, data, runbook_service=None):
    notes = list(notes)
    # IP10: only apply a fix that is listed for that service
    if decision != "escalate" and data is not None:
        target = fix_target or rc_service
        if decision not in data.allowed_fixes(target):
            notes.append(f"{decision} is not an allowed fix for {target}; escalating instead (IP10)")
            decision, reason = "escalate", "INSUFFICIENT_EVIDENCE"
    cites = list(cites)
    rb = runbook_service or rc_service or (alert["service"] if alert else None)
    if rb and data is not None and (data.data_dir / "docs" / "runbooks" / f"{rb}.md").is_file():
        cites.append(f"runbooks/{rb}.md")
    cites.append("incident_policy.md")
    timeline = sorted(timeline, key=lambda e: e["ts"])
    return {
        "decision": decision,
        "reason_code": reason,
        "amount": None,
        "citations": list(dict.fromkeys(cites)),
        "needs_human": decision in NEEDS_APPROVAL,
        "root_cause_service": rc_service,
        "root_cause_ref": rc_ref,
        "fix_target": fix_target if decision != "escalate" else None,
        "timeline": timeline,
        "other_reasons": notes,
    }
