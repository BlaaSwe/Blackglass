param([ValidateRange(1,65535)][int]$Port = 8765, [switch]$NoBrowser, [switch]$Rebuild)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -eq 5) {
    # A launcher called by Python or PowerShell 7 can inherit incompatible module paths.
    $env:PSModulePath = "$PSHOME\Modules;$env:PSModulePath"
}
$labPath = $PSScriptRoot
$address = "http://127.0.0.1:$Port"
function Test-Lab {
    try { $health = Invoke-RestMethod "$address/api/health" -TimeoutSec 2 }
    catch { return $false }
    if ($health.service -ne 'btc-quant-lab') { return $false }
    if (-not $health.local_mcp.bridge -or
        [IO.Path]::GetFullPath($health.local_mcp.bridge) -ne (Join-Path $labPath 'mcp_server.py')) {
        throw "Another copy of Blackglass is using $address. Choose another port with .\open_lab.ps1 -Port 8766."
    }
    return $true
}
function Test-LabPython($candidate) {
    if (!$candidate -or !(Test-Path -LiteralPath $candidate)) { return $false }
    & $candidate -c 'import importlib.util as u,importlib.metadata as m,sys; sys.exit(0 if sys.version_info >= (3,11) and all(u.find_spec(n) and m.version(n)==v for n,v in zip(sys.argv[1::2],sys.argv[2::2])) else 1)' numpy 2.3.5 pyarrow 26.0.1 tzdata 2023.3 optuna 4.1.0
    return $LASTEXITCODE -eq 0
}
function Get-LabPython {
    $bundled = Join-Path $labPath 'runtime/python/python.exe'
    if (Test-Path -LiteralPath $bundled -PathType Leaf) {
        if (Test-LabPython $bundled) { return $bundled }
        throw 'The bundled Python runtime is incomplete. Extract the full Blackglass Windows ZIP again.'
    }
    $venv = Join-Path $labPath '.venv/Scripts/python.exe'
    if (Test-LabPython $venv) { return $venv }
    $uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue
    if ($uv) {
        Write-Host 'Preparing the Blackglass Python environment with uv.'
        $pythonPath = & $uv.Source run --project $labPath --locked --no-dev python -c 'import sys; print(sys.executable)'
        if ($LASTEXITCODE -eq 0 -and $pythonPath -and (Test-Path -LiteralPath $pythonPath)) { return $pythonPath }
    }
    $python = (Get-Command python -CommandType Application -ErrorAction SilentlyContinue).Source
    if (Test-LabPython $python) { return $python }
    if ($uv) {
        throw 'uv could not prepare Blackglass. Run uv sync --locked --no-dev in the Blackglass folder to diagnose setup.'
    }
    throw 'Install uv from https://docs.astral.sh/uv/getting-started/installation/ and reopen Blackglass.'
}
$build = Join-Path $labPath 'target/release/btc-quant-lab.exe'
if ($Rebuild -or (!(Test-Lab) -and !(Test-Path -LiteralPath $build))) {
        $cargo = Get-Command cargo -ErrorAction SilentlyContinue
        if (!$cargo) {
            $env:CARGO_HOME = Join-Path $env:LOCALAPPDATA 'btc-quant-lab/cargo'
            $env:RUSTUP_HOME = Join-Path $env:LOCALAPPDATA 'btc-quant-lab/rustup'
            $cargo = Get-Command (Join-Path $env:CARGO_HOME 'bin/cargo.exe')
        }
        & $cargo.Source test --locked --manifest-path (Join-Path $labPath 'Cargo.toml')
        if ($LASTEXITCODE -ne 0) { throw 'Rust tests failed.' }
        & $cargo.Source build --release --locked --manifest-path (Join-Path $labPath 'Cargo.toml')
        if ($LASTEXITCODE -ne 0) { throw 'Rust release build failed.' }
}
if ($Rebuild -and (Test-Lab)) {
    $connection = Get-NetTCPConnection -State Listen -LocalPort $Port -LocalAddress '127.0.0.1'
    $serverProcess = Get-Process -Id $connection.OwningProcess
    $expectedDir = [IO.Path]::GetFullPath((Join-Path $labPath 'bin'))
    if (!$serverProcess.Path -or [IO.Path]::GetDirectoryName($serverProcess.Path) -ne $expectedDir -or
        [IO.Path]::GetFileName($serverProcess.Path) -notmatch '^btc-quant-lab-[0-9A-F]{12}\.exe$') {
        throw "The service on port $Port was launched separately. Restart it with the new build."
    }
    Stop-Process -InputObject $serverProcess
    if (!$serverProcess.WaitForExit(5000)) {throw 'The previous server is still shutting down.'}
}
if (!(Test-Lab)) {
    $binDir = Join-Path $labPath 'bin'
    $null = [IO.Directory]::CreateDirectory($binDir)
    $digest = (Get-FileHash -LiteralPath $build).Hash.Substring(0,12)
    $exe = Join-Path $binDir "btc-quant-lab-$digest.exe"
    if (!(Test-Path -LiteralPath $exe)) { Copy-Item -LiteralPath $build -Destination $exe }
    $pythonPath = Get-LabPython
    if (!(Test-Path -LiteralPath (Join-Path $labPath 'data/market.parquet')) -and
        !(Test-Path -LiteralPath (Join-Path $labPath 'data/market.json'))) {
        & $pythonPath (Join-Path $labPath 'demo_data.py') | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'Demo data setup failed.' }
    }
    $running = Start-Process -FilePath $exe -ArgumentList @('--root',('"' + $labPath + '"'),'--port',$Port,'--python',('"' + $pythonPath + '"')) -WindowStyle Hidden -PassThru
    for ($i=0; $i -lt 30 -and !(Test-Lab); $i++) {
        if ($running.HasExited) { throw "Blackglass exited before it could open port $Port." }
        Start-Sleep -Milliseconds 200
    }
    if (!(Test-Lab)) { throw "Blackglass did not respond at $address." }
}
Write-Output $address
if (!$NoBrowser) { Start-Process $address }
