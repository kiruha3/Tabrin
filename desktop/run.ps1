param(
    [switch]$Demo,
    [switch]$Bench,
    [switch]$Stream,
    [switch]$Rendered,
    [switch]$Paint,
    [switch]$Pair,
    [switch]$Fast,
    [switch]$Server,
    [switch]$Dexter,
    [ValidateRange(1,65535)][int]$Port=8091,
    [int]$Friend,
    [string]$Python = ''
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$names = 'AGENT_BROWSER_PORT','AGENT_BROWSER_KEEP_COOKIES','TEMP','TMP','TMPDIR','PYTHONPATH','PYTHONUTF8','PYTHONDONTWRITEBYTECODE','PIP_CACHE_DIR','PLAYWRIGHT_BROWSERS_PATH','NODE_COMPILE_CACHE','TABRIN_DEXTER','NO_PROXY','LOCALAPPDATA','APPDATA','USERPROFILE'
$prior = @{}
foreach ($name in $names) { $prior[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
try {
    if (($Stream -and -not $Bench) -or ($Rendered -and -not $Stream)) {
        throw 'Use -Bench -Stream for Windows or -Bench -Stream -Rendered for Chromium.'
    }
    $lab = Join-Path $PWD '.tmp\desktop-lab-1216'
    $env:TEMP = [IO.Directory]::CreateDirectory((Join-Path $lab 'runtime')).FullName
    $env:TMP = $env:TEMP
    $env:TMPDIR = $env:TEMP
    $env:NODE_COMPILE_CACHE = Join-Path $lab 'node-compile-cache'
    $env:PIP_CACHE_DIR = Join-Path $lab 'pip-cache'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:PYTHONUTF8 = '1'
    $env:PYTHONPATH = Join-Path $lab 'deps'
    if (-not $Python) {
        $Python = (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe')
        if (-not (Test-Path -LiteralPath $Python)) { $Python = 'python' }
    }
    if (-not (Test-Path -LiteralPath "$env:PYTHONPATH\comtypes\__init__.py") -or
        -not (Test-Path -LiteralPath "$env:PYTHONPATH\mss\__init__.py") -or
        -not (Test-Path -LiteralPath "$env:PYTHONPATH\httpx\__init__.py")) {
        & $Python -B -m pip install --disable-pip-version-check --no-cache-dir --no-compile --only-binary=:all: --target $env:PYTHONPATH -r .\desktop\requirements.txt
        if ($LASTEXITCODE -ne 0) { throw 'Desktop dependencies could not be installed.' }
    }
    if (-not $env:PLAYWRIGHT_BROWSERS_PATH) {
        $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $env:LOCALAPPDATA 'ms-playwright'
    }
    if ($Bench) {
        $env:LOCALAPPDATA = $env:TEMP
        $env:APPDATA = $env:TEMP
        $env:USERPROFILE = $env:TEMP
        $env:PYTHONPATH = "$(Join-Path $PWD '.tmp\dexter\client');$env:PYTHONPATH"
        $tasks = @('single','batch','slider','path')
        if ($Dexter) { $tasks = @('dexter','slider','path') }
        if ($Stream) { $tasks = @('stream') }
        $options = @('--pause','2')
        if ($Rendered) {
            $env:NO_PROXY = "127.0.0.1,localhost,$env:NO_PROXY"
            $options = @('--rendered')
        }
        & $Python -B -m desktop.bench --port $Port --video @options --tasks @tasks
        if ($LASTEXITCODE -ne 0) { throw 'Mouse check stopped.' }
        return
    }
    if ($Server) {
        $env:TABRIN_DEXTER = '0'
        if ($Dexter) {
            $client = Join-Path $PWD '.tmp\dexter\client'
            if (-not (Test-Path -LiteralPath "$client\vla_client")) { throw 'Run desktop\dexter.ps1 -Install first.' }
            $env:PYTHONPATH = "$client;$env:PYTHONPATH"
            $env:NO_PROXY = "127.0.0.1,localhost,$env:NO_PROXY"
            $env:TABRIN_DEXTER = '1'
        }
        $env:AGENT_BROWSER_PORT=[string]$Port
        $env:AGENT_BROWSER_KEEP_COOKIES='1'
        & $Python -B -m desktop.server --port $Port
        if ($LASTEXITCODE -ne 0) { throw 'Tabrin stopped.' }
        return
    }
    $options = @()
    if ($Fast) { $options += '--fast' }
    if ($Demo) { $options += '--demo' }
    if ($Paint) { $options += '--paint' }
    if ($Pair) { $options += '--pair' }
    if ($Friend) { $options += @('--friend', $Friend) }
    & $Python -B .\desktop\demo.py @options
    if ($LASTEXITCODE -ne 0) { throw 'Desktop check stopped.' }
} finally {
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $prior[$name], 'Process') }
    Pop-Location
}
