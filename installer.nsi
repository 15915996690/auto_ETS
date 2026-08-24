; =====================================================================
; NSIS 安装脚本 - E听说小助手 (Auto_ETS)
; =====================================================================
; 编译方式：
;   makensis installer.nsi
; 输出：
;   auto_ets_installer_setup.exe
;
; 前置条件：
;   1. 已通过 PyInstaller 生成 dist/e_assistant/ 目录
;   2. 该目录内包含 assets/, drivers/, runtime/ 子目录及主程序 exe
;
; 编码说明：
;   本文件保存为 UTF-8 with BOM（NSIS 3.x 支持 Unicode）。
;   中文显示名通过 ${APP_NAME} 宏统一管理，内部注册表键值使用英文 ID。
; =====================================================================

!define APP_NAME "E听说小助手"
!define APP_VERSION "2.2.0"
!define APP_PUBLISHER "Auto_ETS"
!define APP_EXE "e_assistant.exe"
!define APP_URL "https://github.com/Auto_ETS/auto_ets"
; 注册表卸载键（使用英文 ID 避免中文路径引发兼容性问题）
!define APP_REGKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Auto_ETS"

; ---------------------------------------------------------------------
; 基本安装包信息
; ---------------------------------------------------------------------
Name "${APP_NAME}"
OutFile "auto_ETS_setup.exe"
InstallDir "$PROGRAMFILES64\E听说小助手"
InstallDirRegKey HKLM "${APP_REGKEY}" "InstallDir"
RequestExecutionLevel admin      ; 需管理员权限：安装驱动 + 写 HKLM
ShowInstDetails show             ; 显示安装详情
ShowUnInstDetails show
Unicode True                     ; 启用 Unicode 支持（NSIS 3.x）
SetCompressor lzma              ; 非固实压缩，避免长时间占用未完成安装包

!include "LogicLib.nsh"
!include "nsDialogs.nsh"

Var StartMenuShortcut
Var DesktopShortcut
Var StartMenuCheckbox
Var DesktopCheckbox

; ---------------------------------------------------------------------
; 安装页面顺序
; ---------------------------------------------------------------------
LicenseData "LICENSE.txt"
Page license                     ; 安装协议页，必须同意后继续
Page directory                   ; 安装目录选择页
Page custom CreateShortcutPage LeaveShortcutPage
Page instfiles                   ; 安装进度页

; ---------------------------------------------------------------------
; 卸载页面顺序
; ---------------------------------------------------------------------
UninstPage uninstConfirm         ; 卸载确认页
UninstPage instfiles             ; 卸载进度页

; ---------------------------------------------------------------------
; 快捷方式选项页
; ---------------------------------------------------------------------
Function CreateShortcutPage
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}
  ${NSD_CreateCheckbox} 0 20u 100% 12u "创建开始菜单快捷方式"
  Pop $StartMenuCheckbox
  ${NSD_SetState} $StartMenuCheckbox ${BST_CHECKED}
  ${NSD_CreateCheckbox} 0 40u 100% 12u "创建桌面快捷方式"
  Pop $DesktopCheckbox
  ${NSD_SetState} $DesktopCheckbox ${BST_UNCHECKED}
  nsDialogs::Show
FunctionEnd

Function LeaveShortcutPage
  ${NSD_GetState} $StartMenuCheckbox $StartMenuShortcut
  ${NSD_GetState} $DesktopCheckbox $DesktopShortcut
FunctionEnd

; ---------------------------------------------------------------------
; 检查 Tesseract OCR 是否已安装
; ---------------------------------------------------------------------
Function IsTesseractInstalled
  ClearErrors
  IfFileExists "$PROGRAMFILES64\Tesseract-OCR\tesseract.exe" installed
  IfFileExists "$PROGRAMFILES\Tesseract-OCR\tesseract.exe" installed
  IfFileExists "$WINDIR\System32\tesseract.exe" installed
  ReadRegStr $1 HKLM "SOFTWARE\Tesseract-OCR" "InstallDir"
  IfFileExists "$1\tesseract.exe" installed
  ReadRegStr $1 HKLM "SOFTWARE\WOW6432Node\Tesseract-OCR" "InstallDir"
  IfFileExists "$1\tesseract.exe" installed
  StrCpy $0 "0"
  Return
installed:
  StrCpy $0 "1"
FunctionEnd

; ---------------------------------------------------------------------
; 安装区段
; ---------------------------------------------------------------------
Section "Install" SEC01
  SetOutPath "$INSTDIR"
  ; 释放 PyInstaller 输出的整个目录（含主程序、_internal 依赖和资源）
  File /r "dist\e_assistant\*.*"

  ; ----- Tesseract OCR：已安装则跳过，否则静默安装 -----
  Call IsTesseractInstalled
  StrCmp $0 "1" tesseract_already_installed
  DetailPrint "未检测到 Tesseract OCR，正在静默安装..."
  ExecWait '"$INSTDIR\_internal\drivers\tesseract-ocr-w64-setup-5.4.0.20240606.exe" /S' $0
  DetailPrint "Tesseract 安装返回码: $0"
  Goto tesseract_check_done

tesseract_already_installed:
  DetailPrint "已检测到 Tesseract OCR，跳过安装"

tesseract_check_done:

  ; ----- 按用户选择创建开始菜单快捷方式 -----
  ${If} $StartMenuShortcut == ${BST_CHECKED}
    CreateDirectory "$SMPROGRAMS\${APP_NAME}"
    CreateShortCut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" \
                   "$INSTDIR\${APP_EXE}" \
                   "" \
                   "$INSTDIR\_internal\assets\icon.ico"
  ${EndIf}

  ; ----- 按用户选择创建桌面快捷方式 -----
  ${If} $DesktopShortcut == ${BST_CHECKED}
    CreateShortCut "$DESKTOP\${APP_NAME}.lnk" \
                   "$INSTDIR\${APP_EXE}" \
                   "" \
                   "$INSTDIR\_internal\assets\icon.ico"
  ${EndIf}

  ; ----- 写入卸载注册表项（HKLM，供"应用和功能"列表识别）-----
  WriteRegStr HKLM "${APP_REGKEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKLM "${APP_REGKEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKLM "${APP_REGKEY}" "InstallDir" "$INSTDIR"
  WriteRegStr HKLM "${APP_REGKEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKLM "${APP_REGKEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr HKLM "${APP_REGKEY}" "DisplayIcon" "$INSTDIR\_internal\assets\icon.ico"
  WriteRegStr HKLM "${APP_REGKEY}" "URLInfoAbout" "${APP_URL}"
  WriteRegDWORD HKLM "${APP_REGKEY}" "NoModify" 1   ; 禁用"修改"按钮
  WriteRegDWORD HKLM "${APP_REGKEY}" "NoRepair" 1   ; 禁用"修复"按钮

  ; ----- 创建卸载程序 -----
  WriteUninstaller "$INSTDIR\uninstall.exe"
SectionEnd

; ---------------------------------------------------------------------
; 卸载区段
; ---------------------------------------------------------------------
Section "Uninstall"
  ; ----- 删除卸载程序自身 -----
  Delete "$INSTDIR\uninstall.exe"

  ; ----- 删除桌面快捷方式 -----
  Delete "$DESKTOP\${APP_NAME}.lnk"

  ; ----- 删除开始菜单条目 -----
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"

  ; ----- 删除安装目录（含主程序及所有资源）-----
  RMDir /r "$INSTDIR"

  ; ----- 删除卸载注册表项 -----
  DeleteRegKey HKLM "${APP_REGKEY}"
SectionEnd
