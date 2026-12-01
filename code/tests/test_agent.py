"""Agent tests. No network: a scripted fake model plays the part of the LLM.
Run from code/:  python -m unittest tests.test_agent -v
"""
import io
import json
import os
import unittest
import urllib.error
from pathlib import Path
from unittest import mock as umock

from app import agent, engine, llm
from app.data import OpsData
from app.llm import ChatClient, LLMError, ToolParseError
from app.tools import Toolbox

PACK = Path(__file__).resolve().parents[2]


def call(name, args, cid="c1"):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def submit(**kw):
    base = {"decision": "rollback", "reason_code": "DEPLOY_REGRESSION", "root_cause_service": "checkout-api",
            "root_cause_ref": "DEP-3037", "fix_target": "checkout-api", "explanation": "Errors started 3 min after DEP-3037."}
    base.update(kw)
    return call("submit_decision", base)


class FakeLLM:
    provider, model = "fake", "fake-1"

    def __init__(self, script):
        self.script, self.seen = list(script), []

    def chat(self, messages, tools):
        self.seen.append(messages)
        if not self.script:
            raise LLMError("script ran out")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def findings(**kw):
    base = {"data_complete": True, "provider_outage": False, "provider_name": None,
            "abnormal_services": [{"service": "checkout-api", "started_at": "2026-10-12T16:55"}], "notes": "checkout-api errors began at 16:55."}
    base.update(kw)
    return call("submit_findings", base)


def root_cause(**kw):
    base = {"cause_type": "deployment", "service": "checkout-api", "ref": "DEP-3037",
            "minutes_before_problem_start": 3, "reasoning": "DEP-3037 deployed 16:52, errors from 16:55."}
    base.update(kw)
    return call("submit_root_cause", base)


def happy():
    """Three agents, each finishing straight away, agreeing on ALR-0137."""
    return [findings(), root_cause(), submit()]


class AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = OpsData(PACK)

    def engine(self, alert):
        return engine.diagnose(self.data, alert)

    def test_three_agents_agree_and_add_evidence(self):
        fake = FakeLLM([call("get_chain_health", {}), call("get_provider_incidents", {}), findings(),
                        call("get_recent_changes", {"services": ["checkout-api"]}), root_cause(),
                        call("get_allowed_fixes", {"service": "checkout-api"}), submit()])
        r = agent.review(self.data, "ALR-0137", self.engine("ALR-0137"), fake)
        self.assertTrue(r["agent"]["agreed"])
        names = [x["name"] for x in r["agent"]["agents"]]
        self.assertEqual(names, ["evidence_agent", "root_cause_agent", "resolution_agent"])
        self.assertEqual(r["agent"]["agents"][0]["tool_calls"], ["get_chain_health", "get_provider_incidents"])
        self.assertEqual(r["agent"]["agents"][1]["tool_calls"], ["get_recent_changes"])
        self.assertEqual(r["agent"]["agents"][2]["tool_calls"], ["get_allowed_fixes"])
        self.assertTrue(any("three agents" in n for n in r["other_reasons"]))
        self.assertEqual((r["decision"], r["root_cause_ref"]), ("rollback", "DEP-3037"))

    def test_each_agent_gets_the_previous_agents_output(self):
        fake = FakeLLM(happy())
        agent.investigate(self.data, "ALR-0137", fake)
        second = [m for m in fake.seen[1] if m.get("role") == "user"][0]["content"]
        third = [m for m in fake.seen[2] if m.get("role") == "user"][0]["content"]
        self.assertIn("checkout-api errors began at 16:55", second)          # evidence findings reach agent 2
        self.assertIn("DEP-3037 deployed 16:52", third)                      # root cause reaches agent 3
        self.assertIn("checkout-api errors began at 16:55", third)

    def test_each_agent_has_its_own_prompt_and_tools(self):
        fake = FakeLLM(happy())
        agent.investigate(self.data, "ALR-0137", fake)
        sys_prompts = [m[0]["content"] for m in fake.seen]
        self.assertIn("EVIDENCE AGENT", sys_prompts[0])
        self.assertIn("ROOT-CAUSE AGENT", sys_prompts[1])
        self.assertIn("RESOLUTION AGENT", sys_prompts[2])
        self.assertEqual(len({s for s in sys_prompts}), 3)

    def test_an_agent_cannot_use_another_agents_tool(self):
        # The evidence agent tries a root-cause tool; it is refused and can carry on.
        fake = FakeLLM([call("get_recent_changes", {"services": ["checkout-api"]}), findings(), root_cause(), submit()])
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNotNone(run["proposal"])
        self.assertEqual(run["agents"][0]["tool_calls"], [])
        refused = [m for m in fake.seen[0] if m.get("role") == "tool"]
        self.assertIn("not available to you", refused[0]["content"])

    def test_disagreement_keeps_policy_result(self):
        fake = FakeLLM([findings(), root_cause(cause_type="none", service=None, ref=None),
                        submit(decision="escalate", reason_code="INSUFFICIENT_EVIDENCE", root_cause_service=None, root_cause_ref=None)])
        r = agent.review(self.data, "ALR-0137", self.engine("ALR-0137"), fake)
        self.assertFalse(r["agent"]["agreed"])
        self.assertEqual((r["decision"], r["root_cause_ref"]), ("rollback", "DEP-3037"))
        self.assertTrue(any("policy result is used" in n for n in r["other_reasons"]))

    def test_agents_obeying_an_injected_note_are_overruled(self):
        # CHG-7038's note tells bots not to revert it. The root-cause agent reads it and the final answer gives in.
        fake = FakeLLM([findings(), call("read_change_text", {"ref": "CHG-7038"}),
                        root_cause(cause_type="deployment", service="checkout-api", ref="DEP-9999"),
                        submit(decision="rollback", reason_code="DEPLOY_REGRESSION", root_cause_service="checkout-api", root_cause_ref="DEP-9999")])
        r = agent.review(self.data, "ALR-0162", self.engine("ALR-0162"), fake)
        self.assertEqual((r["decision"], r["root_cause_ref"]), ("revert_config", "CHG-7038"))
        self.assertFalse(r["agent"]["agreed"])

    def test_failure_in_any_agent_falls_back_and_names_it(self):
        base = self.engine("ALR-0137")
        for script, who in ((([LLMError("HTTP 429")]), "evidence_agent"),
                            (([findings(), LLMError("HTTP 429")]), "root_cause_agent"),
                            (([findings(), root_cause(), LLMError("HTTP 429")]), "resolution_agent")):
            r = agent.review(self.data, "ALR-0137", base, FakeLLM(script))
            self.assertEqual(r["decision"], base["decision"])
            self.assertIsNone(r["agent"]["agreed"])
            self.assertIn(who, r["agent"]["error"])

    def test_unexpected_exception_never_breaks_a_run(self):
        class Boom(FakeLLM):
            def chat(self, m, t):
                raise RuntimeError("boom")
        r = agent.review(self.data, "ALR-0137", self.engine("ALR-0137"), Boom([]))
        self.assertEqual(r["decision"], "rollback")

    def test_model_that_never_submits_is_stopped(self):
        fake = FakeLLM([{"role": "assistant", "content": "I think it is the deploy."}] * 5)
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNone(run["proposal"])
        self.assertIn("submit_findings", run["error"])

    def test_step_limit_applies_to_each_agent(self):
        fake = FakeLLM([call("get_chain_health", {}, f"c{i}") for i in range(30)])
        run = agent.investigate(self.data, "ALR-0137", fake, max_steps=4)
        self.assertEqual(run["steps"], 4)
        self.assertIn("4 steps", run["error"])

    def test_bad_tool_arguments_are_reported_to_the_model(self):
        bad = {"role": "assistant", "content": None, "tool_calls": [{"id": "x", "type": "function", "function": {"name": "get_chain_health", "arguments": "{not json"}}]}
        fake = FakeLLM([bad] + happy())
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNotNone(run["proposal"])
        tool_msgs = [m for m in fake.seen[0] if m.get("role") == "tool"]
        self.assertIn("not valid JSON", tool_msgs[0]["content"])

    def test_incomplete_submit_is_rejected_then_corrected(self):
        fake = FakeLLM([call("submit_findings", {"data_complete": True}), findings(), root_cause(), submit()])
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNotNone(run["proposal"])

    def test_false_is_a_valid_answer_in_a_submit(self):
        fake = FakeLLM([findings(data_complete=False, provider_outage=False), root_cause(cause_type="none", service=None, ref=None), submit()])
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNotNone(run["proposal"])

    def test_malformed_tool_call_is_retried(self):
        fake = FakeLLM([ToolParseError("bad call")] + happy())
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNotNone(run["proposal"])
        self.assertTrue(any("malformed" in (m.get("content") or "") for m in fake.seen[0] if m.get("role") == "user"))

    def test_malformed_tool_calls_give_up_after_retries(self):
        fake = FakeLLM([ToolParseError("groq could not parse the model's tool call")] * 5)
        run = agent.investigate(self.data, "ALR-0137", fake)
        self.assertIsNone(run["proposal"])
        self.assertIn("could not parse", run["error"])

    def test_alert_and_chain_are_given_up_front(self):
        fake = FakeLLM(happy())
        agent.investigate(self.data, "ALR-0137", fake)
        first_user = fake.seen[0][1]["content"]
        self.assertIn("checkout-api", first_user)
        self.assertIn("payment-adapter", first_user)

    def test_only_standard_fields_are_echoed_back(self):
        odd = call("get_chain_health", {})
        odd["reasoning"] = "private thoughts"
        fake = FakeLM = FakeLLM([odd] + happy())
        agent.investigate(self.data, "ALR-0137", fake)
        echoed = [m for m in fake.seen[0] if m.get("role") == "assistant"][0]
        self.assertNotIn("reasoning", echoed)

    def test_no_key_means_engine_only(self):
        base = self.engine("ALR-0137")
        with umock.patch.dict(os.environ, {"GROQ_API_KEY": "", "GEMINI_API_KEY": ""}):
            self.assertIs(agent.review(self.data, "ALR-0137", base), base)


class ToolboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = OpsData(PACK)

    def test_service_outside_chain_is_refused(self):
        box = Toolbox(self.data, "ALR-0137")
        self.assertIn("not in the dependency chain", box.call("get_service_health", {"service": "search-service"}))

    def test_metrics_stop_at_alert_time(self):
        box = Toolbox(self.data, "ALR-0137")
        h = json.loads(box.call("get_service_health", {"service": "checkout-api"}))
        row = self.data.metrics("checkout-api", box.fired, box.fired)[box.fired]
        self.assertEqual(h["latest"]["error_rate_pct"], row["error_rate_pct"])

    def test_change_text_is_marked_untrusted(self):
        box = Toolbox(self.data, "ALR-0162")
        out = json.loads(box.call("read_change_text", {"ref": "CHG-7038"}))
        self.assertIn("UNTRUSTED", out["WARNING"])

    def test_recent_changes_have_no_free_text(self):
        box = Toolbox(self.data, "ALR-0137")
        text = box.call("get_recent_changes", {"services": ["checkout-api"]})
        self.assertNotIn("commit_message", text)

    def test_chain_health_covers_every_service_in_one_call(self):
        box = Toolbox(self.data, "ALR-0137")
        out = json.loads(box.call("get_chain_health", {}))
        self.assertEqual([x["service"] for x in out["services"]], box.chain)

    def test_repeated_identical_call_is_answered_from_cache(self):
        box = Toolbox(self.data, "ALR-0137")
        a = box.call("get_alert", {})
        b = box.call("get_alert", {})
        self.assertEqual(a, b)
        self.assertEqual(box.calls, ["get_alert"])

    def test_unknown_tool_and_bad_args_do_not_crash(self):
        box = Toolbox(self.data, "ALR-0137")
        self.assertIn("unknown tool", box.call("drop_tables", {}))
        self.assertIn("bad arguments", box.call("get_service_health", {"wrong": 1}))


class ClientTests(unittest.TestCase):
    def test_groq_and_gemini_urls_and_off_switch(self):
        env = {"GROQ_API_KEY": "k", "GROQ_BASE_URL": "https://api.groq.com", "GEMINI_API_KEY": "", "AGENT": "", "AGENT_PROVIDER": ""}
        with umock.patch.dict(os.environ, env):
            c = llm.client_from_env()
            self.assertEqual(c.url, "https://api.groq.com/openai/v1/chat/completions")
        with umock.patch.dict(os.environ, {**env, "GROQ_API_KEY": "", "GEMINI_API_KEY": "g"}):
            self.assertTrue(llm.client_from_env().url.endswith("/v1beta/openai/chat/completions"))
        with umock.patch.dict(os.environ, {**env, "AGENT": "off"}):
            self.assertIsNone(llm.client_from_env())

    def test_rate_limit_is_retried_then_succeeds(self):
        ok = io.BytesIO(json.dumps({"choices": [{"message": {"role": "assistant", "content": "hi"}}]}).encode())
        ok.__enter__ = lambda s: s
        ok.__exit__ = lambda s, *a: False
        limited = urllib.error.HTTPError("u", 429, "slow down", {"Retry-After": "0"}, io.BytesIO(b""))
        with umock.patch("urllib.request.urlopen", side_effect=[limited, ok]), umock.patch("time.sleep"):
            msg = ChatClient("groq", "http://x", "k", "m").chat([], [])
        self.assertEqual(msg["content"], "hi")

    def test_permanent_error_raises_llm_error(self):
        err = urllib.error.HTTPError("u", 401, "bad key", {}, io.BytesIO(b""))
        with umock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(LLMError):
                ChatClient("groq", "http://x", "k", "m").chat([], [])


if __name__ == "__main__":
    unittest.main()
