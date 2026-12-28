import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from . import sky_codex as codex


def process(*replies, code=0, output=b""):
    proc = Mock()
    proc.returncode = code
    proc.stdin.drain = AsyncMock()
    proc.stdin.wait_closed = AsyncMock()
    proc.stdout.read = AsyncMock(return_value=b"")
    proc.stdout.readline = AsyncMock(side_effect=[json.dumps(reply).encode() + b"\n" for reply in replies] + [b""])
    proc.communicate = AsyncMock(return_value=(output, None))
    proc.wait = AsyncMock(return_value=code)
    return proc


class CodexProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = codex.ROOT / ".tmp/skydrive-coordination/brain-providers-home/synthetic"
        self.temp = codex.ROOT / ".tmp/skydrive-coordination/brain-providers"
        self.exe = self.home / "codex.exe"
        self.spawn = self.enterContext(patch.object(asyncio, "create_subprocess_exec", new_callable=AsyncMock))

    async def test_only_initialization_and_nonrefreshing_status(self):
        proc = process(
            dict(id=1, result=dict(codexHome=str(self.home))),
            dict(method="account/updated", params=dict(authMode=None)),
            dict(id=2, result=dict(account=None, requiresOpenaiAuth=True))
        )
        self.assertEqual(await codex._status(proc, self.home), codex.NO_LOGIN)
        sent = [json.loads(call.args[0]) for call in proc.stdin.write.call_args_list]
        self.assertEqual([msg["method"] for msg in sent], ["initialize", "initialized", "account/read"])
        self.assertEqual(sent[-1], dict(id=2, method="account/read", params=dict(refreshToken=False)))

    @unittest.skipUnless(os.name == "nt" and codex.ROOT.drive.upper() == "E:", "Windows on E:")
    async def test_missing_login_does_not_fall_back_to_paid_api(self):
        app = process(dict(id=1, result=dict(codexHome=str(self.home))), dict(id=2, result=dict(account=None)))
        self.spawn.side_effect = [process(), process(output=b"--stdio --forced-login-method chatgpt --log-dir"), app]
        keys = dict.fromkeys(("DREAM_API_KEY", "DREAMAGENT_API_KEY", "OPENAI_API_KEY"), "synthetic-secret")
        with (
            patch.dict(os.environ, keys),
            patch.object(codex.shutil, "which", return_value=str(self.exe)),
            patch.object(Path, "resolve", autospec=True, side_effect=lambda path, **kwargs: path),
            patch.object(Path, "is_file", return_value=True),
            patch.object(Path, "mkdir"),
            patch.object(codex.tempfile, "TemporaryDirectory") as directory,
            patch("httpx.AsyncClient.send", side_effect=AssertionError("unexpected async API call")) as send_async,
            patch("httpx.Client.send", side_effect=AssertionError("unexpected API call")) as send,
            patch("socket.socket.connect", side_effect=AssertionError("unexpected connection")) as connect
        ):
            directory.return_value.__enter__.return_value = str(self.home)
            report = await codex.probe()
        self.assertEqual(report, dict(available=False, reason=codex.NO_LOGIN))
        self.assertEqual(self.spawn.await_count, 3)
        for call in self.spawn.await_args_list:
            self.assertTrue(keys.keys().isdisjoint(call.kwargs["env"]))
            self.assertNotIn("synthetic-secret", str(call))
        methods = [json.loads(call.args[0])["method"] for call in app.stdin.write.call_args_list]
        self.assertEqual(methods, ["initialize", "initialized", "account/read"])
        send_async.assert_not_called()
        send.assert_not_called()
        connect.assert_not_called()

    async def test_wrong_home_stops_before_reading_status(self):
        proc = process(dict(id=1, result=dict(codexHome=str(self.home.parent))))
        with self.assertRaises(ValueError):
            await codex._status(proc, self.home)
        self.assertEqual(proc.stdin.write.call_count, 1)

    async def test_login_alone_never_enables_planning(self):
        for kind in ("chatgpt", "apiKey"):
            proc = process(dict(id=1, result={}), dict(id=2, result=dict(account=dict(type=kind, email="private"))))
            with patch.object(codex, "_probe", return_value=await codex._status(proc, self.home)):
                report = await codex.probe()
            self.assertFalse(report["available"])
            self.assertNotIn("private", str(report))
            self.assertNotEqual(report["reason"], codex.NO_LOGIN)

    async def test_expired_session_and_subscription_limit_fail_closed(self):
        for failure in ("session expired", "subscription usage limit reached"):
            proc = process(
                dict(id=1, result=dict(codexHome=str(self.home))),
                dict(id=2, error=dict(code=-32000, message=failure, data=dict(detail="private")))
            )
            self.spawn.side_effect = [process(), process(output=b"--stdio --forced-login-method chatgpt --log-dir"), proc]

            async def isolated():
                return await codex._check(self.exe, self.home, self.temp)

            with patch.object(codex, "_probe", side_effect=isolated), patch.object(Path, "mkdir"):
                self.assertEqual(await codex.probe(), dict(available=False, reason=codex.FAILED))
            sent = [json.loads(call.args[0])["method"] for call in proc.stdin.write.call_args_list]
            self.assertEqual(sent, ["initialize", "initialized", "account/read"])
            proc.stdin.wait_closed.assert_awaited_once()

    async def test_malformed_rpc_exit_and_errors_are_redacted(self):
        for reply in (
            None, dict(id=2, result={}), dict(id=1, error=dict(message="private")),
            dict(id=1, method="account/login/start"), dict(id=1, result="private")
        ):
            proc = process(reply)
            with self.assertRaises(ValueError):
                await codex._status(proc, self.home)
        for error in (OSError("private"), RuntimeError("private"), ValueError("private")):
            with patch.object(codex, "_probe", side_effect=error):
                self.assertEqual(await codex.probe(), dict(available=False, reason=codex.FAILED))

    async def test_clean_environment_and_isolated_stdio(self):
        verify, help_proc = process(), process(output=b"--stdio --forced-login-method chatgpt --log-dir")
        app = process(dict(id=1, result={}), dict(id=2, result=dict(account=None)))
        self.spawn.side_effect = [verify, help_proc, app]
        with patch.dict(os.environ, {"OPENAI_API_KEY": "private", "CODEX_HOME": "private", "CODEX_THREAD_ID": "private"}):
            with patch.object(Path, "mkdir"):
                reason = await codex._check(self.exe, self.home, self.temp)
        self.assertEqual(reason, codex.NO_LOGIN)
        self.assertEqual(self.spawn.await_count, 3)
        check, help_call, run = self.spawn.await_args_list
        self.assertIn("Get-AuthenticodeSignature", check.args[-1])
        self.assertIn("OpenAI OpCo, LLC", check.args[-1])
        self.assertEqual(help_call.args[1:], ("app-server", "--help"))
        self.assertEqual(run.args[:5], (self.exe, "app-server", "--stdio", "--forced-login-method", "chatgpt"))
        self.assertIn('cli_auth_credentials_store="file"', run.args)
        for call in self.spawn.await_args_list:
            env = call.kwargs["env"]
            self.assertNotIn("private", str(env))
            self.assertEqual(env["CODEX_HOME"], str(self.home))
            self.assertEqual(env["TEMP"], str(self.temp))
            self.assertFalse(self.home.is_relative_to(self.temp))
            self.assertEqual(call.kwargs["cwd"], self.home / "empty")
            self.assertEqual(call.kwargs["stderr"], asyncio.subprocess.DEVNULL)
        for proc in (verify, help_proc, app):
            proc.stdin.close.assert_called_once()
            proc.stdin.wait_closed.assert_awaited_once()
            proc.stdout.read.assert_awaited()
            proc.wait.assert_awaited_once()
            proc.kill.assert_not_called()

    async def test_no_cli_invalid_signature_and_unsupported_version(self):
        with patch.object(codex.shutil, "which", return_value=None):
            report = await codex.probe()
        self.assertFalse(report["available"])
        self.assertIn("codex.exe", report["reason"])
        self.spawn.assert_not_awaited()
        with patch.object(Path, "mkdir"):
            self.spawn.side_effect = [process(code=1)]
            self.assertIn("подпись", await codex._check(self.exe, self.home, self.temp))
            self.assertEqual(self.spawn.await_count, 1)
            self.spawn.side_effect = [process(), process(output=b"--stdio")]
            self.assertEqual(await codex._check(self.exe, self.home, self.temp), codex.UNSUPPORTED)
            self.assertEqual(self.spawn.await_count, 3)

    async def test_cancellation_during_shutdown_still_drains_output(self):
        proc = process()
        self.spawn.return_value = proc
        started = asyncio.Event()
        release = asyncio.Event()

        async def read(size):
            started.set()
            await release.wait()
            return b""

        async def finish():
            async with codex._process([self.exe], self.home, {}):
                return

        proc.stdout.read.side_effect = read
        closing = asyncio.create_task(finish())
        await asyncio.wait_for(started.wait(), 1)
        closing.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        proc.wait.assert_awaited_once()
        proc.stdin.wait_closed.assert_awaited_once()

    async def test_timeout_and_cancellation_stop_only_owned_process(self):
        for cancel in (False, True):
            proc = process(code=None)
            proc.wait.side_effect = [TimeoutError(), 1]
            self.spawn.return_value = proc
            started = asyncio.Event()

            async def waiting():
                async with codex._process([self.exe], self.home, {}):
                    started.set()
                    await asyncio.Event().wait()

            with patch.object(codex, "_probe", side_effect=waiting):
                job = asyncio.create_task(codex.probe(timeout=2 if cancel else .05))
                await asyncio.wait_for(started.wait(), 1)
                if cancel:
                    job.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await job
                else:
                    report = await asyncio.wait_for(job, 1)
                    self.assertFalse(report["available"])
                    self.assertIn("время", report["reason"])
            proc.stdin.close.assert_called_once()
            proc.kill.assert_called_once()
            self.assertEqual(proc.wait.await_count, 2)


@unittest.skipUnless(os.name == "nt" and codex.ROOT.drive.upper() == "E:", "Windows on E:")
class WindowsPipeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = codex.ROOT / ".tmp/skydrive-coordination/brain-providers"
        self.temp.mkdir(parents=True, exist_ok=True)
        self.env = codex._environment(codex.ROOT / ".tmp/skydrive-coordination/brain-providers-home", self.temp)

    def child(self, code):
        command = [sys.executable, "-I", "-B", "-S", "-c", code]
        return codex._process(command, self.temp, self.env)

    async def test_invalid_or_oversized_response_with_buffered_output(self):
        for prefix in (b"not-json\n", b""):
            code = f"import sys; sys.stdin.readline(); sys.stdout.buffer.write({prefix!r} + b'x' * 4000000)"
            with self.assertRaises(ValueError):
                async with self.child(code) as proc:
                    await codex._status(proc, self.temp)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(proc.stdin.is_closing())
            self.assertTrue(proc.stdout.at_eof())

    async def test_large_valid_initialize_result(self):
        code = (
            "import json,sys; sys.stdin.readline(); "
            "print(json.dumps(dict(id=1,result=dict(data='x'*130000))),flush=True); "
            "sys.stdin.readline(); sys.stdin.readline(); "
            "print(json.dumps(dict(id=2,result=dict(account=None))),flush=True)"
        )
        async with self.child(code) as proc:
            self.assertEqual(await codex._status(proc, self.temp), codex.NO_LOGIN)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(proc.stdout.at_eof())

    async def test_cancel_stalled_reader_closes_both_pipes(self):
        ready = asyncio.Event()
        child = []

        async def run():
            async with self.child("import time; print('ready',flush=True); time.sleep(30)") as proc:
                child.append(proc)
                await proc.stdout.readline()
                ready.set()
                await proc.stdout.readline()

        task = asyncio.create_task(run())
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 6)
        self.assertIsNotNone(child[0].returncode)
        self.assertTrue(child[0].stdin.is_closing())
        self.assertTrue(child[0].stdout.at_eof())
