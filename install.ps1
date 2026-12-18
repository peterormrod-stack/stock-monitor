# Copies the built app into place, moves your data across, and makes shortcuts.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$appDir = Join-Path $env:LOCALAPPDATA "Programs\Stock Monitor"
$exe = Join-Path $appDir "Stock Monitor.exe"
$docs = [Environment]::GetFolderPath("MyDocuments")          # the real Documents, even if it's in OneDrive
$data = Join-Path $docs "Stock Monitor"

New-Item -ItemType Directory -Force -Path $appDir, $data | Out-Null
Copy-Item (Join-Path $here "dist\Stock Monitor.exe") $exe -Force
Copy-Item (Join-Path $here "icon.ico") (Join-Path $appDir "icon.ico") -Force

# Bring your existing settings, spreadsheets and history across (never overwrites what's already there)
$files = "Settings.xlsx", "Trades.xlsx", "daytrader.yaml", "positions.json", "closed_trades.json",
         "alerts.json", "news_seen.json", "daytrader.log"
foreach ($f in $files) {
    $src = Join-Path $here $f
    $dst = Join-Path $data $f
    if ((Test-Path $src) -and -not (Test-Path $dst)) {
        Copy-Item $src $dst
        Write-Host "  moved your $f to Documents\Stock Monitor"
    }
}

$shell = New-Object -ComObject WScript.Shell
$links = @(
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "Stock Monitor.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Programs")) "Stock Monitor.lnk")
)
foreach ($l in $links) {
    $s = $shell.CreateShortcut($l)
    $s.TargetPath = $exe
    $s.WorkingDirectory = $appDir
    $s.IconLocation = "$exe,0"
    $s.Description = "Stock Monitor - day-trading alerts, news and trade journal"
    $s.Save()
}
# If "Start with Windows" was on for the old version, point it at the app
$startup = Join-Path ([Environment]::GetFolderPath("Startup")) "Stock Monitor.lnk"
if (Test-Path $startup) {
    $s = $shell.CreateShortcut($startup); $s.TargetPath = $exe; $s.WorkingDirectory = $appDir; $s.Save()
}
