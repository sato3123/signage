# Register a task that starts the signage watcher at logon and keeps it running.
# The watcher rebuilds a channel ~30 s after its source files change, and rebuilds
# everything (incl. Power BI) every "full_refresh_min" minutes.
# Uses SignageAdmin.exe (exe version) if present, otherwise the Python venv version.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe  = Join-Path $here 'SignageAdmin.exe'
if (Test-Path $exe) {
  $action = New-ScheduledTaskAction -Execute $exe -Argument '--watch' -WorkingDirectory $here
} else {
  $action = New-ScheduledTaskAction -Execute (Join-Path $here '.venv\Scripts\pythonw.exe') `
              -Argument ('"' + (Join-Path $here 'manager.py') + '" --watch') -WorkingDirectory $here
}
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
              -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
              -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
              -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

# Remove the old "every 30 minutes" task from earlier versions
if (Get-ScheduledTask -TaskName 'Signage Build' -ErrorAction SilentlyContinue) {
  Unregister-ScheduledTask -TaskName 'Signage Build' -Confirm:$false
}
Register-ScheduledTask -TaskName 'Signage Watch' -Action $action -Trigger $trigger `
  -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName 'Signage Watch'
Write-Host "Registered and started: 'Signage Watch' (runs at logon, watches source folders)"
