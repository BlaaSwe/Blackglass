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
function Get-LabPython {
    $venv = Join-Path $labPath '.venv/Scripts/python.exe'
    $python = Get-Command python -ErrorAction SilentlyContinue
    foreach ($candidate in @($venv, $python.Source)) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            & $candidate -c 'import importlib.util as u,importlib.metadata as m,sys; sys.exit(0 if sys.version_info >= (3,11) and all(u.find_spec(n) and m.version(n)==v for n,v in zip(sys.argv[1::2],sys.argv[2::2])) else 1)' numpy 2.3.5 pyarrow 26.0.1 tzdata 2023.3 optuna 4.1.0
            if ($LASTEXITCODE -eq 0) { return $candidate }
        }
    }
    if (!(Test-Path -LiteralPath $venv)) {
        if (!$python) { throw 'Install 64-bit Python 3.11 or newer and reopen Blackglass.' }
        & $python.Source -m venv (Join-Path $labPath '.venv')
        if ($LASTEXITCODE -ne 0) { throw 'A local Python environment could not be created. Check the installed Python version.' }
    }
    Write-Host 'Installing the analysis dependencies into .venv in this folder.'
    & $venv -m pip install -r (Join-Path $labPath 'requirements.txt') | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'Python dependency setup failed. Install the packages in requirements.txt and reopen Blackglass.' }
    return $venv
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
