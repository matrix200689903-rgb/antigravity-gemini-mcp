Set ws = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
curDir = fso.GetParentFolderName(WScript.ScriptFullName)
venvPyw = fso.BuildPath(curDir, "..\.venv\Scripts\pythonw.exe")
watchPy = fso.BuildPath(curDir, "watch_gateway.py")
If fso.FileExists(venvPyw) Then
    ws.Run """" & venvPyw & """ """ & watchPy & """", 0, False
Else
    ws.Run """pythonw.exe"" """ & watchPy & """", 0, False
End If
