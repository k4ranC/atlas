# Finish the Jarvis -> Atlas rename: the folder itself.
#
# Everything inside the repo is already renamed. This moves C:\Users\karan\Jarvis to
# C:\Users\karan\Atlas, which cannot be done from a Claude Code session running inside that
# folder -- Windows will not rename a directory that is some process's working directory.
#
# Close the Claude Code tab for this project first, then from any OTHER folder:
#   powershell -ExecutionPolicy Bypass -File C:\Users\karan\Jarvis\scripts\finish-rename.ps1

$ErrorActionPreference = 'Stop'
$old = 'C:\Users\karan\Jarvis'
$new = 'C:\Users\karan\Atlas'

Set-Location 'C:\'   # this process must not be standing inside the folder it is about to move

if (Test-Path $new) { Write-Host "$new already exists - nothing to do."; exit 0 }
if (-not (Test-Path $old)) { Write-Host "$old is not there. Already renamed?"; exit 1 }

Write-Host 'Stopping Atlas...'
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like "*$old*" -and $_.Name -like 'python*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 3

Write-Host 'Renaming the folder...'
try {
  Move-Item -LiteralPath $old -Destination $new
} catch {
  Write-Host ''
  Write-Host 'Could not move it - something still has the folder open.' -ForegroundColor Yellow
  Write-Host 'Close any Claude Code tab, editor or terminal sitting in it, then run this again.'
  exit 1
}

# The virtual environment hard-codes its own absolute path in pyvenv.cfg and in every shim under
# Scripts, so it is wrong the moment the folder moves. Rebuilding is slower than patching it and
# is the only version that is certainly correct.
Write-Host 'Rebuilding the virtual environment (a few minutes)...'
Set-Location $new
Remove-Item -LiteralPath "$new\.venv" -Recurse -Force -ErrorAction SilentlyContinue
uv sync

Write-Host 'Starting Atlas...'
Start-Process -FilePath 'uv' -ArgumentList 'run','python','-m','atlas.main' -WorkingDirectory $new -WindowStyle Hidden

Write-Host ''
Write-Host "Done. Atlas now lives in $new" -ForegroundColor Green
Write-Host 'Two things left, both by hand:'
Write-Host '  1. GitHub: Settings -> Rename to "atlas". The old URL keeps redirecting, so the'
Write-Host '     remote needs no change (or: git remote set-url origin https://github.com/k4ranC/atlas.git)'
Write-Host '  2. On the Mac, in the hands Terminal: Ctrl-C, then'
Write-Host '     cd ~ && mv Jarvis Atlas && cd Atlas && git pull && ./scripts/hands.sh'
