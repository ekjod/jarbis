# Starts Jarbis on Windows and keeps it running (the Mac uses start.sh). Run by the Startup-folder shortcut.
# Exit code 75 = restart to load an update; any other error = start again after 15 seconds.
param([switch]$NoOpen)
Set-Location $PSScriptRoot
$env:PYTHONUTF8 = "1"
$env:PATH = "$HOME\.local\bin;$env:APPDATA\npm;$env:PATH"
New-Item -ItemType Directory -Force data\logs | Out-Null
$Log = Join-Path $PSScriptRoot "data\logs\jarbis.log"
$Port = 8000
$m = Select-String -Path config.yaml -Pattern '^\s+port:\s*(\d+)' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($m) { $Port = [int]$m.Matches[0].Groups[1].Value }
try {
  Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/healthz" | Out-Null
  if (-not $NoOpen) { Start-Process "http://127.0.0.1:$Port" }
  exit 0                                                     # already running
} catch {}
if (-not $NoOpen) { Start-Job -ScriptBlock { param($p) Start-Sleep 4; Start-Process "http://127.0.0.1:$p" } -ArgumentList $Port | Out-Null }
$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$Uv = Join-Path $PSScriptRoot ".tools\bin\uv.exe"
while ($true) {
  if (Test-Path "data\update-deps") {                        # packages an update needed, installed while stopped
    & $Uv pip install --python $Py -q -r requirements.txt *>> $Log
    Remove-Item "data\update-deps" -ErrorAction SilentlyContinue
  }
  & $Py -m app.cli serve *>> $Log
  $code = $LASTEXITCODE
  if ($code -eq 0) { exit 0 }
  $when = Get-Date -Format "yyyy-MM-dd HH:mm"
  if ($code -eq 75) { Add-Content "data\logs\restarts.log" "$when  restarting to load an update"; Start-Sleep 3; continue }
  Add-Content "data\logs\restarts.log" "$when  the dashboard stopped (code $code); starting it again in 15 seconds"
  Start-Sleep 15
}
