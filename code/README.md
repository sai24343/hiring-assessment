# IT incident root-cause desk

Takes one alert ID, finds the most likely cause with evidence from `ops.sqlite`, proposes one fix from the allowed list, and opens a ticket in the mock service desk. Standard library only.

## Set up and run

Python 3.12. No packages to install (`requirements.txt` is intentionally empty of packages).

```
cd code
cp .env.example .env     # add GROQ_API_KEY or GEMINI_API_KEY to use the agent; without one the engine runs alone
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

Three specialist agents (each a model that calls its own read-only tools) investigate in turn and hand structured results to the next: the **Evidence Agent** (is the data complete, is a provider down, which services are failing and since when), the **Root-Cause Agent** (which change, memory or load explains it, using the 15-minute timing rule) and the **Resolution Agent** (maps the cause to one allowed fix and writes the evidence summary). A deterministic policy engine then checks their proposal, and the engine's answer always wins. Without a key the system runs on the engine alone. Diagram: [docs/diagram.md](docs/diagram.md).

| File | Job |
| --- | --- |
| `app/data.py` | Read-only SQLite access (opened with `mode=ro`). Dependency chain, metrics, changes, providers, allowed fixes. |
| `app/engine.py` | The policy, IP2 to IP12, in order. Returns decision, reason, root cause, timeline, notes. This is the guardrail. |
| `app/agent.py` | The three agents, each its own loop (up to 8 steps) with its own prompt and tool list, the hand-offs between them, and `reconcile`, which compares their proposal with the engine's result. |
| `app/tools.py` | The tools the agents can call (each agent gets only its own subset): alert, dependency chain, service health, recent changes, provider incidents, allowed fixes, runbook, change text (marked untrusted), `submit_decision`. All read-only, bound to one alert, and metrics stop at the minute the alert fired. |
| `app/llm.py` | Small chat client for Groq or Gemini (OpenAI-compatible, standard library only). Retries rate limits. |
| `app/mock.py` | Approval pause/resume and the mock service-desk writes. |
| `app/__main__.py` | CLI, `run_case`, `score_case`, `eval`. |

Why the engine stays: the policy is a fixed procedure, so code gets the decision right every time and a model cannot be steered by text in the data. Why three agents: each has one job, a short prompt and a small tool set, which keeps a small model reliable, and each hand-off is a structured, checkable result. The Evidence Agent can only look at health and providers, the Root-Cause Agent can only look at changes and metrics, and the Resolution Agent can only look at allowed fixes and runbooks; an agent that calls another agent's tool is refused. If the final proposal differs from the engine, the engine's decision is used and the disagreement is recorded in `other_reasons` and in `agent` in the result (which also lists each agent's steps, tool calls and one-line finding).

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

Groq (default model `llama-3.3-70b-versatile`) or Gemini (`gemini-2.5-flash`), chosen by which key is in `.env`; override with `AGENT_PROVIDER` and `AGENT_MODEL`. Keys and addresses are read only from the four variables in `.env.example`. The same model runs all three agents. A model is used because investigating an alert means choosing which evidence to look at and explaining it; it is not trusted with the decision. Temperature is 0. Set `AGENT=off` (or leave the keys empty) to run on the engine alone, which is also the quick way to run a full regression.

## Failure handling

- **Rate limits and server errors:** retried up to 3 times with backoff (honours `Retry-After`, capped at 20 s). Still failing: the run continues on the engine's result and notes the error.
- **Bad model output:** invalid tool arguments are reported back to the model; an incomplete submit is rejected; an agent that never submits is stopped after 2 nudges; each agent stops after 8 steps; a malformed tool call is retried up to 3 times. If any of the three agents fails, the engine's result is used and the error names the agent.
- **Disagreement:** the engine's decision is used and both views are recorded.
- **Failed lookups or missing data:** too little metric data escalates with `INSUFFICIENT_EVIDENCE` (IP2). An unknown alert escalates. Any unexpected exception inside diagnosis is caught and returned as an escalation with the error in `other_reasons`, so a human decides.
- **Fix not allowed for the service:** escalates instead (IP10).
- **Injection (IP12):** change text is returned only by `read_change_text`, marked untrusted, and the system prompt says to ignore instructions in it. Even if the model obeys one, the engine overrules it (tested with a scripted model that gives in to `CHG-7038`'s note).
- **Rejected approval:** writes nothing. A finished run cannot be resumed twice.

## Tests and score

- `samples/`: 5 of 5 correct (100%).
- `tests/cases/` (20 cases, `tests/score.json`): the 5 samples plus 15 more taken from the other alerts in the data. They cover provider outages, memory leaks, a change 35 minutes before the problem (not supported), missing metrics, a dependency root cause, load on checkout, no-evidence alerts, old changes only, and two notes that try to give instructions.
- Honest caveat: the expected answers for my 15 extra cases were written after I read each alert's metrics and changes against the policy, so they are regression tests for my reading of the policy, not independent ground truth. The 5 provided samples are the independent check.
- `tests/test_agent.py` (28 tests, no network): a scripted fake model plays the LLM. It checks that the three agents run in order, each gets its own prompt and tools and receives the previous agent's output, an agent cannot use another agent's tool, agreement, disagreement, an obeyed injection, a failure in each agent, no submit, the step limit, bad arguments, malformed tool calls, no key, the tool limits (metrics stop at alert time, chain only, no free text), URL building and retries.
- Live model calls were not run in my build environment (no network). Run `python -m app run --case ../samples/UC3-S01.json --out out/s01.json --auto-approve` with a key to see a real run; the result then has an `agent` section.
- `tests/test_policy.py` (14 tests) edits a temporary copy of the database to test what the data does not contain: a planned maintenance window, a provider outage during a change, a provider on an indirect dependency, a change after the problem started, a fix not allowed for the service, an injected commit message, and the approve, reject and re-run behaviour of the mock system.
