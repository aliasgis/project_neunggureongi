$ErrorActionPreference = "SilentlyContinue"
$appRoot = Split-Path -Parent $PSScriptRoot
$startScript = Join-Path $appRoot "start_server.ps1"
Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $startScript) -WorkingDirectory $appRoot -WindowStyle Hidden

$portFile = Join-Path $appRoot "server.port"
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    Start-Sleep -Milliseconds 500
    if (-not (Test-Path -LiteralPath $portFile)) { continue }
    $port = (Get-Content -LiteralPath $portFile -Raw).Trim()
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$port/" -TimeoutSec 2
        if ($response.StatusCode -eq 200) {
            Start-Process "http://127.0.0.1:$port/admin/setup"
            exit 0
        }
    } catch {}
}
Start-Process (Join-Path $appRoot "install_runtime.log")
exit 1
