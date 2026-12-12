' Starts scripts\apif_daily.cmd with no console window, for Windows Task Scheduler.
' Run as "cmd.exe /c apif_daily.cmd", the task opens a visible terminal every evening.
' Window style 0 gives cmd a hidden console instead, and uv and python inherit it.
' Output still goes to logs\apif_daily.log, as before.
'
' Waits for the script to finish and passes its exit code back, so Task Scheduler's
' "Last Run Result" still means what it did.
'
' Task action: wscript.exe "<repo>\scripts\run_hidden.vbs"

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
rc = sh.Run("cmd.exe /c """"" & here & "\apif_daily.cmd""""", 0, True)
WScript.Quit rc
