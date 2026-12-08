# Register a scheduled task that builds & publishes all channels every N minutes.
# Uses SignageAdmin.exe (exe version) if present, otherwise the Python venv version.
param([int]$Minutes = 30)
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe  = Join-Path $here 'SignageAdmin.exe'
if (Test-Path $exe) {
  $action = New-ScheduledTaskAction -Execute $exe -Argument '--build' -WorkingDirectory $here
} else {
  $action = New-ScheduledTaskAction -Execute (Join-Path $here '.venv\Scripts\pythonw.exe') `
              -Argument ('"' + (Join-Path $here 'manager.py') + '" --build') -WorkingDirectory $here
}
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
             -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
             -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName 'Signage Build' -Action $action -Trigger $trigger `
  -Settings $settings -Force | Out-Null
Write-Host "Registered: 'Signage Build' every $Minutes minutes"
