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

Unicode true
!include "MUI2.nsh"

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
!define MUI_FINISHPAGE_RUN "$INSTDIR\app\BOBI.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Start BOBI"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\BOBI"

Section "BOBI (app and server)" SecMain
  SectionIn RO

  ; Program files are replaced on every install...
  SetOverwrite on
  SetOutPath "$INSTDIR\app"
  File /r /x config.json "${SOURCE}\app\*.*"
  SetOutPath "$INSTDIR\server"
  File /r /x config.json "${SOURCE}\server\*.*"

  ; ...but a config.json already there is the user's, with their client_id,
  ; model choices and settings in it.
  SetOverwrite off
  SetOutPath "$INSTDIR\app"
  File "${SOURCE}\app\config.json"
  SetOutPath "$INSTDIR\server"
  File "${SOURCE}\server\config.json"
  SetOverwrite on

  CreateDirectory "$INSTDIR\queue\requests"
  CreateDirectory "$INSTDIR\queue\responses"
  CreateDirectory "$INSTDIR\history"

  SetOutPath "$INSTDIR\app"
  CreateShortcut "$SMPROGRAMS\BOBI.lnk" "$INSTDIR\app\BOBI.exe" "" "$INSTDIR\app\BOBI.exe" 0

  WriteUninstaller "$INSTDIR\Uninstall BOBI.exe"
  WriteRegStr HKCU "Software\BOBI" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "BOBI"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "BOBI"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\app\BOBI.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\Uninstall BOBI.exe"'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
SectionEnd

Section "Desktop shortcut" SecDesktop
  SetOutPath "$INSTDIR\app"
  CreateShortcut "$DESKTOP\BOBI.lnk" "$INSTDIR\app\BOBI.exe" "" "$INSTDIR\app\BOBI.exe" 0
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SecMain} "The chat window, the web server and the LLM server."
  !insertmacro MUI_DESCRIPTION_TEXT ${SecDesktop} "A BOBI icon on the desktop."
!insertmacro MUI_FUNCTION_DESCRIPTION_END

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
  Delete "$DESKTOP\BOBI.lnk"
  Delete "$INSTDIR\Uninstall BOBI.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  DeleteRegKey HKCU "Software\BOBI"
SectionEnd
