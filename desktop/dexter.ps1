param(
    [switch]$Install,
    [switch]$Fast,
    [string]$Python = ''
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
$base = Join-Path $PWD '.tmp\dexter'
$runtime = Join-Path $base 'runtime'
$server = Join-Path $base 'server-env'
$source = Join-Path $base 'dexter-0.1.2\src'
$values = @{
    TEMP=$runtime
    TMP=$runtime
    TMPDIR=$runtime
    UV_CACHE_DIR="$base\uv-cache"
    UV_PYTHON_INSTALL_DIR="$base\runtimes"
    UV_PROJECT_ENVIRONMENT=$server
    UV_TOOL_DIR="$base\tools"
    UV_NATIVE_TLS='true'
    UV_HTTP_TIMEOUT='240'
    UV_LINK_MODE='copy'
    UV_NO_CONFIG='1'
    HF_HOME="$base\hf"
    HF_HUB_CACHE="$base\hf\hub"
    HF_HUB_DISABLE_TELEMETRY='1'
    HF_HUB_DISABLE_XET='1'
    HF_HUB_DISABLE_SYMLINKS_WARNING='1'
    HF_HUB_DOWNLOAD_TIMEOUT='180'
    HF_HUB_OFFLINE='0'
    XDG_CACHE_HOME="$base\cache"
    TORCH_HOME="$base\torch"
    TORCHINDUCTOR_CACHE_DIR="$base\inductor"
    CUDA_CACHE_PATH="$base\cuda"
    PYTHONNOUSERSITE='1'
    PYTHONDONTWRITEBYTECODE='1'
    PYTHONUTF8='1'
    PYTHONPATH=''
}
$prior = @{}
foreach ($name in $values.Keys) { $prior[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
try {
    [void][IO.Directory]::CreateDirectory($runtime)
    foreach ($name in $values.Keys) { [Environment]::SetEnvironmentVariable($name, $values[$name], 'Process') }
    if ($Install) {
        if (-not $Python) { $Python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe' }
        $zip = Join-Path $base 'v0.1.2.zip'
        if (-not (Test-Path -LiteralPath $zip)) {
            Invoke-WebRequest -UseBasicParsing -Uri 'https://codeload.github.com/Steelman-Labs/dexter/zip/refs/tags/v0.1.2' -OutFile $zip
        }
        if ((Get-FileHash -LiteralPath $zip).Hash -ne '5f58e83f6beb437fd95aecab8d233da14b3e24a0e476d8e0c430b8a0626d6787') {
            throw 'Unexpected Dexter release checksum.'
        }
        if (-not (Test-Path -LiteralPath "$source\server\uv.lock")) {
            Expand-Archive -LiteralPath $zip -DestinationPath $base
        }
        uv sync --project "$source\server" --frozen --no-dev --python 3.13 --managed-python
        if ($LASTEXITCODE -ne 0) { throw 'Server installation failed.' }
        uv pip install --python $Python --target "$base\client" --no-deps "$source\interfaces" 'msgpack>=1,<2' 'websockets>=16,<17'
        if ($LASTEXITCODE -ne 0) { throw 'Client installation failed.' }
        & $Python -B -c "import numpy, cv2, httpx, PIL"
        if ($LASTEXITCODE -ne 0) {
            uv pip install --python $Python --target "$base\client" 'numpy>=2,<3' 'opencv-python-headless>=4.10,<6' 'httpx>=0.27,<1' 'pillow>=10'
            if ($LASTEXITCODE -ne 0) { throw 'Image dependencies failed.' }
        }
        $revision = '145b45ae6225c1623f0da38c93705b7cb0a6a4c6'
        $model = Join-Path $env:HF_HUB_CACHE 'models--SteelmanLabs--Dexter-1-0.8B'
        $weights = Join-Path $model "snapshots\$revision\pretrained_model\model.safetensors"
        if (-not (Test-Path -LiteralPath $weights)) {
            & "$server\Scripts\python.exe" -B -c "from huggingface_hub import snapshot_download; snapshot_download('SteelmanLabs/Dexter-1-0.8B',revision='$revision')"
            if ($LASTEXITCODE -ne 0) { throw 'Model download failed.' }
        }
        if ((Get-FileHash -LiteralPath $weights).Hash -ne '55ba0e092d13f1369c4c2966d5d9c35be05011b38d0451a3bd19b5839fa13639') {
            throw 'Unexpected Dexter model checksum.'
        }
        [void][IO.Directory]::CreateDirectory("$model\refs")
        [IO.File]::WriteAllText("$model\refs\main", $revision)
        return
    }
    $env:HF_HUB_OFFLINE = '1'
    if ($Fast) {
        & "$server\Scripts\python.exe" -B -m desktop.dexter_cuda
    } else {
        & "$server\Scripts\python.exe" -B -m dexter_server.server serve --host 127.0.0.1 --port 8765 --device cuda:0
    }
    if ($LASTEXITCODE -ne 0) { throw 'Dexter server stopped.' }
} finally {
    foreach ($name in $prior.Keys) { [Environment]::SetEnvironmentVariable($name, $prior[$name], 'Process') }
    Pop-Location
}
