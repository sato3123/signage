# Stop the signage from starting at sign-in. Run install.bat to turn it on again.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$lnk  = Join-Path ([Environment]::GetFolderPath('Startup')) 'Signage.lnk'
if (Test-Path $lnk) { Remove-Item $lnk }
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'Signage' -ErrorAction SilentlyContinue
# The player registers itself unless this file exists
Set-Content -Path (Join-Path $here 'autostart_off.txt') -Value 'autostart is off'
Write-Host 'Automatic start is off.'
