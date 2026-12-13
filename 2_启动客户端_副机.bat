@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo  软件KVM 客户端（被控制的电脑）
echo  请先在 config_client.json 里填 server_ip
echo ============================================
echo.
if exist "dist\kvm.exe" (
  dist\kvm.exe client config_client.json
) else (
  python kvm.py client config_client.json
)
pause
