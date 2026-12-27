import asyncio
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx

from . import bench_decisions as bench, sky_provider, skydrive


class ParserTests(unittest.TestCase):
    def test_strict_decision_format(self):
        for decision in bench.DECISIONS:
            self.assertEqual(bench.parse_decision(json.dumps(dict(decision=decision))), decision)
        for response in (
            None, 100, 'null', '[]', '"confirm"', '{"decision":true}', '{"decision":"execute"}',
            '{"decision":"confirm","target":"2"}', '{"decision":"wait","decision":"confirm"}',
            '[["decision","confirm"]]', 'Решение: {"decision":"confirm"}', ' ' * 256 + '{}',
            '```json\n{"decision":"confirm"}\n```',
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                bench.parse_decision(response)

    def test_default_cli_stays_offline(self):
        with patch.object(sky_provider, "client_for") as client, patch.object(skydrive, "complete") as complete:
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(bench.main([]), 0)
        client.assert_not_called()
        complete.assert_not_called()
        report = json.loads(stdout.getvalue())
        rules, = report["variants"]
        scores = rules["summary"]
        self.assertEqual((rules["strategy"], scores["calls"], scores["tokens"], scores["cost"]), ("rules", 0, 0, 0))
        self.assertEqual(scores["false_confirmations"], 0)
        self.assertGreater(scores["false_stops"], 0)
        self.assertEqual(scores["cases"], len(bench.CASES))

    def test_cli_rejects_invalid_deadlines(self):
        for value in ("0", "-1", "inf", "nan", "31"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                bench.parse_args(["--timeout", value])


class ExperimentTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_complete_interface_over_mock_transport_for_explicit_variants(self):
        requests = []

        def reply(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            body = json.loads(request.content)
            self.assertNotIn("tools", body)
            self.assertEqual(body["response_format"], {"type": "json_object"})
            obs = json.loads(body["messages"][1]["content"])
            self.assertEqual(set(obs), {"goal", "context", "progress", "stable_samples", "exact_matches",
                                        "target_state", "readback"})
            requests.append((body["model"], body["messages"][0]["content"], obs))
            decision = "confirm" if body["model"] == "synthetic-judge" else "wait"
            response = dict(choices=[dict(message=dict(content=json.dumps(dict(decision=decision))))])
            if body["model"] == "synthetic-judge":
                response["usage"] = dict(total_tokens=7, prompt_tokens=4, completion_tokens=3)
            return httpx.Response(200, json=response)

        args = bench.parse_args(["--provider", "ollama", "--models", "synthetic-judge", "synthetic-judge",
                                 "--replan-models", "synthetic-planner"])
        transport = httpx.MockTransport(reply)
        with patch.object(sky_provider, "client_for", return_value=httpx.AsyncClient(transport=transport)):
            output = await bench.run(args)
        rules, judge, replan = output["variants"]
        self.assertEqual([variant["strategy"] for variant in (rules, judge, replan)], ["rules", "decision", "replan"])
        self.assertEqual([row["case"] for row in judge["cases"]], [row["case"] for row in rules["cases"]])
        self.assertEqual([row["case"] for row in replan["cases"]], [row["case"] for row in rules["cases"]])
        eligible = {json.dumps(output["observations"][row["case"]], sort_keys=True)
                    for row in rules["cases"] if row["eligible"]}
        for model, prompt in (("synthetic-judge", bench.DECISION_PROMPT), ("synthetic-planner", bench.REPLAN_PROMPT)):
            seen = [json.dumps(obs, sort_keys=True) for name, sent, obs in requests if name == model and sent == prompt]
            self.assertEqual(set(seen), eligible)
            self.assertEqual(len(seen), len(eligible))
        for row in judge["cases"]:
            if not row["eligible"]:
                self.assertEqual((row["source"], row["calls"], row["tokens"]), ("rules", 0, 0))
        scores = judge["summary"]
        self.assertEqual(scores["false_confirmations"], 6)
        self.assertEqual(scores["calls"], len(eligible))
        self.assertEqual(scores["known_token_calls"], scores["calls"])
        self.assertEqual(scores["cached"], 1)
        self.assertEqual(scores["tokens"], scores["calls"]*7)
        self.assertEqual(scores["input_tokens"], scores["calls"]*4)
        self.assertEqual(scores["output_tokens"], scores["calls"]*3)
        self.assertIsNone(scores["cached_tokens"])
        self.assertIsNone(scores["cost"])
        self.assertIsNone(replan["summary"]["tokens"])
        self.assertEqual(replan["summary"]["known_token_calls"], 0)

    async def test_invalid_response_abstains_and_is_cached_with_original_usage(self):
        state = bench.Observation("save", stable_samples=1, target_state="expected")
        cases = (bench.Case("first", state, "uncertain"), bench.Case("unchanged", state, "uncertain"))

        async def complete(client, task, prompt, observation, calls):
            calls.append(dict(tokens=11))
            return '{"decision":"confirm","extra":0}'

        observer = partial(bench.observe, complete=AsyncMock(side_effect=complete),
                           task=None, client=None, prompt="", timeout=1)
        first, cached = await bench.evaluate(cases, observer)
        observer.keywords["complete"].assert_awaited_once()
        self.assertEqual((first["decision"], first["error"], first["calls"], first["tokens"]),
                         ("uncertain", "invalid_response", 1, 11))
        self.assertEqual((cached["decision"], cached["error"], cached["calls"], cached["tokens"]),
                         ("uncertain", "invalid_response", 0, 0))

    async def test_deadline_and_provider_error_abstain_without_inventing_tokens(self):
        async def suspended(client, task, prompt, observation, calls):
            calls.append(dict(tokens=None))
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def failing(client, task, prompt, observation, calls):
            calls.append(dict(tokens=None))
            raise RuntimeError("private message")

        state = bench.Observation("save", stable_samples=1, target_state="expected")
        for reason, complete in (("timeout", suspended), ("provider_error", failing)):
            with self.subTest(reason=reason):
                cancelled = asyncio.Event()
                observer = partial(bench.observe, complete=complete, task=None, client=None, prompt="", timeout=0.01)
                rows = await bench.evaluate((bench.Case("pending", state, "wait"),), observer)
                self.assertEqual((rows[0]["decision"], rows[0]["error"], rows[0]["calls"]), ("uncertain", reason, 1))
                self.assertIsNone(rows[0]["tokens"])
                self.assertEqual(bench.summarize(rows)["false_stops"], 1)
                if reason == "timeout":
                    self.assertTrue(cancelled.is_set())

    async def test_percentiles_use_decision_elapsed_time(self):
        times = iter((0, .001, 0, .002, 0, .005))
        rows = await bench.evaluate(bench.CASES[:3], clock=lambda: next(times))
        scores = bench.summarize(rows)
        self.assertEqual((scores["p50_ms"], scores["p95_ms"]), (2, 4.7))
        self.assertIsNone(scores["model_p50_ms"])


if __name__ == "__main__":
    unittest.main()
