import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NO_LOGIN = "В изолированном CODEX_HOME нет входа ChatGPT"
UNVERIFIED = "Вход ChatGPT есть, изоляция инструментов планировщика не подтверждена"
UNSUPPORTED = "CLI не поддерживает требуемый протокол app-server"
FAILED = "Ошибка запуска или ответа Codex app-server"
VERIFY = """
$ErrorActionPreference = 'Stop'
$signature = Get-AuthenticodeSignature -LiteralPath $env:TABRIN_CODEX_EXE
if ($signature.Status -ne 'Valid') { exit 1 }
$name = $signature.SignerCertificate.GetNameInfo([System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false)
if ($name -ne 'OpenAI OpCo, LLC') { exit 1 }
exit 0
"""


def _environment(home, temp):
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "COMSPEC") if key in os.environ}
    env.update(dict.fromkeys(("CODEX_HOME", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA",
                              "XDG_CONFIG_HOME", "XDG_DATA_HOME"), str(home)))
    env.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR", "XDG_CACHE_HOME"), str(temp)))
    env.update(PATH=str(Path(env["SystemRoot"]) / "System32"), RUST_LOG="off")
    return env


async def _drain_and_wait(proc):
    try:
        while await proc.stdout.read(65536):
            pass
    except (BrokenPipeError, ConnectionResetError):
        pass
    await proc.wait()


async def _close(proc):
    proc.stdin.close()
    try:
        await asyncio.wait_for(_drain_and_wait(proc), 1)
    except TimeoutError:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await asyncio.wait_for(_drain_and_wait(proc), 3)
    try:
        await proc.stdin.wait_closed()
    except (BrokenPipeError, ConnectionResetError):
        pass


@asynccontextmanager
async def _process(command, cwd, env):
    proc = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW, limit=1024 * 1024
    )
    try:
        yield proc
    finally:
        cleanup = asyncio.create_task(_close(proc))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise


async def _trusted(exe, cwd, env):
    powershell = Path(env["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [powershell, "-NoProfile", "-NonInteractive", "-NoLogo", "-Command", VERIFY]
    async with _process(command, cwd, dict(env, TABRIN_CODEX_EXE=str(exe))) as proc:
        await proc.communicate()
        return proc.returncode == 0


async def _supports_stdio(exe, cwd, env):
    async with _process([exe, "app-server", "--help"], cwd, env) as proc:
        output, _ = await proc.communicate()
        flags = (b"--stdio", b"--forced-login-method", b"chatgpt", b"--log-dir")
        return proc.returncode == 0 and all(flag in output for flag in flags)


async def _send(proc, message):
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    await proc.stdin.drain()


async def _request(proc, number, method, params):
    await _send(proc, dict(id=number, method=method, params=params))
    for _ in range(32):
        message = json.loads(await proc.stdout.readline())
        if not isinstance(message, dict):
            raise ValueError()
        if "id" not in message and isinstance(message.get("method"), str):
            continue
        if message.get("id") != number or "method" in message or "error" in message:
            raise ValueError()
        result = message.get("result")
        if not isinstance(result, dict):
            raise ValueError()
        return result
    raise ValueError()


async def _status(proc, home):
    info = dict(name="tabrin_probe", title="Tabrin", version="1.0.0")
    hello = await _request(proc, 1, "initialize", dict(clientInfo=info))
    if "codexHome" in hello and Path(hello["codexHome"]).resolve() != home:
        raise ValueError()
    await _send(proc, dict(method="initialized"))
    result = await _request(proc, 2, "account/read", dict(refreshToken=False))
    account = result["account"]
    if account is None:
        return NO_LOGIN
    if isinstance(account, dict) and account.get("type") == "chatgpt":
        return UNVERIFIED
    return "Изолированный CLI не подтвердил режим ChatGPT"


async def _check(exe, home, temp):
    env = _environment(home, temp)
    cwd = home / "empty"
    cwd.mkdir()
    if not await _trusted(exe, cwd, env):
        return "Не подтверждена подпись OpenAI для codex.exe"
    if not await _supports_stdio(exe, cwd, env):
        return UNSUPPORTED
    command = [
        exe, "app-server", "--stdio", "--forced-login-method", "chatgpt", "--log-dir", str(home / "logs"),
        "-c", 'cli_auth_credentials_store="file"', "-c", 'sandbox_mode="read-only"',
        "-c", 'approval_policy="never"', "-c", "analytics.enabled=false"
    ]
    async with _process(command, cwd, env) as proc:
        return await _status(proc, home)


async def _probe():
    if os.name != "nt":
        return "Проверка поддерживается только в Windows"
    found = shutil.which("codex.exe")
    if not found:
        return "Не найден codex.exe"
    exe = Path(found).resolve(strict=True)
    if exe.name.lower() != "codex.exe" or not exe.is_file() or exe.drive.startswith("\\"):
        return "Недопустимый путь к codex.exe"
    temp = ROOT / ".tmp/skydrive-coordination/brain-providers"
    base = ROOT / ".tmp/skydrive-coordination/brain-providers-home"
    if ROOT.drive.upper() != "E:" or temp.resolve() != temp or base.resolve() != base:
        return "Недоступен отдельный каталог на E:"
    temp.mkdir(parents=True, exist_ok=True)
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as directory:
        return await _check(exe, Path(directory), temp)


async def probe(timeout=20):
    try:
        async with asyncio.timeout(timeout):
            reason = await _probe()
    except TimeoutError:
        reason = "Превышено время проверки Codex CLI"
    except (OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError):
        reason = FAILED
    return dict(available=False, reason=reason)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe()), ensure_ascii=False))
