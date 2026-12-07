' BESA lamp relay control - double-click to open (no console window).
' Lamp server (port 8000) must be running.
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = """" & dir & "\server\venv\Scripts\pythonw.exe"" """ & dir & "\server\relay_tool.py"""
For Each a In WScript.Arguments
    cmd = cmd & " """ & a & """"
Next
CreateObject("WScript.Shell").Run cmd, 0, False
