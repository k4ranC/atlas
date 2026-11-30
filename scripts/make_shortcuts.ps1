# Creates "Atlas" shortcuts on the Desktop and in the Start Menu.
# Run once:  powershell -ExecutionPolicy Bypass -File .\scripts\make_shortcuts.ps1
$root = Split-Path $PSScriptRoot -Parent
$target = Join-Path $root "scripts\Atlas.vbs"
$icon = Join-Path $root "ui\icon.ico"

$places = @(
    [Environment]::GetFolderPath("Desktop"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs")
)
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $places) {
    if (-not (Test-Path $dir)) { continue }
    $lnk = $shell.CreateShortcut((Join-Path $dir "Atlas.lnk"))
    $lnk.TargetPath = "wscript.exe"
    $lnk.Arguments = """$target"""
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$icon,0"
    $lnk.Description = "Start Atlas and open the HUD"
    $lnk.Save()
    Write-Host "shortcut -> $(Join-Path $dir 'Atlas.lnk')" -ForegroundColor Green
}
Write-Host "Double-click Atlas on your Desktop, or search 'Atlas' in the Start Menu." -ForegroundColor Cyan
