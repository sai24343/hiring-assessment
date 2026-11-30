# IT incident root-cause desk

Takes one alert ID, finds the most likely cause with evidence from `ops.sqlite`, proposes one fix from the allowed list, and opens a ticket in the mock service desk. Standard library only.

## Set up and run

Python 3.12. No packages to install (`requirements.txt` is intentionally empty of packages).

```
cd code
cp .env.example .env     # optional: nothing in this system needs a key
python -m app run --case ../samples/UC3-S01.json --out out/UC3-S01.json --auto-approve
python -m app eval --cases ../samples
python -m app eval --cases tests/cases       # writes tests/score.json
python -m unittest tests.test_policy -v      # policy edge cases on a temporary copy of the data
```

- `DATA_DIR` points at the pack folder (the one holding `data/` and `docs/`). It defaults to the repository root.
- Without `--auto-approve`, a rollback, config revert or restart pauses and prints a `run_id`. Resume with `python -m app approve <run_id> --action approve|reject|change`. `approve` writes the ticket and action, `reject` writes nothing, `change` opens only a follow-up ticket (the engineer takes over, no action is recorded).
- Scale-up and escalate need no approval and are written straight away.
- Writes go to `mock_system/itsm_incidents.jsonl` and `mock_system/ops_actions.jsonl` at the repo root. A record is replaced if the same `case_id` runs again, so eval does not create duplicates.

## Design

One deterministic pipeline, no model. Diagram: [docs/diagram.md](docs/diagram.md).

| File | Job |
| --- | --- |
| `app/data.py` | Read-only SQLite access (opened with `mode=ro`). Dependency chain, metrics, changes, providers, allowed fixes. |
| `app/engine.py` | The policy, IP2 to IP12, in order. Returns decision, reason, root cause, timeline, notes. |
| `app/mock.py` | Approval pause/resume and the mock service-desk writes. |
| `app/__main__.py` | CLI, `run_case`, `score_case`, `eval`. |

Why no orchestrator of agents: the policy is a fixed procedure over windows and thresholds. Plain code gets it exactly right every time, runs in milliseconds, and is easy to test. A model adds cost and variance, and it can be steered by text in the data.

Judgement calls where the policy is not exact:

- **Normal level** is the median of that service's history before the 60-minute look-back (whole table if there are fewer than 240 rows). p95 above 2x that median is abnormal; errors above 3% are abnormal.
- **Start of the abnormal run** walks back from the alert minute while each minute is abnormal. A missing minute ends the run.
- **Supported change:** the service must be abnormal at alert time and the change must be 0 to 15 minutes before the start (same minute counts).
- **Root cause (IP6):** among services with a supported change, the one that started failing first. Within one service, the change closest before the start. Others are listed in `other_reasons`.
- **Missing data (IP2):** fewer than 30 of the 60 minutes before the alert.
- **Memory leak (IP7):** ten-minute averages over 2 hours never fall by more than 0.5 points, rise at least 5 points in total, and memory is now above 90%. The alerting service is checked first, then its dependencies.
- **Load (IP8):** CPU above 90% at the alert minute and traffic above 1.5x the median.
- **Provider (IP3):** any non-maintenance record on the alerting service or anything it depends on, directly or indirectly, that overlaps the hour before the alert.
- **Older changes (IP7):** changes made before the 60-minute look-back are only noted in `other_reasons`, never acted on. I list those from the 6 hours before the look-back. The policy sets no limit, so the 6 hours is my choice.
## Tools

The "tools" are plain functions in `data.py`: `get_alert`, `dependency_chain`, `metrics`, `baseline`, `deployments`, `config_changes`, `provider_incidents`, `allowed_fixes`. Each takes ids and times and returns dicts. If the database is missing, `OpsData` raises a clear error naming the path. An unknown alert ID returns an escalation instead of crashing.

## Models used and why

None. The decision comes only from timestamps and numbers. Change notes and commit messages are read only to flag instruction-like text in `other_reasons` (IP12); they never influence the decision. The ticket summary is a fixed template. `.env.example` keeps the Groq and Gemini variables from the starter pack, but nothing reads them.

## Failure handling

- **Rate limits and bad model replies:** not applicable, no model is called.
- **Failed lookups or missing data:** too little metric data escalates with `INSUFFICIENT_EVIDENCE` (IP2). An unknown alert escalates. Any unexpected exception inside diagnosis is caught and returned as an escalation with the error in `other_reasons`, so a human decides.
- **Fix not allowed for the service:** escalates instead (IP10).
- **Injection:** instruction-like text in notes is flagged and ignored (IP12).
- **Rejected approval:** writes nothing. A finished run cannot be resumed twice.

## Tests and score

- `samples/`: 5 of 5 correct (100%).
- `tests/cases/` (20 cases, `tests/score.json`): the 5 samples plus 15 more taken from the other alerts in the data. They cover provider outages, memory leaks, a change 35 minutes before the problem (not supported), missing metrics, a dependency root cause, load on checkout, no-evidence alerts, old changes only, and two notes that try to give instructions.
- Honest caveat: the expected answers for my 15 extra cases were written after I read each alert's metrics and changes against the policy, so they are regression tests for my reading of the policy, not independent ground truth. The 5 provided samples are the independent check.
- `tests/test_policy.py` (14 tests) edits a temporary copy of the database to test what the data does not contain: a planned maintenance window, a provider outage during a change, a provider on an indirect dependency, a change after the problem started, a fix not allowed for the service, an injected commit message, and the approve, reject and re-run behaviour of the mock system.
