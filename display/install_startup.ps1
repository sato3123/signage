# Create a shortcut in the user's Startup folder that launches the signage at logon.
# Uses SignageLauncher.exe (exe version) if present, otherwise the Python venv version.
$here    = Split-Path -Parent $MyInvocation.MyCommand.Path
$startup = [Environment]::GetFolderPath('Startup')
$ws      = New-Object -ComObject WScript.Shell
$lnk     = $ws.CreateShortcut((Join-Path $startup 'Signage.lnk'))
$exe     = Join-Path $here 'SignageLauncher.exe'
if (Test-Path $exe) {
  $lnk.TargetPath = $exe
  $lnk.Arguments  = ''
} else {
  $lnk.TargetPath = Join-Path $here '.venv\Scripts\pythonw.exe'
  $lnk.Arguments  = '"' + (Join-Path $here 'launcher.pyw') + '"'
}
$lnk.WorkingDirectory = $here
$lnk.Save()
# One entry is enough: drop the one the player may have registered by itself
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'Signage' -ErrorAction SilentlyContinue
Remove-Item (Join-Path $here 'autostart_off.txt') -ErrorAction SilentlyContinue
Write-Host "Startup shortcut created: $(Join-Path $startup 'Signage.lnk') -> $($lnk.TargetPath)"
