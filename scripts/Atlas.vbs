' Double-click launcher: starts Atlas with no console window and opens the HUD.
' The tray icon (bottom-right of the taskbar) is how you open or quit it afterwards.
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
cmd = "powershell -NoProfile -ExecutionPolicy Bypass -File """ & root & "\scripts\run.ps1"" -OpenHud"
sh.CurrentDirectory = root
sh.Run cmd, 0, False      ' 0 = hidden window, False = don't wait
