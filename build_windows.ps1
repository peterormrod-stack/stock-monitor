# Builds "installer-output\Stock Monitor Setup.exe" on Windows.
# Needs: Python 3.11+ (py launcher or python on PATH) and Inno Setup 6 (ISCC.exe).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = $null
foreach ($c in @("py -3.12", "py -3.13", "py -3.11", "python")) {
    try { $v = & cmd /c "$c --version" 2>$null; if ($LASTEXITCODE -eq 0 -and $v -match "Python 3\.(1[1-9])") { $py = $c; break } } catch {}
}
if (-not $py) { throw "Python 3.11+ not found" }
Write-Host "Using $py ($v)"

if (-not (Test-Path .venv-build)) { cmd /c "$py -m venv .venv-build" }
$vpy = ".\.venv-build\Scripts\python.exe"
& $vpy -m pip install --quiet --upgrade pip
& $vpy -m pip install --quiet -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

if (Test-Path "dist\Stock Monitor") { Remove-Item -Recurse -Force "dist\Stock Monitor" }
& $vpy -m PyInstaller --noconfirm --clean --onedir --windowed --name "Stock Monitor" --icon icon.ico `
    --add-data "daytrader.yaml;." --add-data "defaults.yaml;." --add-data "icon.ico;." `
    --hidden-import news --hidden-import journal --hidden-import settings_sync --hidden-import paths `
    --hidden-import ai --hidden-import funds --hidden-import extras `
    --collect-all curl_cffi --collect-data certifi --collect-data yfinance `
    daytrader.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
          "$env:ProgramFiles\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 (ISCC.exe) not found" }
$ver = (Select-String -Path daytrader.py -Pattern 'APP_VERSION = "([^"]+)"').Matches[0].Groups[1].Value
Write-Host "Version $ver"
& $iscc /Q "/DAppVersion=$ver" installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
Get-Item "installer-output\Stock Monitor Setup.exe" | Select-Object FullName, Length
