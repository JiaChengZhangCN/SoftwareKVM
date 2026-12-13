@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "dist\kvm.exe" (
  dist\kvm.exe selftest
) else (
  python kvm.py selftest
)
pause
