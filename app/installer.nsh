# electron-builder's own check kills every process in the install folder. That would
# kill the engine before it parks the telescope, so ask for the app to be closed
# and never kill. The engine can take minutes to park after the window has gone.
!macro customCheckAppRunning
  ${Do}
    nsExec::Exec `"$CmdPath" /C tasklist /FI "USERNAME eq %USERNAME%" /FO CSV /NH | "$SYSDIR\findstr.exe" /B /I /L /C:"\"terminus.exe\"" /C:"\"terminus-engine.exe\""`
    Pop $R0
    ${If} $R0 != 0
      ${ExitDo}
    ${EndIf}
    ${If} ${Cmd} `MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "terminus is still running. Close it, wait for the telescope to park, then click Retry." /SD IDCANCEL IDCANCEL`
      SetErrorLevel 1
      Quit
    ${EndIf}
  ${Loop}
!macroend
