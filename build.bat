@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"

echo ============================================
echo   软件KVM 构建脚本
echo ============================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 未找到 python，请先安装 Python 3.8+ 并加入 PATH。
    pause
    exit /b 1
)

python -c "import PyInstaller" >nul 2>&1
if errorlevel 1 (
    echo [提示] 正在安装 PyInstaller ...
    python -m pip install pyinstaller
    if errorlevel 1 (
        echo [错误] PyInstaller 安装失败。
        pause
        exit /b 1
    )
)

echo [1/3] 生成图标 icon.ico ...
python make_icon.py
if errorlevel 1 goto :fail

echo [2/3] 打包 payload\kvm.exe（单文件、无控制台、内置设置向导）...
python -m PyInstaller --noconfirm --clean --onefile --windowed --name kvm ^
    --icon icon.ico --add-data "wizard.ps1;." --distpath payload --workpath build kvm.py
if errorlevel 1 goto :fail

echo [3/3] 打包 软件KVM安装包.exe ...
python -m PyInstaller --noconfirm --onefile --windowed --name KVM-Setup ^
    --icon icon.ico --add-data "wizard.ps1;." --add-data "payload;payload" ^
    --distpath setup_dist --workpath build_setup installer.py
if errorlevel 1 goto :fail

copy /y setup_dist\KVM-Setup.exe 软件KVM安装包.exe >nul
echo.
echo [完成] 输出：软件KVM安装包.exe
echo        便携版：payload\kvm.exe
pause
exit /b 0

:fail
echo.
echo [失败] 构建中断，请查看上方错误信息。
pause
exit /b 1
