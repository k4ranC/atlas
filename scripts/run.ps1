# Starts Atlas and relaunches it whenever it asks to restart (exit code 42), e.g. after a self-repair
# or a self-edit. The boot guard runs first and rolls back any change that stops Atlas importing.
#
#   .\scripts\run.ps1            run here, logs in this window
#   .\scripts\run.ps1 -OpenHud   also open the HUD in the browser once it is up
# Normally you just double-click the Atlas shortcut, which runs this hidden.
param([switch]$OpenHud, [switch]$Quiet)

Set-Location (Split-Path $PSScriptRoot -Parent)
$env:PYTHONUTF8 = "1"

# Already running? Don't fight over the port: just show the HUD and leave the running copy alone.
$port = 8765
$busy = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    # -Quiet is the relauncher losing a race with a wrapper that already brought Atlas back;
    # it should bow out silently rather than popping a browser window.
    Write-Host "Atlas is already running." -ForegroundColor Yellow
    if (-not $Quiet) { Start-Process "http://localhost:$port" }
    exit 0
}

if ($OpenHud) {
    # Open the HUD once the server answers, without blocking the start below.
    Start-Job -ScriptBlock {
        param($p)
        for ($i = 0; $i -lt 90; $i++) {
            try { Invoke-WebRequest "http://localhost:$p/api/status" -TimeoutSec 2 -UseBasicParsing | Out-Null
                  Start-Process "http://localhost:$p"; break } catch { Start-Sleep -Seconds 1 }
        }
    } -ArgumentList $port | Out-Null
}

# Best-effort sync: fast-forward from GitHub so this install picks up changes made elsewhere.
# Silently does nothing if there's no network, no repo, or local edits that would conflict --
# it never overwrites uncommitted work or forces a merge.
if (Test-Path .git) {
    $before = git rev-parse HEAD 2>$null
    git fetch origin main --quiet 2>$null
    if ($LASTEXITCODE -eq 0) {
        git merge --ff-only origin/main --quiet 2>$null | Out-Null
    }
    # The desktop app (desktop/) runs this checkout's code and restarts itself when a pull changes it.
    # Only a new Electron version needs more: its packages, and the app rebuilt. Only if it is installed.
    if ((Test-Path desktop\dist\Atlas-win) -and $before -and (git diff --name-only $before HEAD -- desktop/package.json desktop/package-lock.json)) {
        Push-Location desktop
        npm ci --no-audit --no-fund 2>$null | Out-Null
        node build.js --start 2>$null | Out-Null
        Pop-Location
    }
}

$crashes = 0
while ($true) {
    uv run python scripts/bootguard.py
    $started = Get-Date
    uv run python -m atlas.main
    $code = $LASTEXITCODE
    if ($code -eq 0) { break }       # 0 = he chose Quit from the tray
    if ($code -ne 42) {              # anything else is a crash, and staying down is the worst answer
        # Reset the count if it ran for a while: that was a one-off, not a boot loop. Five quick
        # deaths in a row means the build is genuinely broken, and relaunching forever helps nobody.
        if (((Get-Date) - $started).TotalMinutes -gt 10) { $crashes = 0 }
        $crashes++
        if ($crashes -ge 5) { Write-Host "Atlas keeps crashing on start; giving up." -ForegroundColor Red; break }
        Write-Host "Atlas stopped unexpectedly (exit $code); starting it again..." -ForegroundColor Yellow
        Start-Sleep -Seconds 5
        continue
    }
    Write-Host "Atlas restarting..." -ForegroundColor Cyan
    Start-Sleep -Seconds 2
}
