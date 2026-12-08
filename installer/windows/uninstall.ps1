# Stops Jarbis starting by itself, stops it now and removes its shortcuts. Your folder (%USERPROFILE%\Jarbis:
# profile, data, passwords) is kept; delete it yourself if you want everything gone.
# Run:  powershell -ExecutionPolicy Bypass -File "%USERPROFILE%\Jarbis\installer\windows\uninstall.ps1"
$Dest = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Remove-Item (Join-Path ([Environment]::GetFolderPath("Startup")) "Jarbis.lnk") -ErrorAction SilentlyContinue
foreach ($dir in [Environment]::GetFolderPath("Programs"), [Environment]::GetFolderPath("Desktop")) {
  Remove-Item (Join-Path $dir "Jarbis.url") -ErrorAction SilentlyContinue
}
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine -like "*$Dest*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Write-Host "Jarbis is stopped and won't start by itself any more. Your files are still in $Dest."
