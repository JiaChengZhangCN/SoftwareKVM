@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
title 软件KVM - 修复防火墙规则

net session >nul 2>&1
if not "%errorlevel%"=="0" (
    echo 正在请求管理员权限，请在弹窗中点"是"...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    if errorlevel 1 (
        echo.
        echo 提权失败：请右键本文件 - 以管理员身份运行。
        pause
    )
    exit /b
)

rem ---- 定位 kvm.exe ----
set "EXE=%LOCALAPPDATA%\SoftwareKVM\kvm.exe"
if not exist "!EXE!" set "EXE=%ProgramFiles%\SoftwareKVM\kvm.exe"
if not exist "!EXE!" set "EXE=%ProgramFiles(x86)%\SoftwareKVM\kvm.exe"
if not exist "!EXE!" (
    echo 未在默认位置找到 kvm.exe，请粘贴完整路径后回车：
    set /p "EXE=路径: "
)
if not exist "!EXE!" (
    echo.
    echo 找不到程序：!EXE!
    pause
    exit /b 1
)
for %%I in ("!EXE!") do set "INSTDIR=%%~dpI"

rem ---- 从 config.json 读取端口，读不到用 9999 ----
set "PORT=9999"
if exist "!INSTDIR!config.json" (
    for /f %%p in ('powershell -NoProfile -Command "try{(Get-Content -LiteralPath '!INSTDIR!config.json' -Raw ^| ConvertFrom-Json).port}catch{9999}"') do set "PORT=%%p"
)
echo.
echo 目标程序：!EXE!
echo 监听端口：!PORT!
echo.

netsh advfirewall firewall delete rule name="SoftwareKVM-In" >nul 2>&1
netsh advfirewall firewall add rule name="SoftwareKVM-In" dir=in action=allow program="!EXE!" enable=yes profile=any remoteip=localsubnet

netsh advfirewall firewall delete rule name="SoftwareKVM-TCP" >nul 2>&1
netsh advfirewall firewall add rule name="SoftwareKVM-TCP" dir=in action=allow protocol=TCP localport=!PORT! enable=yes profile=any remoteip=localsubnet

echo.
netsh advfirewall firewall show rule name="SoftwareKVM-In" >"%TEMP%\kvm_fw_check.txt" 2>&1
if "%errorlevel%"=="0" (
    echo 完成：防火墙规则已生效，仅允许本地子网访问。
    echo 副机现在应该可以连上了。
) else (
    echo 失败：规则未生效，请把上面的报错内容发给我。
)
echo.
pause
