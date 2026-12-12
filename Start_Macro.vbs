' yeahhvere's Clover Macro - normal start, no console window.
' Uses the macro's own environment (.venv\Scripts\pythonw.exe). If it isn't set up yet, the visible
' Setup_and_Repair.bat runs first. Works from folders with spaces in the name.
Option Explicit
Dim fso, sh, root, pyw, cache, basePy, q, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
q = Chr(34)
sh.CurrentDirectory = root

pyw = root & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pyw) Then
    pyw = ""
    ' opt-out: keep using the global Python like the old launcher (create .launcher\use_global_python.txt)
    cache = root & "\.launcher\python.txt"
    If fso.FileExists(root & "\.launcher\use_global_python.txt") And fso.FileExists(cache) Then
        basePy = Trim(fso.OpenTextFile(cache, 1).ReadLine)
        If fso.FileExists(fso.GetParentFolderName(basePy) & "\pythonw.exe") Then
            pyw = fso.GetParentFolderName(basePy) & "\pythonw.exe"
        End If
    End If
End If

If pyw = "" Then
    ' first start: set up .venv in a visible window, then it starts the macro by itself
    sh.Run "cmd /c " & q & q & root & "\Setup_and_Repair.bat" & q & " --then-start" & q, 1, False
    WScript.Quit 0
End If

cmd = q & pyw & q & " " & q & root & "\app\main.py" & q
sh.Run cmd, 0, False
