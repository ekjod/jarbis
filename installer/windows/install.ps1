# Installs (or updates) Jarbis on this Windows PC. Run by "Install Jarbis.cmd"; nothing to type. (8 Dec 2026)
#   1. copies Jarbis to %USERPROFILE%\Jarbis (an update keeps your profile, data, passwords and settings there)
#   2. gets Python 3.12 and Jarbis's packages, inside Jarbis\.tools only (with uv, a free Python manager)
#   3. makes your settings file and database
#   4. starts Jarbis whenever you sign in to Windows (a hidden window in your Startup folder; never as admin)
#   5. adds "Jarbis" to the Start menu and the desktop, and opens the Setup page
# For trying it out: JARBIS_HOME, JARBIS_PORT, JARBIS_NO_AUTOSTART=1, JARBIS_NO_OPEN=1 (environment variables).
$ErrorActionPreference = "Continue"     # Windows PowerShell 5.1 would stop on any progress line a tool prints
$ProgressPreference = "SilentlyContinue"
$Src = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)   # ...\jarbis (this file: jarbis\installer\windows)
if ($env:JARBIS_HOME) { $Dest = $env:JARBIS_HOME } else { $Dest = Join-Path $HOME "Jarbis" }
$Tools = Join-Path $Dest ".tools"
$Log = Join-Path $env:TEMP "jarbis-install.log"
function Say($t) { Write-Host "> $t" }
function Fail($t) { Write-Host "X $t" -ForegroundColor Red; exit 1 }

if (-not (Test-Path (Join-Path $Src "app\main.py"))) { Fail "The Jarbis files aren't next to the installer. Unzip the download first (right-click > Extract All)." }
$Update = Test-Path (Join-Path $Dest "config.yaml")
if ($Update) { Say "Updating Jarbis in $Dest" } else { Say "Installing Jarbis in $Dest" }
New-Item -ItemType Directory -Force $Dest | Out-Null

# ---- 1. copy (never over your profile, data, passwords, settings or the Python setup) ----------------------------
$OldReq = ""
if (Test-Path (Join-Path $Dest "requirements.txt")) { $OldReq = (Get-FileHash (Join-Path $Dest "requirements.txt")).Hash }
if ((Resolve-Path $Src).Path -ne (Resolve-Path $Dest).Path) {
  robocopy $Src $Dest /MIR /XD profile data secrets .venv .tools backups /XF config.yaml /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { Fail "Couldn't copy the Jarbis files (robocopy $LASTEXITCODE)." }
}
Set-Location $Dest
foreach ($d in "data\logs", "data\cvs", "profile", "secrets") { New-Item -ItemType Directory -Force $d | Out-Null }
foreach ($d in "app", "chrome-extension", "cv_builder", "installer", "tools") {      # downloaded files: trusted now
  if (Test-Path $d) { Get-ChildItem -Recurse -File $d | Unblock-File -ErrorAction SilentlyContinue }
}
Get-ChildItem -File *.ps1 | Unblock-File -ErrorAction SilentlyContinue
$NewReq = (Get-FileHash requirements.txt).Hash

# ---- 2. Python and packages ------------------------------------------------------------------------------------------
$env:UV_PYTHON_INSTALL_DIR = Join-Path $Tools "python"
$env:UV_CACHE_DIR = Join-Path $Tools "cache"
$Uv = Join-Path $Tools "bin\uv.exe"
if (-not (Test-Path $Uv)) {
  Say "Getting uv (a free Python manager), into $Tools only"
  New-Item -ItemType Directory -Force (Join-Path $Tools "bin") | Out-Null
  $env:UV_UNMANAGED_INSTALL = Join-Path $Tools "bin"
  $env:UV_NO_MODIFY_PATH = "1"; $env:INSTALLER_NO_MODIFY_PATH = "1"
  try { Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression *>> $Log }
  catch { Fail "Couldn't download uv. Check the internet connection and try again (details: $Log)." }
  if (-not (Test-Path $Uv)) { Fail "uv didn't install (details: $Log)." }
}
$Py = Join-Path $Dest ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
  Say "Getting Python 3.12 (a minute or two the first time)"
  & $Uv venv --python 3.12 .venv *>> $Log
  if ($LASTEXITCODE -ne 0) { Fail "Couldn't set up Python (details: $Log)." }
}
$Port = 8000
if (Test-Path config.yaml) {
  $m = Select-String -Path config.yaml -Pattern '^\s+port:\s*(\d+)' | Select-Object -First 1
  if ($m) { $Port = [int]$m.Matches[0].Groups[1].Value }
}
if ($env:JARBIS_PORT) { $Port = [int]$env:JARBIS_PORT }
$Running = $false
try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/healthz" | Out-Null; $Running = $true } catch {}
if ($Update -and $Running -and $OldReq -ne $NewReq) {
  New-Item -ItemType File -Force "data\update-deps" | Out-Null     # installed when Jarbis restarts (files in use now)
  Say "New packages will be installed when Jarbis restarts"
} elseif (-not $Running -or $OldReq -ne $NewReq) {
  Say "Installing Jarbis's packages"
  & $Uv pip install --python $Py -q -r requirements.txt *>> $Log
  if ($LASTEXITCODE -ne 0) { Fail "Couldn't install the packages (details: $Log)." }
}

# ---- 3. settings and database ------------------------------------------------------------------------------------------
if (-not (Test-Path config.yaml)) { Copy-Item installer\config.example.yaml config.yaml; Say "Made your settings file" }
$env:PYTHONUTF8 = "1"
if ($env:JARBIS_PORT) { & $Py -c "from app.config_edit import set_value; set_value('config.yaml', 'server.port', '$Port')" }
& $Py -m app.cli migrate *>> $Log
if ($LASTEXITCODE -ne 0) { Fail "Couldn't make the database (details: $Log)." }
$Chrome = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe", "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
            "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Chrome) { Write-Host "! Google Chrome isn't installed. Jarbis fills job forms in Chrome: get it from google.com/chrome." }

# ---- 4. start at sign-in, and now ---------------------------------------------------------------------------------------
$Shell = New-Object -ComObject WScript.Shell
$StartArgs = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Dest\start.ps1`" -NoOpen"
if (-not $env:JARBIS_NO_AUTOSTART) {
  $Lnk = Join-Path ([Environment]::GetFolderPath("Startup")) "Jarbis.lnk"
  $s = $Shell.CreateShortcut($Lnk); $s.TargetPath = "powershell.exe"; $s.Arguments = $StartArgs
  $s.WorkingDirectory = $Dest; $s.WindowStyle = 7; $s.Description = "Starts Jarbis"; $s.Save()
  Say "Jarbis now starts by itself when you sign in to Windows"
  foreach ($dir in [Environment]::GetFolderPath("Programs"), [Environment]::GetFolderPath("Desktop")) {
    Set-Content -Encoding ASCII (Join-Path $dir "Jarbis.url") "[InternetShortcut]`r`nURL=http://127.0.0.1:$Port/`r`n"
  }
  Say "Added Jarbis to the Start menu and your desktop: open it any time to see your dashboard"
}
if ($Update) { New-Item -ItemType File -Force "data\restart-requested" | Out-Null }   # restarts into the new version
if (-not $Running) {
  Start-Process powershell.exe -ArgumentList $StartArgs -WorkingDirectory $Dest -WindowStyle Hidden
}

# ---- 5. wait for it, open Setup -------------------------------------------------------------------------------------------
Say "Starting Jarbis"
$ok = $false
for ($i = 0; $i -lt 90; $i++) {
  try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/healthz" | Out-Null; $ok = $true; break } catch { Start-Sleep 2 }
}
if (-not $ok) { Fail "Jarbis didn't start (details: $Dest\data\logs\jarbis.log)." }
Write-Host "Jarbis is running at http://127.0.0.1:$Port" -ForegroundColor Green
if (-not $env:JARBIS_NO_OPEN) { Start-Process "http://127.0.0.1:$Port/setup" }
exit 0
