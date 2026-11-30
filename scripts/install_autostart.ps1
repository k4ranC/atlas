# Start Atlas automatically when you log in to Windows, hidden, with no console window.
# Run once:  powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1
# Remove:    Unregister-ScheduledTask -TaskName Atlas -Confirm:$false
#
# This goes through run.ps1 so login start gets the same boot guard and restart-on-request loop
# as the Desktop shortcut. It does NOT open the HUD, so logging in doesn't pop a browser window.
$root = Split-Path $PSScriptRoot -Parent

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\scripts\run.ps1`"" `
    -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "Atlas" -Action $action -Trigger $trigger -Settings $settings `
    -Description "Atlas voice assistant" -Force | Out-Null

Write-Host "Atlas will now start automatically when you log in." -ForegroundColor Green
Write-Host "Start it right now with:  Start-ScheduledTask -TaskName Atlas" -ForegroundColor Cyan
Write-Host "Turn it off with:         Unregister-ScheduledTask -TaskName Atlas -Confirm:`$false" -ForegroundColor DarkGray
