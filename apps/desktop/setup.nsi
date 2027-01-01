Unicode true
!include "LogicLib.nsh"
!include "nsDialogs.nsh"
!include "FileFunc.nsh"

!define APP_ID "RealMinute.Preview.Desktop"
!define TOAST_CLSID "{DF0CFFF6-3ABF-47B5-8AA9-01CE75C7DCB5}"
!ifndef APP_VERSION
  !define APP_VERSION "0.0.0"
!endif
!define PUBLISHER "Han Sangjin"

Name "RealMinute"
OutFile "RealMinute-Setup-x64.exe"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\RealMinutePreview"
SetCompressor zlib

Var Dialog
Var RadioPersonal
Var RadioEnterprise
Var LabelServer
Var TextServer
Var LabelWarn
Var Mode
Var SharedPc
Var ServerUrl
Var ServerPort
Var LabelLogin
Var TextLogin
Var LoginOrigins
Var LoginJson
Var HasDataDir
; A closing quote subtracts one, back from either string state.
!define LOGIN_OUTSIDE 0
!define LOGIN_STRING 1
!define LOGIN_ARRAY 2
!define LOGIN_ENTRY 3

LoadLanguageFile "${NSISDIR}\Contrib\Language files\Korean.nlf"
VIProductVersion "${APP_VERSION}.0"
VIAddVersionKey /LANG=${LANG_KOREAN} "ProductName" "RealMinute"
VIAddVersionKey /LANG=${LANG_KOREAN} "ProductVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=${LANG_KOREAN} "FileDescription" "RealMinute Setup"
VIAddVersionKey /LANG=${LANG_KOREAN} "FileVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=${LANG_KOREAN} "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=${LANG_KOREAN} "LegalCopyright" "Copyright 2026 Han Sangjin"
LicenseData "payload\INSTALL-TERMS-ko.txt"
LicenseForceSelection checkbox "위 약관을 읽었으며 동의합니다"

Page license
Page custom ModePageCreate ModePageLeave
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

!macro CheckAppRunning PREFIX
Function ${PREFIX}CheckAppRunning
  nsExec::ExecToStack /TIMEOUT=10000 '"$SYSDIR\tasklist.exe" /FI "IMAGENAME eq RealMinute.exe" /FO CSV /NH'
  Pop $0
  Pop $1
check_output:
  StrCpy $2 $1 1
  StrCmp $2 " " skip_space
  StrCmp $2 "$\t" skip_space
  StrCmp $2 "$\r" skip_space
  StrCmp $2 "$\n" 0 check_status
skip_space:
  StrCpy $1 $1 "" 1
  Goto check_output
check_status:
  ${If} $0 == 0
  ${AndIf} $1 != ""
    Push $1
    Push "RealMinute.exe"
    Call ${PREFIX}StrContains
    Pop $2
    ${If} $2 == 1
      MessageBox MB_ICONSTOP "RealMinute가 실행 중입니다. 실행 중인 창을 닫고 다시 시도하세요. 창을 닫아도 남아 있으면 작업 표시줄 알림 영역의 RealMinute 아이콘을 오른쪽 단추로 눌러 「서버 끄기」를 고르세요." /SD IDOK
      SetErrorLevel 3
      Abort
    ${EndIf}
  ${Else}
    MessageBox MB_ICONSTOP "RealMinute가 실행 중인지 확인할 수 없습니다. 잠시 후 다시 시도하세요." /SD IDOK
    SetErrorLevel 4
    Abort
  ${EndIf}
FunctionEnd
!macroend

!macro DefineStrContains PREFIX
Function ${PREFIX}StrContains
  Exch $R1
  Exch
  Exch $R0
  Push $R2
  Push $R3
  Push $R4
  Push $R5
  StrLen $R2 $R1
  StrLen $R3 $R0
  StrCpy $R4 0
  ${If} $R2 == 0
    StrCpy $R0 1
    Goto done
  ${EndIf}
loop:
  IntOp $R5 $R4 + $R2
  ${If} $R5 > $R3
    StrCpy $R0 0
    Goto done
  ${EndIf}
  StrCpy $R5 $R0 $R2 $R4
  ${If} $R5 == $R1
    StrCpy $R0 1
    Goto done
  ${EndIf}
  IntOp $R4 $R4 + 1
  Goto loop
done:
  Pop $R5
  Pop $R4
  Pop $R3
  Pop $R2
  Exch $R0
  Exch
  Pop $R1
FunctionEnd
!macroend

!insertmacro DefineStrContains ""
!insertmacro DefineStrContains "un."
!insertmacro CheckAppRunning ""
!insertmacro CheckAppRunning "un."

Function AsciiLower
  Exch $R0
  Push $R1
  Push $R2
  Push $R3
  Push $R4
  Push $R5
  StrCpy $R1 ""
  StrLen $R2 $R0
  StrCpy $R3 0
lower_loop:
  ${If} $R3 >= $R2
    Goto lower_done
  ${EndIf}
  StrCpy $R4 $R0 1 $R3
  StrCpy $R5 0
upper_loop:
  ${If} $R5 >= 26
    Goto upper_done
  ${EndIf}
  Push $R0
  StrCpy $R0 "ABCDEFGHIJKLMNOPQRSTUVWXYZ" 1 $R5
  ${If} $R4 S== $R0
    StrCpy $R4 "abcdefghijklmnopqrstuvwxyz" 1 $R5
    Pop $R0
    Goto upper_done
  ${EndIf}
  Pop $R0
  IntOp $R5 $R5 + 1
  Goto upper_loop
upper_done:
  StrCpy $R1 "$R1$R4"
  IntOp $R3 $R3 + 1
  Goto lower_loop
lower_done:
  StrCpy $R0 $R1
  Pop $R5
  Pop $R4
  Pop $R3
  Pop $R2
  Pop $R1
  Exch $R0
FunctionEnd

Function ExtractJsonValue
  Exch $R1
  Exch
  Exch $R0
  Push $R2
  Push $R3
  Push $R4
  Push $R5
  StrCpy $R2 '"$R1"'
  StrLen $R3 $R2
  StrLen $R4 $R0
  StrCpy $R5 0
find_key:
  IntOp $R1 $R5 + $R3
  ${If} $R1 > $R4
    StrCpy $R0 ""
    Goto extract_done
  ${EndIf}
  StrCpy $R1 $R0 $R3 $R5
  ${If} $R1 == $R2
    IntOp $R5 $R5 + $R3
    Goto find_colon
  ${EndIf}
  IntOp $R5 $R5 + 1
  Goto find_key
find_colon:
  StrCpy $R1 $R0 1 $R5
  ${If} $R1 == ""
    StrCpy $R0 ""
    Goto extract_done
  ${EndIf}
  ${If} $R1 == ":"
    IntOp $R5 $R5 + 1
    Goto skip_ws
  ${EndIf}
  IntOp $R5 $R5 + 1
  Goto find_colon
skip_ws:
  StrCpy $R1 $R0 1 $R5
  ${If} $R1 == " "
  ${OrIf} $R1 == "$\t"
    IntOp $R5 $R5 + 1
    Goto skip_ws
  ${EndIf}
  ${If} $R1 == '"'
    IntOp $R5 $R5 + 1
    StrCpy $R2 ""
read_str:
    StrCpy $R1 $R0 1 $R5
    ${If} $R1 == ""
    ${OrIf} $R1 == '"'
      StrCpy $R0 $R2
      Goto extract_done
    ${EndIf}
    ${If} $R1 == "\"
      IntOp $R5 $R5 + 1
      StrCpy $R1 $R0 1 $R5
    ${EndIf}
    StrCpy $R2 "$R2$R1"
    IntOp $R5 $R5 + 1
    Goto read_str
  ${Else}
    StrCpy $R2 ""
read_bare:
    StrCpy $R1 $R0 1 $R5
    ${If} $R1 == ""
    ${OrIf} $R1 == ","
    ${OrIf} $R1 == "}"
    ${OrIf} $R1 == " "
    ${OrIf} $R1 == "$\t"
    ${OrIf} $R1 == "$\r"
    ${OrIf} $R1 == "$\n"
      StrCpy $R0 $R2
      Goto extract_done
    ${EndIf}
    StrCpy $R2 "$R2$R1"
    IntOp $R5 $R5 + 1
    Goto read_bare
  ${EndIf}
extract_done:
  Pop $R5
  Pop $R4
  Pop $R3
  Pop $R2
  Pop $R1
  Exch $R0
FunctionEnd

Function SaveExistingDataDir
  StrCpy $HasDataDir "0"
  InitPluginsDir
  ClearErrors
  FileOpen $0 "$LOCALAPPDATA\RealMinute\Desktop\config\install-mode.json" r
  IfErrors data_dir_done
  StrCpy $1 '"data_dir"'
  StrCpy $2 0
data_dir_key:
  ClearErrors
  FileReadByte $0 $3
  IfErrors data_dir_close
  IntFmt $4 "%c" $3
  StrCpy $5 $1 1 $2
  ${If} $4 S== $5
    IntOp $2 $2 + 1
    StrCmp $2 10 data_dir_colon data_dir_key
  ${EndIf}
  StrCpy $2 0
  StrCmp $3 34 0 data_dir_key
  StrCpy $2 1
  Goto data_dir_key
data_dir_colon:
  ClearErrors
  FileReadByte $0 $3
  IfErrors data_dir_close
  StrCmp $3 32 data_dir_colon
  StrCmp $3 9 data_dir_colon
  StrCmp $3 10 data_dir_colon
  StrCmp $3 13 data_dir_colon
  StrCmp $3 58 data_dir_colon
  StrCmp $3 34 0 data_dir_close
  FileOpen $6 "$PLUGINSDIR\data_dir.bin" w
  FileWriteByte $6 34
  StrCpy $7 0
data_dir_value:
  ClearErrors
  FileReadByte $0 $3
  IfErrors data_dir_value_close
  FileWriteByte $6 $3
  ${If} $7 == 1
    StrCpy $7 0
    Goto data_dir_value
  ${EndIf}
  ${If} $3 == 92
    StrCpy $7 1
    Goto data_dir_value
  ${EndIf}
  StrCmp $3 34 0 data_dir_value
  StrCpy $HasDataDir "1"
data_dir_value_close:
  FileClose $6
data_dir_close:
  FileClose $0
data_dir_done:
FunctionEnd

Function WriteDataDir
  FileWrite $0 '  "data_dir": '
  ${If} $HasDataDir != "1"
    FileWrite $0 'null'
    Goto write_data_dir_end
  ${EndIf}
  FileOpen $1 "$PLUGINSDIR\data_dir.bin" r
write_data_dir_byte:
  ClearErrors
  FileReadByte $1 $2
  IfErrors write_data_dir_close
  FileWriteByte $0 $2
  Goto write_data_dir_byte
write_data_dir_close:
  FileClose $1
write_data_dir_end:
  FileWrite $0 '$\r$\n'
FunctionEnd

; A line search would also allow addresses the app never read, so this walks the file as JSON.
; $1 depth, $2 last string, $5 the key was just read, $6 where we are, $7 after a backslash.
Function ReadLoginOrigins
  StrCpy $LoginOrigins ""
  ClearErrors
  FileOpen $0 "$LOCALAPPDATA\RealMinute\Desktop\config\install-mode.json" r
  IfErrors login_done
  StrCpy $1 0
  StrCpy $2 ""
  StrCpy $5 "0"
  StrCpy $6 ${LOGIN_OUTSIDE}
  StrCpy $7 "0"
login_byte:
  ClearErrors
  FileReadByte $0 $3
  IfErrors login_close
  IntFmt $4 "%c" $3
  ${If} $6 == ${LOGIN_STRING}
  ${OrIf} $6 == ${LOGIN_ENTRY}
    ${If} $7 == "1"
      StrCpy $7 "0"
    ${ElseIf} $4 == "\"
      StrCpy $7 "1"
    ${ElseIf} $4 == '"'
      IntOp $6 $6 - 1
      Goto login_byte
    ${ElseIf} $4 == ","
      ${If} $6 == ${LOGIN_ENTRY}
        ; The app refuses a comma inside an address; a space makes this installer refuse it too.
        StrCpy $4 " "
      ${EndIf}
    ${EndIf}
    ${If} $6 == ${LOGIN_STRING}
      StrCpy $2 "$2$4"
    ${Else}
      StrCpy $LoginOrigins "$LoginOrigins$4"
    ${EndIf}
    Goto login_byte
  ${EndIf}
  ${If} $3 = 32
  ${OrIf} $3 = 9
  ${OrIf} $3 = 10
  ${OrIf} $3 = 13
    Goto login_byte
  ${EndIf}
  ${If} $6 == ${LOGIN_ARRAY}
    ${If} $4 == '"'
      StrCpy $6 ${LOGIN_ENTRY}
      ${If} $LoginOrigins != ""
        StrCpy $LoginOrigins "$LoginOrigins,"
      ${EndIf}
    ${ElseIf} $4 == "]"
      StrCpy $6 ${LOGIN_OUTSIDE}
    ${ElseIf} $4 != ","
      StrCpy $LoginOrigins "$LoginOrigins?"
    ${EndIf}
    Goto login_byte
  ${EndIf}
  ${If} $4 == ":"
    ${If} $1 = 1
      ${If} $2 S== "login_origins"
        StrCpy $5 "1"
        StrCpy $LoginOrigins ""
      ${EndIf}
    ${EndIf}
    Goto login_byte
  ${EndIf}
  StrCpy $2 ""
  ${If} $4 == '"'
    StrCpy $6 ${LOGIN_STRING}
  ${ElseIf} $4 == "{"
    IntOp $1 $1 + 1
  ${ElseIf} $4 == "}"
    IntOp $1 $1 - 1
  ${ElseIf} $4 == "]"
    IntOp $1 $1 - 1
  ${ElseIf} $4 == "["
    ${If} $5 == "1"
      StrCpy $6 ${LOGIN_ARRAY}
    ${Else}
      IntOp $1 $1 + 1
    ${EndIf}
  ${EndIf}
  StrCpy $5 "0"
  Goto login_byte
login_close:
  FileClose $0
login_done:
FunctionEnd

Function LoadExistingModeConfig
  StrCpy $Mode "personal"
  StrCpy $SharedPc "0"
  StrCpy $ServerUrl ""
  StrCpy $ServerPort "18877"
  StrCpy $LoginOrigins ""
  IfFileExists "$LOCALAPPDATA\RealMinute\Desktop\config\install-mode.json" 0 load_done
  ClearErrors
  FileOpen $0 "$LOCALAPPDATA\RealMinute\Desktop\config\install-mode.json" r
  IfErrors load_done
read_line:
  ClearErrors
  FileRead $0 $1
  IfErrors close_file
  Push $1
  Push "mode"
  Call ExtractJsonValue
  Pop $2
  ${If} $2 == "enterprise-connect"
    StrCpy $Mode "enterprise-connect"
  ${ElseIf} $2 == "personal"
    StrCpy $Mode "personal"
  ${EndIf}
  Push $1
  Push "shared_pc_account"
  Call ExtractJsonValue
  Pop $2
  ${If} $2 == "true"
    StrCpy $SharedPc "1"
  ${ElseIf} $2 == "false"
    StrCpy $SharedPc "0"
  ${EndIf}
  Push $1
  Push "server_url"
  Call ExtractJsonValue
  Pop $2
  ${If} $2 != ""
  ${AndIf} $2 != "null"
    StrCpy $ServerUrl $2
  ${EndIf}
  Push $1
  Push "server_port"
  Call ExtractJsonValue
  Pop $2
  ; Only a plain number round-trips through IntOp.
  IntOp $3 $2 + 0
  ${If} $3 == $2
  ${AndIf} $3 >= 1
  ${AndIf} $3 <= 65535
    Push $1
    Push '"$2"'
    Call StrContains
    Pop $3
    ${If} $3 == 0
      StrCpy $ServerPort $2
    ${EndIf}
  ${EndIf}
  Goto read_line
close_file:
  FileClose $0
  Call ReadLoginOrigins
load_done:
FunctionEnd

Function ValidateServerUrl
  Exch $R0
  Push $R1
  Push $R2
  Push $R3
  Push $R4
  Push $R5
  Push $R6
  Push $R7
  Push $R8

  ${If} $R0 == ""
    StrCpy $R1 "서버 주소를 입력해 주세요."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}

  StrLen $R2 $R0
  StrCpy $R3 0
ws_loop:
  ${If} $R3 >= $R2
    Goto ws_ok
  ${EndIf}
  StrCpy $R4 $R0 1 $R3
  ${If} $R4 == " "
  ${OrIf} $R4 == "$\t"
  ${OrIf} $R4 == "$\r"
  ${OrIf} $R4 == "$\n"
  ${OrIf} $R4 == ","
    StrCpy $R1 "서버 주소는 하나의 URL만 입력해 주세요."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}
  ${If} $R4 == "?"
  ${OrIf} $R4 == "#"
    StrCpy $R1 "서버 주소에는 쿼리나 프래그먼트를 넣을 수 없습니다."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}
  ${If} $R4 == "@"
    StrCpy $R1 "서버 주소에는 계정 정보를 포함할 수 없습니다."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}
  ${If} $R4 == "\"
  ${OrIf} $R4 == '"'
    StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}
  IntOp $R3 $R3 + 1
  Goto ws_loop
ws_ok:

  Push $R0
  Call AsciiLower
  Pop $R0

  StrCpy $R2 $R0 8
  StrCpy $R3 $R0 7
  ${If} $R2 == "https://"
    StrCpy $R5 "https"
    StrCpy $R6 $R0 "" 8
  ${ElseIf} $R3 == "http://"
    StrCpy $R5 "http"
    StrCpy $R6 $R0 "" 7
  ${Else}
    StrCpy $R1 "서버 주소는 https:// 또는 로컬 루프백(http://127.0.0.1, http://localhost)만 허용됩니다."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}

  ${If} $R6 == ""
    StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}

  StrLen $R2 $R6
  StrCpy $R3 0
slash_loop:
  ${If} $R3 >= $R2
    Goto slash_ok
  ${EndIf}
  StrCpy $R4 $R6 1 $R3
  ${If} $R4 == "/"
    IntOp $R7 $R3 + 1
    ${If} $R7 != $R2
      StrCpy $R1 "서버 주소에는 경로 없이 origin만 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
    StrCpy $R6 $R6 $R3
    Goto slash_ok
  ${EndIf}
  IntOp $R3 $R3 + 1
  Goto slash_loop
slash_ok:

  ${If} $R6 == ""
    StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}

  StrCpy $R7 ""
  StrCpy $R8 ""
  StrCpy $R4 $R6 1
  ${If} $R4 == "["
    StrLen $R2 $R6
    StrCpy $R3 0
v6_loop:
    ${If} $R3 >= $R2
      StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
    StrCpy $R4 $R6 1 $R3
    ${If} $R4 == "]"
      IntOp $R3 $R3 + 1
      StrCpy $R7 $R6 $R3
      StrCpy $R4 $R6 "" $R3
      ${If} $R4 != ""
        StrCpy $R2 $R4 1
        ${If} $R2 != ":"
          StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
          StrCpy $R0 ""
          Goto val_done
        ${EndIf}
        StrCpy $R8 $R4 "" 1
        ${If} $R8 == ""
          StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
          StrCpy $R0 ""
          Goto val_done
        ${EndIf}
      ${EndIf}
      Goto host_split_done
    ${EndIf}
    IntOp $R3 $R3 + 1
    Goto v6_loop
  ${Else}
    StrLen $R2 $R6
    StrCpy $R3 0
host_loop:
    ${If} $R3 >= $R2
      StrCpy $R7 $R6
      Goto host_split_done
    ${EndIf}
    StrCpy $R4 $R6 1 $R3
    ${If} $R4 == ":"
      StrCpy $R7 $R6 $R3
      IntOp $R3 $R3 + 1
      StrCpy $R8 $R6 "" $R3
      ${If} $R8 == ""
        StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
        StrCpy $R0 ""
        Goto val_done
      ${EndIf}
      Goto host_split_done
    ${EndIf}
    IntOp $R3 $R3 + 1
    Goto host_loop
  ${EndIf}
host_split_done:

  ${If} $R7 == ""
    StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
    StrCpy $R0 ""
    Goto val_done
  ${EndIf}

  ; ASCII only: Unicode NSIS FileWrite writes ANSI (CP_ACP), not UTF-8
  StrCpy $R4 $R7 1
  ${If} $R4 == "["
    StrLen $R2 $R7
    IntOp $R2 $R2 - 1
    StrCpy $R3 1
    StrCpy $R4 0
v6_char_loop:
    ${If} $R3 >= $R2
      Goto v6_char_done
    ${EndIf}
    Push $R0
    Push $R1
    StrCpy $R0 $R7 1 $R3
    ${If} $R0 == ":"
      StrCpy $R4 1
    ${EndIf}
    StrCpy $R1 "0123456789abcdef:."
    Push $R1
    Push $R0
    Call StrContains
    Pop $R0
    ${If} $R0 != 1
      Pop $R1
      Pop $R0
      StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
    Pop $R1
    Pop $R0
    IntOp $R3 $R3 + 1
    Goto v6_char_loop
v6_char_done:
    ${If} $R2 <= 1
    ${OrIf} $R4 != 1
      StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
  ${Else}
    StrLen $R2 $R7
    StrCpy $R3 0
host_char_loop:
    ${If} $R3 >= $R2
      Goto host_char_done
    ${EndIf}
    Push $R0
    Push $R1
    StrCpy $R0 $R7 1 $R3
    StrCpy $R1 "abcdefghijklmnopqrstuvwxyz0123456789-."
    Push $R1
    Push $R0
    Call StrContains
    Pop $R0
    ${If} $R0 != 1
      Pop $R1
      Pop $R0
      StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
    Pop $R1
    Pop $R0
    IntOp $R3 $R3 + 1
    Goto host_char_loop
host_char_done:
  ${EndIf}

  ${If} $R8 != ""
    StrLen $R2 $R8
    StrCpy $R3 0
port_loop:
    ${If} $R3 >= $R2
      Goto port_digits_ok
    ${EndIf}
    StrCpy $R4 $R8 1 $R3
    ${If} $R4 != "0"
    ${AndIf} $R4 != "1"
    ${AndIf} $R4 != "2"
    ${AndIf} $R4 != "3"
    ${AndIf} $R4 != "4"
    ${AndIf} $R4 != "5"
    ${AndIf} $R4 != "6"
    ${AndIf} $R4 != "7"
    ${AndIf} $R4 != "8"
    ${AndIf} $R4 != "9"
      StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
    IntOp $R3 $R3 + 1
    Goto port_loop
port_digits_ok:
strip_zero:
    StrCpy $R4 $R8 1
    StrLen $R2 $R8
    ${If} $R4 == "0"
    ${AndIf} $R2 > 1
      StrCpy $R8 $R8 "" 1
      Goto strip_zero
    ${EndIf}
    ${If} $R2 > 5
    ${OrIf} $R8 < 1
    ${OrIf} $R8 > 65535
      StrCpy $R1 "올바른 서버 주소(https://...)를 입력해 주세요."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
    ${If} $R5 == "https"
    ${AndIf} $R8 == 443
      StrCpy $R8 ""
    ${EndIf}
    ${If} $R5 == "http"
    ${AndIf} $R8 == 80
      StrCpy $R8 ""
    ${EndIf}
  ${EndIf}

  ${If} $R5 == "http"
    ${If} $R7 != "127.0.0.1"
    ${AndIf} $R7 != "localhost"
    ${AndIf} $R7 != "[::1]"
      StrCpy $R1 "서버 주소는 https:// 또는 로컬 루프백(http://127.0.0.1, http://localhost)만 허용됩니다."
      StrCpy $R0 ""
      Goto val_done
    ${EndIf}
  ${EndIf}

  StrCpy $R1 ""
  ${If} $R8 != ""
    StrCpy $R0 "$R5://$R7:$R8"
  ${Else}
    StrCpy $R0 "$R5://$R7"
  ${EndIf}

val_done:
  Pop $R8
  Pop $R7
  Pop $R6
  Pop $R5
  Pop $R4
  Pop $R3
  Pop $R2
  Push $R0
  Exch 2
  Pop $R0
  Push $R1
  Exch 1
  Pop $R1
  Exch
FunctionEnd

Function BuildLoginJson
  Push $R0
  Push $R1
  Push $R2
  Push $R3
  Push $R4
  StrCpy $LoginJson ""
  StrCpy $R4 ""
  StrLen $R0 $LoginOrigins
  ${If} $R0 > 500
    Goto login_invalid
  ${EndIf}
  StrCpy $R1 0
  StrCpy $R2 ""
login_split_loop:
  StrCpy $R3 $LoginOrigins 1 $R1
  ${If} $R3 == ","
  ${OrIf} $R1 >= $R0
login_trim_start:
    StrCpy $R3 $R2 1
    ${If} $R3 == " "
      StrCpy $R2 $R2 "" 1
      Goto login_trim_start
    ${EndIf}
login_trim_end:
    StrCpy $R3 $R2 1 -1
    ${If} $R3 == " "
      StrCpy $R2 $R2 -1
      Goto login_trim_end
    ${EndIf}
    ${If} $R2 != ""
      Push $R2
      Call ValidateServerUrl
      Pop $R2
      Pop $R3
      ${If} $R3 != ""
        Goto login_invalid
      ${EndIf}
      StrCpy $R3 $R2 8
      ${If} $R3 != "https://"
        Goto login_invalid
      ${EndIf}
      ${If} $LoginJson != ""
        StrCpy $LoginJson "$LoginJson, "
      ${EndIf}
      StrCpy $LoginJson '$LoginJson"$R2"'
    ${EndIf}
    ${If} $R1 >= $R0
      Goto login_split_done
    ${EndIf}
    StrCpy $R2 ""
  ${Else}
    StrCpy $R2 "$R2$R3"
  ${EndIf}
  IntOp $R1 $R1 + 1
  Goto login_split_loop
login_invalid:
  StrCpy $R4 "로그인 제공자 주소는 https:// 로 시작하는 주소만 경로 없이 입력해 주세요. 여러 개는 쉼표로 구분하며 모두 합쳐 500자까지 입력할 수 있습니다."
login_split_done:
  StrCpy $R0 $R4
  Pop $R4
  Pop $R3
  Pop $R2
  Pop $R1
  Exch $R0
FunctionEnd

Function ModePageUpdateState
  ${NSD_GetState} $RadioEnterprise $0
  ${If} $0 == ${BST_CHECKED}
    EnableWindow $LabelServer 1
    EnableWindow $TextServer 1
    EnableWindow $LabelLogin 1
    EnableWindow $TextLogin 1
    ${NSD_SetText} $LabelWarn "회의 내용은 운영자가 구성한 서버와 AI 제공자로 전송될 수 있습니다. 이 PC에 있던 회의는 그대로 보관됩니다."
  ${Else}
    EnableWindow $LabelServer 0
    EnableWindow $TextServer 0
    EnableWindow $LabelLogin 0
    EnableWindow $TextLogin 0
    ${NSD_SetText} $LabelWarn "기본은 음성과 회의 내용이 이 PC 밖으로 나가지 않습니다. 첫 설정에서 Google 전사를 켜면 음성이 Google로, AI 작성을 켜면 회의 글이 Google이나 Anthropic으로 전송됩니다."
  ${EndIf}
FunctionEnd

Function ModePageCreate
  nsDialogs::Create 1018
  Pop $Dialog
  ${If} $Dialog == error
    Abort
  ${EndIf}

  ${NSD_CreateLabel} 0 0 100% 9u "설치 모드를 선택하세요. 기존 회의와 설정은 유지됩니다."
  Pop $0

  ${NSD_CreateRadioButton} 0 11u 100% 10u "이 PC를 서버로 사용 (기본은 외부 전송 없음)"
  Pop $RadioPersonal
  ${NSD_OnClick} $RadioPersonal ModePageUpdateState

  ${NSD_CreateRadioButton} 0 21u 100% 10u "다른 서버에 접속 (운영자가 알려 준 서버 주소로 접속)"
  Pop $RadioEnterprise
  ${NSD_OnClick} $RadioEnterprise ModePageUpdateState

  ${NSD_CreateLabel} 14u 32u 100% 9u "서버 주소 (예: https://minutes.example)"
  Pop $LabelServer

  ${NSD_CreateText} 14u 41u 90% 12u "$ServerUrl"
  Pop $TextServer

  ${NSD_CreateLabel} 14u 54u 100% 9u "로그인 제공자 주소 (선택, 여러 개는 쉼표로 구분. 비우면 다른 주소로 이동 차단)"
  Pop $LabelLogin

  ${NSD_CreateText} 14u 63u 90% 12u "$LoginOrigins"
  Pop $TextLogin

  ${NSD_CreateLabel} 0 78u 100% 33u ""
  Pop $LabelWarn

  ${If} $Mode == "enterprise-connect"
    ${NSD_Check} $RadioEnterprise
  ${Else}
    ${NSD_Check} $RadioPersonal
  ${EndIf}

  Call ModePageUpdateState
  nsDialogs::Show
FunctionEnd

Function ModePageLeave
  ${NSD_GetState} $RadioEnterprise $0
  ${If} $0 == ${BST_CHECKED}
    StrCpy $Mode "enterprise-connect"
  ${Else}
    StrCpy $Mode "personal"
  ${EndIf}

  ${If} $Mode == "enterprise-connect"
    ${NSD_GetText} $TextServer $0
    Push $0
    Call ValidateServerUrl
    Pop $1
    Pop $2
    ${If} $2 != ""
      MessageBox MB_ICONEXCLAMATION "$2"
      Abort
    ${EndIf}
    StrCpy $ServerUrl $1
    ${NSD_GetText} $TextLogin $LoginOrigins
    Call BuildLoginJson
    Pop $2
    ${If} $2 != ""
      MessageBox MB_ICONEXCLAMATION "$2"
      Abort
    ${EndIf}
  ${Else}
    StrCpy $ServerUrl ""
  ${EndIf}
FunctionEnd

Function CheckAddresses
  ${If} $Mode == "enterprise-connect"
    Push $ServerUrl
    Call ValidateServerUrl
    Pop $1
    Pop $2
    ${If} $2 != ""
      MessageBox MB_ICONSTOP "$2" /SD IDOK
      Abort
    ${EndIf}
    StrCpy $ServerUrl $1
    Call BuildLoginJson
    Pop $2
    ${If} $2 != ""
      MessageBox MB_ICONSTOP "$2" /SD IDOK
      Abort
    ${EndIf}
  ${EndIf}
FunctionEnd

; A silent update has no page to correct an address on, so refuse before the app files are replaced.
Function CheckSilentAddresses
  ${If} ${Silent}
    Call CheckAddresses
  ${EndIf}
FunctionEnd

Function WriteModeConfig
  Call CheckAddresses
  CreateDirectory "$LOCALAPPDATA\RealMinute\Desktop\config"
  ClearErrors
  FileOpen $0 "$LOCALAPPDATA\RealMinute\Desktop\config\install-mode.json" w
  IfErrors write_fail
  FileWrite $0 "{$\r$\n"
  FileWrite $0 '  "schema": 1,$\r$\n'
  FileWrite $0 '  "mode": "$Mode",$\r$\n'
  ${If} $SharedPc == "1"
    FileWrite $0 '  "shared_pc_account": true,$\r$\n'
  ${Else}
    FileWrite $0 '  "shared_pc_account": false,$\r$\n'
  ${EndIf}
  FileWrite $0 '  "external_access": false,$\r$\n'
  ${If} $Mode == "enterprise-connect"
    FileWrite $0 '  "server_url": "$ServerUrl",$\r$\n'
    FileWrite $0 '  "login_origins": [$LoginJson],$\r$\n'
  ${Else}
    FileWrite $0 '  "server_url": null,$\r$\n'
  ${EndIf}
  FileWrite $0 '  "server_port": $ServerPort,$\r$\n'
  Call WriteDataDir
  FileWrite $0 "}$\r$\n"
  FileClose $0
  Return
write_fail:
  MessageBox MB_ICONSTOP "설치 모드 설정 파일을 저장할 수 없습니다. 폴더 권한을 확인하고 다시 시도하세요." /SD IDOK
  Abort
FunctionEnd

; CreateShortcut cannot write these properties, so reopen the link through the Windows Shell.
; PKEY_AppUserModel_ID is property 5 and PKEY_AppUserModel_ToastActivatorCLSID is property 26 of one set.
Function SetShortcutIdentity
  Exch $8
  Push $0
  Push $1
  Push $2
  Push $3
  Push $4
  Push $5
  Push $6
  System::Call 'ole32::CoCreateInstance(g "{00021401-0000-0000-C000-000000000046}", p 0, i 1, g "{000214F9-0000-0000-C000-000000000046}", *p .r1) i .r0'
  ${If} $0 != 0
    Goto identity_done
  ${EndIf}
  System::Call '$1->0(g "{0000010B-0000-0000-C000-000000000046}", *p .r2) i .r0'
  System::Call '$2->5(w r8, i 2) i .r0'
  ${If} $0 != 0
    Goto identity_release
  ${EndIf}
  System::Call '$1->0(g "{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}", *p .r3) i .r0'
  System::Call '*(g "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}", i 5) p .r4'
  System::Call '*(&w64 "${APP_ID}") p .r5'
  System::Call '*(&i2 31, &i2 0, &i2 0, &i2 0, p r5, p 0) p .r6'
  System::Call '$3->6(p r4, p r6) i .r0'
  System::Free $4
  System::Free $5
  System::Free $6
  System::Call '*(g "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}", i 26) p .r4'
  System::Call '*(g "${TOAST_CLSID}") p .r5'
  System::Call '*(&i2 72, &i2 0, &i2 0, &i2 0, p r5, p 0) p .r6'
  System::Call '$3->6(p r4, p r6) i .r0'
  System::Free $4
  System::Free $5
  System::Free $6
  System::Call '$3->7() i .r0'
  System::Call '$3->2()'
  System::Call '$2->6(w r8, i 1) i .r0'
identity_release:
  System::Call '$2->2()'
  System::Call '$1->2()'
identity_done:
  ${If} $0 != 0
    DetailPrint "알림 이름을 바로가기에 기록하지 못했습니다: $8"
  ${EndIf}
  Pop $6
  Pop $5
  Pop $4
  Pop $3
  Pop $2
  Pop $1
  Pop $0
  Pop $8
FunctionEnd

!macro CreateAppShortcut PATH
  CreateShortcut "${PATH}" "$INSTDIR\RealMinute.exe" "" "$INSTDIR\realminute.ico"
  Push "${PATH}"
  Call SetShortcutIdentity
!macroend

Function .onInit
  ${If} ${Silent}
    ${GetParameters} $0
    ClearErrors
    ${GetOptions} $0 "/ACCEPTLICENSE" $1
    ${If} ${Errors}
      SetErrorLevel 2
      Abort
    ${EndIf}
  ${EndIf}
  SetShellVarContext current
  Call CheckAppRunning
  Call LoadExistingModeConfig
  Call CheckSilentAddresses
  Call SaveExistingDataDir
FunctionEnd

Function un.onInit
  SetShellVarContext current
  Call un.CheckAppRunning
FunctionEnd

Section
  SetShellVarContext current
  Call CheckAppRunning
  SetOutPath "$INSTDIR"
  File /r "payload\*"
  ClearErrors
  ExecWait '"$INSTDIR\resources\app\bin\whisper-cli.exe" --help' $0
  IfErrors +2
  StrCmp $0 0 installed
  MessageBox MB_ICONSTOP "음성 인식 도구를 시작할 수 없습니다. Windows를 다시 시작하고 설치를 다시 시도하세요."
  Abort
installed:
  Call WriteModeConfig
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  !insertmacro CreateAppShortcut "$SMPROGRAMS\RealMinute.lnk"
  !insertmacro CreateAppShortcut "$DESKTOP\RealMinute.lnk"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\RealMinute" "DisplayName" "RealMinute"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\RealMinute" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\RealMinute" "Publisher" "${PUBLISHER}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\RealMinute" "UninstallString" '"$INSTDIR\Uninstall.exe"'
SectionEnd

Function un.RemoveLoginEntry
  ReadRegStr $0 HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_ID}"
  Push $0
  Push "$INSTDIR\RealMinute.exe"
  Call un.StrContains
  Pop $1
  ${If} $1 == 1
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${APP_ID}"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" "${APP_ID}"
  ${EndIf}
FunctionEnd

Section "Uninstall"
  Call un.CheckAppRunning
  Delete "$SMPROGRAMS\RealMinute.lnk"
  Delete "$DESKTOP\RealMinute.lnk"
  ; Windows keeps a separate CLSID tree for 32-bit programs, and the 64-bit app writes this key outside it.
  SetRegView 64
  ReadRegStr $0 HKCU "Software\Classes\CLSID\${TOAST_CLSID}\LocalServer32" ""
  ${If} $0 == "$INSTDIR\RealMinute.exe"
    DeleteRegKey HKCU "Software\Classes\CLSID\${TOAST_CLSID}"
  ${EndIf}
  SetRegView lastused
  Call un.RemoveLoginEntry
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\RealMinute"
  nsExec::Exec '"$SYSDIR\cmdkey.exe" /delete:RealMinute/desktop/gemini'
  Pop $0
  nsExec::Exec '"$SYSDIR\cmdkey.exe" /delete:RealMinute/desktop/postgres'
  Pop $0
  !include "remove.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
