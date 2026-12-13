@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo  软件KVM 服务端（物理鼠标键盘所在的电脑）
echo  对端请运行 2_启动客户端_副机.bat
echo  紧急解锁: Ctrl + Alt + Shift + End
echo ============================================
echo.
if exist "dist\kvm.exe" (
  dist\kvm.exe server config_server.json
) else (
  python kvm.py server config_server.json
)
pause
