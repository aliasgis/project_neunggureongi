param([string]$PythonPath = "")
$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$buildRoot = Join-Path $PSScriptRoot "build"
$staging = Join-Path $buildRoot "staging"
$wheelhouse = Join-Path $buildRoot "wheelhouse"
$runtime = Join-Path $buildRoot "runtime"
$pythonEmbed = Join-Path $buildRoot "python-3.11.9-embed-amd64.zip"
$pythonCandidates = @(
    $PythonPath,
    (Join-Path $projectRoot "runtime\python.exe"),
    (Join-Path $projectRoot "venv\Scripts\python.exe")
) + @(Get-Process python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Path -Unique)
$python = $pythonCandidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1

if (-not $python) { throw "Python 3.11 build interpreter not found. Pass -PythonPath explicitly." }
New-Item -ItemType Directory -Path $buildRoot,$staging,$wheelhouse -Force | Out-Null

$files = @(
    "app.py", "admin_auth.py", "console_banner.py", "coordinate_transform.py",
    "i18n_auth.py", "postgis_connections.py", "raster_layers.py", "sld_styles.py",
    "vector_layers.py", "config.json", "requirements.txt", "docker-compose.yml",
    "make_samples.py", "manage_admin.py", "reset_admin_gui.py", "reset_admin_launcher.py",
    "reset_admin_password.bat", "RESET_ADMIN_V2.cmd", "run_server.bat",
    "run-sever.bat", "start_server.ps1", "stop_server.bat", "stop_server.ps1",
    "start_postgis.bat", "stop_postgis.bat", "load_shp_to_postgis.bat",
    "Project_Neunggureongi_서버_매뉴얼.docx"
)
foreach ($file in $files) { Copy-Item -LiteralPath (Join-Path $projectRoot $file) -Destination $staging -Force }
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "baseline_layers.csv") -Destination (Join-Path $staging "layers.csv") -Force
Copy-Item -LiteralPath (Join-Path $projectRoot "wps") -Destination $staging -Recurse -Force
Copy-Item -LiteralPath (Join-Path $projectRoot "db") -Destination $staging -Recurse -Force

$dataTarget = Join-Path $staging "data"
New-Item -ItemType Directory -Path $dataTarget -Force | Out-Null
Get-ChildItem -LiteralPath (Join-Path $projectRoot "data") -File | Where-Object {
    $_.Name -like "sample_*" -or $_.Name -like "*CHANGE*"
} | Copy-Item -Destination $dataTarget -Force
Copy-Item -LiteralPath (Join-Path $projectRoot "data\styles") -Destination $dataTarget -Recurse -Force
New-Item -ItemType Directory -Path (Join-Path $staging "results") -Force | Out-Null
Set-Content -LiteralPath (Join-Path $staging "results\.gitkeep") -Value "" -Encoding ascii

if (-not (Test-Path -LiteralPath $pythonEmbed)) {
    Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip" -OutFile $pythonEmbed
}

& $python -m pip download --disable-pip-version-check --only-binary=:all: `
    --platform win_amd64 --python-version 311 --implementation cp `
    --dest $wheelhouse --requirement (Join-Path $projectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Wheel download failed." }

if (Test-Path -LiteralPath $runtime) {
    $resolvedRuntime = (Resolve-Path -LiteralPath $runtime).Path
    if (-not $resolvedRuntime.StartsWith($buildRoot,[System.StringComparison]::OrdinalIgnoreCase)) { throw "Runtime path outside build root." }
    Remove-Item -LiteralPath $resolvedRuntime -Recurse -Force
}
New-Item -ItemType Directory -Path $runtime -Force | Out-Null
Expand-Archive -LiteralPath $pythonEmbed -DestinationPath $runtime -Force
$pth = Join-Path $runtime "python311._pth"
@("python311.zip", ".", "..", "Lib\site-packages", "import site") | Set-Content -LiteralPath $pth -Encoding ascii
$sitePackages = Join-Path $runtime "Lib\site-packages"
New-Item -ItemType Directory -Path $sitePackages -Force | Out-Null
& $python -m pip install --disable-pip-version-check --no-index --find-links $wheelhouse `
    --target $sitePackages --requirement (Join-Path $projectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Portable runtime package installation failed." }
& (Join-Path $runtime "python.exe") -c "import fastapi,uvicorn,rasterio,geopandas,scipy,sklearn,sqlalchemy,cryptography; print('portable runtime packages: OK')"
if ($LASTEXITCODE -ne 0) { throw "Portable runtime validation failed." }

$isccCandidates = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
)
$iscc = $isccCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 is not installed." }

Push-Location $PSScriptRoot
try { & $iscc "ProjectNeunggureongi.iss" } finally { Pop-Location }
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed." }
Get-Item (Join-Path $PSScriptRoot "output\Project-Neunggureongi-Setup-1.0.0-Offline-x64.exe")
