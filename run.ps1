param(
    [string]$Python = 'python',
    [ValidateRange(1, 65535)][int]$Port = 8091,
    [string]$Origins = '',
    [switch]$Visible
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $runtime = New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot '.tmp')
    $env:TEMP = $runtime.FullName
    $env:TMP = $runtime.FullName
    $env:TMPDIR = $runtime.FullName
    $env:PYTHONUTF8 = '1'
    $env:AGENT_BROWSER_PORT = [string]$Port
    $env:AGENT_BROWSER_ORIGINS = $Origins
    $env:AGENT_BROWSER_HEADED = if ($Visible) { '1' } else { '0' }
    & $Python -B -m uvicorn app:app --host 127.0.0.1 --port $Port
    if ($LASTEXITCODE -ne 0) { throw "Сервер завершился с кодом $LASTEXITCODE" }
} finally {
    Pop-Location
}
