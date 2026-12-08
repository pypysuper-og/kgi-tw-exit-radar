Option Explicit

Dim shell, files, root, command, argument, result, quiet, errorCode
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
root = files.GetParentFolderName(WScript.ScriptFullName)
If WScript.Arguments.Count = 0 Then
  shell.CurrentDirectory = root
  result = shell.Run(Quote(shell.ExpandEnvironmentStrings("%SystemRoot%\System32\cmd.exe")) & _
    " /d /c start.cmd", 1, True)
  WScript.Quit result
End If
quiet = False
command = Quote(shell.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"))
command = command & " -NoProfile -NonInteractive -WindowStyle Hidden -File " & Quote(files.BuildPath(root, "tools\first_setup.ps1"))

For Each argument In WScript.Arguments
  Select Case LCase(argument)
    Case "--runtime": argument = "-Runtime"
    Case "--port": argument = "-Port"
    Case "--no-open", "-noopen"
      argument = "-NoOpen"
      quiet = True
    Case "--browser", "-browser": argument = "-Browser"
    Case "--install-only": argument = "-InstallOnly"
    Case "--no-ui", "-noui"
      argument = "-NoUI"
      quiet = True
    Case "--home": argument = "-DataHome"
  End Select
  command = command & " " & Quote(argument)
Next

shell.CurrentDirectory = root
On Error Resume Next
result = shell.Run(command, 0, True)
errorCode = Err.Number
On Error GoTo 0
If errorCode <> 0 Then result = 1
If result <> 0 And Not quiet Then
  MsgBox "The workbench could not start." & vbCrLf & _
    "If .setup\status.json exists, check it for setup details." & vbCrLf & _
    "If Windows blocked the launcher, use the browser instructions in README.md.", _
    16, "Intraday Exit Radar setup"
End If
WScript.Quit result

Function Quote(value)
  Dim quoted, backslashes, position, character
  quoted = Chr(34)
  backslashes = 0
  For position = 1 To Len(value)
    character = Mid(value, position, 1)
    If character = "\" Then
      backslashes = backslashes + 1
    Else
      If character = Chr(34) Then backslashes = backslashes * 2 + 1
      quoted = quoted & String(backslashes, "\") & character
      backslashes = 0
    End If
  Next
  Quote = quoted & String(backslashes * 2, "\") & Chr(34)
End Function

