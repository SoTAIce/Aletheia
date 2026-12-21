# Build the desktop client (docs/desktop_client_plan.md). Run from anywhere:
#   powershell -NoProfile -ExecutionPolicy Bypass -File client/build.ps1           # bin/Aletheia.exe
#   powershell -NoProfile -ExecutionPolicy Bypass -File client/build.ps1 -Probe    # M0 self-test, prints the result
#   powershell -NoProfile -ExecutionPolicy Bypass -File client/build.ps1 -Probe -Live  # same, real backend, read only
#   (with $env:ALETHEIA_CLIENT_PROBE_SEND set, -Live also sends that message: a real model call)
param([switch]$Probe, [switch]$Live)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$wails = Join-Path (go env GOPATH) 'bin/wails3.exe'
if (-not (Test-Path $wails)) { throw 'wails3 not found; install: go install github.com/wailsapp/wails/v3/cmd/wails3@v3.1.0' }

function Invoke-Step([string]$name, [scriptblock]$step) {
    Write-Host "== $name"
    & $step
    if ($LASTEXITCODE -ne 0) { throw "$name failed ($LASTEXITCODE)" }
}

Push-Location frontend
try {
    if (-not (Test-Path node_modules)) { Invoke-Step 'npm ci' { npm ci } }
} finally { Pop-Location }
Invoke-Step 'bindings' { & $wails generate bindings -clean=true -ts -i }
Push-Location frontend
try { Invoke-Step 'frontend' { npm run build } } finally { Pop-Location }
Invoke-Step 'resources' {
    & $wails generate syso -arch amd64 -icon winres/icon.ico -manifest winres/wails.exe.manifest `
        -info winres/info.json -out wails_windows_amd64.syso
}
try {
    if ($Probe) {
        Invoke-Step 'go build (probe)' { go build -tags probe -trimpath -buildvcs=false -ldflags='-H windowsgui' -o bin/aletheia-probe.exe . }
    } else {
        Invoke-Step 'go build' { go build -tags production -trimpath -buildvcs=false -ldflags='-w -s -H windowsgui' -o bin/Aletheia.exe . }
    }
} finally {
    Remove-Item -Force -ErrorAction SilentlyContinue wails_windows_amd64.syso
}

if ($Probe) {
    $out = Join-Path ([IO.Path]::GetTempPath()) ("aletheia-probe-" + [guid]::NewGuid().ToString('N') + '.json')
    $env:ALETHEIA_CLIENT_PROBE = $out
    if ($Live) { $env:ALETHEIA_CLIENT_PROBE_LIVE = '1' }
    $process = Start-Process -FilePath bin/aletheia-probe.exe -PassThru
    $limit = if ($Live) { 660000 } else { 90000 }
    if (-not $process.WaitForExit($limit)) { $process.Kill(); throw 'probe did not finish in time' }
    Remove-Item Env:ALETHEIA_CLIENT_PROBE
    Remove-Item -ErrorAction SilentlyContinue Env:ALETHEIA_CLIENT_PROBE_LIVE
    Get-Content -Raw -Encoding UTF8 $out
    Remove-Item -Force $out
    Remove-Item -Force bin/aletheia-probe.exe
}
