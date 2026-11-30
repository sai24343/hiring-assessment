"""Read-only access to the ops data pack (data/ops.sqlite)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

TS_FMT = "%Y-%m-%dT%H:%M"


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, TS_FMT)


def fmt_ts(value: datetime) -> str:
    return value.strftime(TS_FMT)


class OpsData:
    """Thin wrapper around the SQLite file. Opens it read-only: source data is never changed."""

    def __init__(self, data_dir: Path):
        db = Path(data_dir) / "data" / "ops.sqlite"
        if not db.is_file():
            raise FileNotFoundError(f"ops.sqlite not found at {db} (set DATA_DIR to the pack folder)")
        self.data_dir = Path(data_dir)
        self.conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row
        self._deps = None

    # ---- alerts -------------------------------------------------------
    def get_alert(self, alert_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        if row is None:
            return None
        alert = dict(row)
        alert["fired_dt"] = parse_ts(alert["fired_at"])
        return alert

    # ---- dependencies -------------------------------------------------
    def dependency_edges(self) -> dict[str, list[str]]:
        if self._deps is None:
            deps: dict[str, list[str]] = {}
            for r in self.conn.execute("SELECT service, depends_on FROM dependencies"):
                deps.setdefault(r["service"], []).append(r["depends_on"])
            self._deps = deps
        return self._deps

    def dependency_chain(self, service: str) -> list[str]:
        """The service plus everything it depends on, directly or indirectly (cycle safe)."""
        deps = self.dependency_edges()
        seen, order, stack = {service}, [service], [service]
        while stack:
            for nxt in deps.get(stack.pop(0), []):
                if nxt not in seen:
                    seen.add(nxt)
                    order.append(nxt)
                    stack.append(nxt)
        return order

    # ---- metrics ------------------------------------------------------
    def metrics(self, service: str, start: datetime, end: datetime) -> dict[datetime, dict]:
        """Per-minute rows with start <= ts <= end, keyed by datetime."""
        rows = self.conn.execute(
            "SELECT * FROM metrics WHERE service = ? AND ts >= ? AND ts <= ? ORDER BY ts",
            (service, fmt_ts(start), fmt_ts(end)),
        ).fetchall()
        return {parse_ts(r["ts"]): dict(r) for r in rows}

    def baseline(self, service: str, before: datetime) -> dict[str, float]:
        """Normal level of a service: the median of its history before `before`.

        Incidents are short, so the median ignores them. Falls back to the whole table
        when there is little history (alerts near the start of the 14 days).
        """
        rows = self.conn.execute(
            "SELECT p95_latency_ms, rps, cpu_pct, mem_pct FROM metrics WHERE service = ? AND ts < ?",
            (service, fmt_ts(before)),
        ).fetchall()
        if len(rows) < 240:
            rows = self.conn.execute(
                "SELECT p95_latency_ms, rps, cpu_pct, mem_pct FROM metrics WHERE service = ?", (service,)
            ).fetchall()
        return {k: _median([r[k] for r in rows if r[k] is not None]) for k in ("p95_latency_ms", "rps", "cpu_pct", "mem_pct")}

    # ---- changes ------------------------------------------------------
    def deployments(self, services: list[str], start: datetime, end: datetime) -> list[dict]:
        return self._changes("deployments", "deploy_id", "deployed_at", services, start, end)

    def config_changes(self, services: list[str], start: datetime, end: datetime) -> list[dict]:
        return self._changes("config_changes", "change_id", "changed_at", services, start, end)

    def _changes(self, table, id_col, ts_col, services, start, end) -> list[dict]:
        marks = ",".join("?" * len(services))
        rows = self.conn.execute(
            f"SELECT * FROM {table} WHERE service IN ({marks}) AND {ts_col} >= ? AND {ts_col} <= ? ORDER BY {ts_col}",
            (*services, fmt_ts(start), fmt_ts(end)),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["ref"] = d[id_col]
            d["at"] = d[ts_col]
            d["at_dt"] = parse_ts(d[ts_col])
            d["kind"] = "deployment" if table == "deployments" else "config_change"
            out.append(d)
        return out

    def changes_before(self, services: list[str], end: datetime, limit_hours: int = 24) -> list[dict]:
        start = end - timedelta(hours=limit_hours)
        return self.deployments(services, start, end) + self.config_changes(services, start, end)

    # ---- providers / fixes -------------------------------------------
    def provider_incidents(self, services: list[str], start: datetime, end: datetime) -> list[dict]:
        """Provider records on these services that overlap [start, end]. Includes maintenance rows;
        the caller decides what to ignore."""
        marks = ",".join("?" * len(services))
        rows = self.conn.execute(
            f"SELECT * FROM external_status WHERE service_affected IN ({marks}) AND start_at <= ? AND end_at >= ?",
            (*services, fmt_ts(end), fmt_ts(start)),
        ).fetchall()
        return [dict(r) for r in rows]

    def allowed_fixes(self, service: str) -> set[str]:
        return {r["fix"] for r in self.conn.execute("SELECT fix FROM allowed_fixes WHERE service = ?", (service,))}


def _median(values: list[float]) -> float:
    values = sorted(values)
    if not values:
        return 0.0
    mid = len(values) // 2
    return float(values[mid]) if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


@lru_cache(maxsize=4)
def open_data(data_dir: str) -> OpsData:
    return OpsData(Path(data_dir))
