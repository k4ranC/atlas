# First-run setup for Atlas. Answers a few questions, writes config.local.yaml, installs
# dependencies and creates the Desktop shortcut. Safe to run again to change your answers.
#
#   powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

function Ask($prompt, $default) {
    $suffix = if ($default) { " [$default]" } else { "" }
    $a = Read-Host "$prompt$suffix"
    if ([string]::IsNullOrWhiteSpace($a)) { return $default }
    return $a.Trim()
}
function AskYN($prompt, $default = $true) {
    $d = if ($default) { "Y/n" } else { "y/N" }
    $a = (Read-Host "$prompt ($d)").Trim().ToLower()
    if ($a -eq "") { return $default }
    return $a.StartsWith("y")
}

Write-Host ""
Write-Host "  ATLAS SETUP" -ForegroundColor Cyan
Write-Host "  Answer a few questions. Press Enter to accept the default in brackets." -ForegroundColor DarkGray
Write-Host ""

# ---------------------------------------------------------------- prerequisites
foreach ($tool in @("uv", "claude")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        switch ($tool) {
            "uv"     { Write-Host "Missing 'uv'. Install: winget install astral-sh.uv" -ForegroundColor Red }
            "node"   { Write-Host "Missing 'node'. Install: winget install OpenJS.NodeJS.LTS" -ForegroundColor Red }
            "claude" { Write-Host "Missing 'claude'. Install: npm install -g @anthropic-ai/claude-code" -ForegroundColor Red }
        }
        if (-not (AskYN "Carry on anyway?" $false)) { exit 1 }
    }
}

# ---------------------------------------------------------------- questions
$name = Ask "What should Atlas call you?" $env:USERNAME
$addr = Ask "How should it address you now and then (sir / boss / your name)?" "sir"
$city = Ask "Which city are you usually in? (weather fallback; it follows your phone once set up)" "London"

Write-Host "`nLooking up $city..." -ForegroundColor DarkGray
$lat = 51.5072; $lon = -0.1276; $tz = "Europe/London"
try {
    $geo = Invoke-RestMethod "https://geocoding-api.open-meteo.com/v1/search?name=$([uri]::EscapeDataString($city))&count=1" -TimeoutSec 15
    if ($geo.results) {
        $lat = $geo.results[0].latitude; $lon = $geo.results[0].longitude; $tz = $geo.results[0].timezone
        Write-Host "  found $($geo.results[0].name), $($geo.results[0].country) ($tz)" -ForegroundColor Green
    } else { Write-Host "  couldn't find it; using London. Edit config.local.yaml later." -ForegroundColor Yellow }
} catch { Write-Host "  lookup failed; using London. Edit config.local.yaml later." -ForegroundColor Yellow }

$voice = Ask "Voice (en-GB-RyanNeural British male, en-GB-SoniaNeural British female, en-US-GuyNeural US male)" "en-GB-RyanNeural"

$names = @($name, "Atlas")
$extra = Ask "Other names Atlas should hear correctly (comma separated, e.g. partner, siblings)" ""
if ($extra) { $names += ($extra -split ",") | ForEach-Object { $_.Trim() } | Where-Object { $_ } }

$ntfy = ""
if (AskYN "`nSend notifications to your phone? (free, via the ntfy app)" $true) {
    $suggest = "atlas-" + (-join ((48..57) + (97..122) | Get-Random -Count 16 | ForEach-Object { [char]$_ }))
    $ntfy = Ask "  Private topic name (keep it secret; subscribe to it in the ntfy app)" $suggest
}

Write-Host "`nWhich accounts should Atlas use?" -ForegroundColor Cyan
Write-Host "  Outlook and WhatsApp need nothing beyond being signed in already." -ForegroundColor DarkGray
$outlook = AskYN "  Work/school Outlook (via the Outlook desktop app)?" $true
$whatsapp = AskYN "  WhatsApp Desktop?" $true
$icloud  = AskYN "  iCloud mail, calendar and reminders?" $true

# Gmail is off unless asked for: every user has to create their own Google Cloud OAuth
# client for it, which is a 15-minute developer job, not something to default people into.
Write-Host "`n  Gmail and Google Calendar need you to create a Google Cloud project first" -ForegroundColor DarkGray
Write-Host "  (about 15 minutes, see README.md). Most people should skip this." -ForegroundColor DarkGray
$google = AskYN "  Set up Gmail + Google Calendar anyway?" $false

# ---------------------------------------------------------------- iCloud credentials
# Asking here and writing the file is the difference between iCloud working and a tester
# being told to hand-edit YAML, which nobody does.
$appleId = ""; $applePw = ""
if ($icloud) {
    Write-Host "`n  iCloud needs an app-specific password - your normal Apple password will not work." -ForegroundColor Cyan
    Write-Host "  Make one at account.apple.com -> Sign-In and Security -> App-Specific Passwords." -ForegroundColor DarkGray
    if (AskYN "  Have you got one now? (no = skip, set it up later)" $true) {
        $appleId = Ask "    Apple ID (your iCloud email)" ""
        $applePw = Ask "    App-specific password (looks like abcd-efgh-ijkl-mnop)" ""
        if (-not $appleId -or -not $applePw) {
            Write-Host "    Skipped - iCloud stays off until you add it." -ForegroundColor Yellow
            $appleId = ""; $applePw = ""
        }
    }
}

# ---------------------------------------------------------------- write config.local.yaml
$q = { param($s) '"' + ($s -replace '"', '\"') + '"' }
$nameList = ($names | Select-Object -Unique | ForEach-Object { & $q $_ }) -join ", "
$ntfyLine = if ($ntfy) { & $q $ntfy } else { "null" }

$cfg = @"
# Your personal settings. Git-ignored, and overrides config.yaml.
# Written by scripts\setup.ps1 - edit by hand any time.

user:
  name: $(& $q $name)
  address_as: $(& $q $addr)

location:
  city: $(& $q $city)
  latitude: $lat
  longitude: $lon
  timezone: $(& $q $tz)

voice:
  edge_voice: $(& $q $voice)

speech:
  names: [$nameList]

phone:
  ntfy_topic: $ntfyLine

accounts:
  google_enabled: $($google.ToString().ToLower())
  icloud_enabled: $($icloud.ToString().ToLower())
  outlook_enabled: $($outlook.ToString().ToLower())
  whatsapp_enabled: $($whatsapp.ToString().ToLower())
"@
Set-Content -Path (Join-Path $root "config.local.yaml") -Value $cfg -Encoding utf8
Write-Host "`nWrote config.local.yaml" -ForegroundColor Green

if ($appleId -and $applePw) {
    $dataDir = Join-Path $root "data"
    if (-not (Test-Path $dataDir)) { New-Item -ItemType Directory -Path $dataDir | Out-Null }
    $secrets = @"
# Credentials. Never committed to git. Keep this file private.
icloud:
  apple_id: $(& $q $appleId)
  app_password: $(& $q $applePw)
"@
    Set-Content -Path (Join-Path $dataDir "secrets.yaml") -Value $secrets -Encoding utf8
    Write-Host "Wrote data\secrets.yaml (private, never committed)" -ForegroundColor Green
}

# ---------------------------------------------------------------- install + shortcut
Write-Host "Installing Python dependencies (first run downloads a lot; give it a few minutes)..." -ForegroundColor Cyan
uv sync
if ($LASTEXITCODE -ne 0) { Write-Host "uv sync failed. Fix the error above, then run setup again." -ForegroundColor Red; exit 1 }

if ($appleId -and $applePw) {
    Write-Host "`nChecking those iCloud details..." -ForegroundColor Cyan
    $check = uv run python -c "import sys; sys.path.insert(0,'.'); from atlas.integrations import icloud; ok, why = icloud.check(); print('OK' if ok else 'FAIL: ' + why)" 2>&1 | Select-Object -Last 1
    if ("$check" -match "^OK") {
        Write-Host "  iCloud signed in." -ForegroundColor Green
    } else {
        Write-Host "  Couldn't sign in to iCloud: $check" -ForegroundColor Yellow
        Write-Host "  The app-specific password is the usual culprit." -ForegroundColor Yellow
        Write-Host "  Fix it any time in data\secrets.yaml, or run this setup again." -ForegroundColor DarkGray
    }
}
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "scripts\make_shortcuts.ps1")

# ---------------------------------------------------------------- sign in to Claude
# Folded into setup rather than left as a step people forget: this blocks until they
# finish the browser login and type /exit, so setup.ps1 doesn't finish "done" while the
# brain still can't run.
if (Get-Command claude -ErrorAction SilentlyContinue) {
    Write-Host "`nLast step: sign in to Claude. A browser window will open - log in with the account" -ForegroundColor Cyan
    Write-Host "you want Atlas to run on (Pro/Max), then type /exit to come back here." -ForegroundColor Cyan
    claude
} else {
    Write-Host "`n'claude' isn't installed, so I can't sign you in now - do it after installing it (see README.md)." -ForegroundColor Yellow
}

# ---------------------------------------------------------------- what's left
$left = New-Object System.Collections.Generic.List[string]
if ($ntfy) { $left.Add("Install the 'ntfy' app on your phone and subscribe to: $ntfy") }
if ($google)  { $left.Add("Gmail/Calendar: see 'Gmail + Google Calendar' in README.md") }
if ($icloud -and -not $appleId) { $left.Add("iCloud: add your Apple ID and app-specific password (run this setup again)") }
if ($outlook) { $left.Add("Outlook: just add your accounts in the Outlook desktop app") }

Write-Host ""
if ($left.Count -gt 0) {
    Write-Host "  Done. A few things left:" -ForegroundColor Cyan
    for ($i = 0; $i -lt $left.Count; $i++) { Write-Host "   $($i + 1). $($left[$i])" -ForegroundColor White }
} else {
    Write-Host "  Done." -ForegroundColor Cyan
}
Write-Host ""
Write-Host "   Double-click 'Atlas' on your Desktop and say: Hey Atlas" -ForegroundColor Green
Write-Host ""
