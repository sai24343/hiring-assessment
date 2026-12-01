# How I used AI coding tools

**Tools used:**
- **Claude (claude.ai chat):** wrote the first version of the policy engine, the data layer, the mock service desk, the tests and the README, and later the investigation agent (`agent.py`, `tools.py`, `llm.py`, `tests/test_agent.py`). This chat is not recorded by the assessment hooks.
- **Grok:** produced an early draft of an agent. I did not use it in the final code.
- **GitHub Copilot in VS Code (recorded):** I used it to review `engine.py` against `incident_policy.md`, to wire the agent into `__main__.py`, and to review the agent code.

**What I did myself:**
- Unzipped the starter pack and ran `check_setup.py` until it said ALL SET.
- Copied the code into `code/` and ran the tests and evals on my machine.
- Created a Groq API key and kept it only in `code/.env`, which is not committed.
- Tested the agent live. The first runs failed (HTTP 403, then model not found, then a malformed tool call). I changed the model to `openai/gpt-oss-20b`, and the code was updated to handle those failures. The final run showed the agent agreeing with the policy check.
- Chose to keep the policy engine as the final decision-maker, with the agent investigating and explaining.

**What I checked:**
- The 5 provided samples pass, and the 20-case test set scores 100%. 38 unit tests pass.
- Copilot's review pointed out two choices the policy doesn't state: the 1.5x traffic threshold for load (IP8) and the 6-hour limit on older changes under IP7. Both are listed in the README as judgment calls.
- The extra test cases are regression tests that I wrote after reading the data against the policy, not independent ground truth. The 5 provided samples are the independent check.
- Live model calls work with Groq. I did not test Gemini.

**Limits and what I would change next:**
- A model could be tested on more varied alerts to see how often it disagrees with the policy check.
- The thresholds (15 minutes, 1.5x traffic, leak definition) could be made configurable.
- A `ResourceWarning` about unclosed database connections appears in the tests. It's harmless and I left it alone.