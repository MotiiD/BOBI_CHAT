; BOBI installer (NSIS 3). Built by packaging/build.py, which passes:
;   /DVERSION=2.0.0  /DSOURCE=<dist\BOBI>  /DOUTFILE=<...\BOBI-Setup.exe>  /DICON=<...\logo-rounded.ico>
;
; Installs per user into %LOCALAPPDATA%\Programs\BOBI -- no admin. That is
; not only convenient: BOBI writes next to itself (config.json gets a
; client_id on first run, queue\ and history\ are written all the time), and
; Program Files is read-only for a normal user.
;
; Upgrades keep the user's own config.json files and chats: the program files
; are replaced, config.json is only written if missing, history\ is never
; touched. Uninstalling asks before deleting chats.
;
; What to install is chosen on the Components page: the BOBI app (the chat
; window and launcher -- the "agent", where Code mode's tools run), the LLM
; server, or both. One computer runs both; for two, install the app on one,
; the server on the other, and point both config.json files at one shared
; queue folder. At least one must be ticked. On a reinstall the page starts
; with whatever is already installed ticked; unticking something already
; there leaves it in place (the uninstaller removes everything).

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "Sections.nsh"
!include "FileFunc.nsh"

!ifndef VERSION
  !define VERSION "0.0.0"
!endif

Name "BOBI"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\BOBI"
InstallDirRegKey HKCU "Software\BOBI" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
BrandingText "BOBI ${VERSION}"

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "BOBI"
VIAddVersionKey "FileDescription" "BOBI setup"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" ""

!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_ABORTWARNING
!define MUI_COMPONENTSPAGE_SMALLDESC
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Start BOBI"
!define MUI_FINISHPAGE_RUN_FUNCTION StartInstalled

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\BOBI"

Section "BOBI app (agent)" SecApp
  ; Program files are replaced on every install...
  SetOverwrite on
  SetOutPath "$INSTDIR\app"
  File /r /x config.json "${SOURCE}\app\*.*"
  ; ...but a config.json already there is the user's, with their client_id,
  ; queue folders and settings in it.
  SetOverwrite off
  File "${SOURCE}\app\config.json"
  SetOverwrite on

  CreateDirectory "$INSTDIR\history"
  CreateShortcut "$SMPROGRAMS\BOBI.lnk" "$INSTDIR\app\BOBI.exe" "" "$INSTDIR\app\BOBI.exe" 0
SectionEnd

Section "LLM server" SecServer
  SetOverwrite on
  SetOutPath "$INSTDIR\server"
  File /r /x config.json "${SOURCE}\server\*.*"
  SetOverwrite off
  File "${SOURCE}\server\config.json"
  SetOverwrite on

  CreateShortcut "$SMPROGRAMS\BOBI Server.lnk" "$INSTDIR\server\BOBI-SERVER.exe" "" "$INSTDIR\server\BOBI-SERVER.exe" 0
SectionEnd

Section "Desktop shortcut" SecDesktop
  ; To the app if it is installed, else to the server.
  ${If} ${FileExists} "$INSTDIR\app\BOBI.exe"
    SetOutPath "$INSTDIR\app"
    CreateShortcut "$DESKTOP\BOBI.lnk" "$INSTDIR\app\BOBI.exe" "" "$INSTDIR\app\BOBI.exe" 0
  ${Else}
    SetOutPath "$INSTDIR\server"
    CreateShortcut "$DESKTOP\BOBI Server.lnk" "$INSTDIR\server\BOBI-SERVER.exe" "" "$INSTDIR\server\BOBI-SERVER.exe" 0
  ${EndIf}
SectionEnd

; Always, and last: what both halves share, and the uninstaller.
Section "-Common"
  ; Both default config.json files use ../queue -- the app writes requests
  ; there and the server answers there.
  CreateDirectory "$INSTDIR\queue\requests"
  CreateDirectory "$INSTDIR\queue\responses"

  WriteUninstaller "$INSTDIR\Uninstall BOBI.exe"
  WriteRegStr HKCU "Software\BOBI" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "BOBI"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "BOBI"
  ${If} ${FileExists} "$INSTDIR\app\BOBI.exe"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\app\BOBI.exe"
  ${Else}
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\server\BOBI-SERVER.exe"
  ${EndIf}
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\Uninstall BOBI.exe"'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SecApp} "The BOBI window: Chat, and Code (the agent that works in your folders), plus web mode. Install it on the computer you work on."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecServer} "The LLM server that talks to the model. Install it here, or on another computer that shares the queue folder."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecDesktop} "A desktop icon for BOBI (or for the server, if only the server is installed)."
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Function .onInit
  ; /COMPONENTS=app|server|both on the command line decides, for scripted and
  ; silent installs (BOBI-Setup.exe /S /COMPONENTS=server). Without it, a
  ; reinstall starts from what is already there, a first install from both.
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} $R0 "/COMPONENTS=" $R1
  ${IfNot} ${Errors}
    ${If} $R1 == "app"
      !insertmacro UnselectSection ${SecServer}
    ${ElseIf} $R1 == "server"
      !insertmacro UnselectSection ${SecApp}
    ${ElseIf} $R1 != "both"
      MessageBox MB_OK|MB_ICONSTOP "Unknown /COMPONENTS=$R1 -- use app, server or both." /SD IDOK
      Abort
    ${EndIf}
  ${ElseIf} ${FileExists} "$INSTDIR\app\BOBI.exe"
  ${OrIf} ${FileExists} "$INSTDIR\server\BOBI-SERVER.exe"
    ${IfNot} ${FileExists} "$INSTDIR\app\BOBI.exe"
      !insertmacro UnselectSection ${SecApp}
    ${EndIf}
    ${IfNot} ${FileExists} "$INSTDIR\server\BOBI-SERVER.exe"
      !insertmacro UnselectSection ${SecServer}
    ${EndIf}
  ${EndIf}
FunctionEnd

; At least one of the two: an install of neither would be only a shortcut.
Function .onSelChange
  ${IfNot} ${SectionIsSelected} ${SecApp}
  ${AndIfNot} ${SectionIsSelected} ${SecServer}
    ; $0 is the section that was just changed: put it back.
    ${If} $0 == ${SecServer}
      !insertmacro SelectSection ${SecServer}
    ${Else}
      !insertmacro SelectSection ${SecApp}
    ${EndIf}
    MessageBox MB_OK|MB_ICONINFORMATION "Choose at least one: the BOBI app, the LLM server, or both."
  ${EndIf}
FunctionEnd

Function StartInstalled
  ${If} ${FileExists} "$INSTDIR\app\BOBI.exe"
    Exec '"$INSTDIR\app\BOBI.exe"'
  ${Else}
    Exec '"$INSTDIR\server\BOBI-SERVER.exe"'
  ${EndIf}
FunctionEnd

Section "Uninstall"
  RMDir /r "$INSTDIR\app"
  RMDir /r "$INSTDIR\server"
  RMDir /r "$INSTDIR\queue"

  ; Chats are the one thing that cannot be rebuilt: asked, never assumed.
  ; Silent uninstalls keep them.
  IfFileExists "$INSTDIR\history\*.*" 0 history_done
    MessageBox MB_YESNO|MB_ICONQUESTION "Also delete your saved chats?$\n$\n($INSTDIR\history)" /SD IDNO IDNO history_done
    RMDir /r "$INSTDIR\history"
  history_done:

  Delete "$SMPROGRAMS\BOBI.lnk"
  Delete "$SMPROGRAMS\BOBI Server.lnk"
  Delete "$DESKTOP\BOBI.lnk"
  Delete "$DESKTOP\BOBI Server.lnk"
  Delete "$INSTDIR\Uninstall BOBI.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  DeleteRegKey HKCU "Software\BOBI"
SectionEnd
