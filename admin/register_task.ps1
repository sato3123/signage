# Start the signage watcher automatically at sign-in, and start it now.
# The watcher rebuilds a channel ~30 s after its source files change, and rebuilds
# everything (incl. Power BI) every "full_refresh_min" minutes.
# 1st choice: a scheduled task (restarts the watcher if it stops).
# If that is not allowed on this PC: the current user's "Run" registry key.
param([switch]$RunKeyOnly)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe  = Join-Path $here 'SignageAdmin.exe'
$arg  = '--watch'
if (-not (Test-Path $exe)) {
  $exe = Join-Path $here '.venv\Scripts\pythonw.exe'
  $arg = '"' + (Join-Path $here 'manager.py') + '" --watch'
}
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'

function Register-Task {
  $action   = New-ScheduledTaskAction -Execute $exe -Argument $arg -WorkingDirectory $here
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
}

try {
  if ($RunKeyOnly) { throw 'Run key requested' }
  Register-Task
  Remove-ItemProperty -Path $runKey -Name 'SignageWatch' -ErrorAction SilentlyContinue
  Write-Host "OK: registered and started the task 'Signage Watch' (runs at sign-in)"
} catch {
  Write-Host "Scheduled task not used: $($_.Exception.Message)"
  try {
    if (-not (Test-Path $runKey)) { New-Item -Path $runKey -Force | Out-Null }
    Set-ItemProperty -Path $runKey -Name 'SignageWatch' -Value ('"' + $exe + '" ' + $arg)
    Start-Process -FilePath $exe -ArgumentList $arg -WorkingDirectory $here
    Write-Host "OK: registered in the startup apps of this user instead, and started"
  } catch {
    Write-Host "FAILED: automatic start could not be registered: $($_.Exception.Message)"
    exit 1
  }
}
