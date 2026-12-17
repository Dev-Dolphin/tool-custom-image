@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

echo ============================================================
echo   BATCH IMAGE STUDIO - Build Windows Portable (.exe)
echo ============================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [LOI] Khong tim thay Python 3.12 tren may tinh nay.
    echo Hay cai Python 3.12 tu https://www.python.org/downloads/ (tich "Add Python to PATH")
    echo hoac dung GitHub Actions (.github/workflows/build-windows-exe.yml) de build tu dong.
    pause
    exit /b 1
)

if not exist ".venv-build" (
    echo [1/5] Dang tao moi truong ao .venv-build...
    python -m venv .venv-build
    if errorlevel 1 exit /b 1
)

call .venv-build\Scripts\activate.bat

echo [2/5] Dang cai dat thu vien dong goi (requirements-desktop.txt)...
python -m pip install --upgrade pip
pip install -r requirements-desktop.txt
if errorlevel 1 exit /b 1

echo [3/5] Dang tao icon Windows (.ico)...
python scripts\make_icon.py build\app_icon.ico
if errorlevel 1 exit /b 1

echo [4/5] Dang dong goi BatchImageStudio.exe bang PyInstaller...
pyinstaller BatchImageStudio.spec --noconfirm --clean
if errorlevel 1 exit /b 1

if not exist "dist\BatchImageStudio\models" mkdir "dist\BatchImageStudio\models"

(
echo ============================================================
echo   BATCH IMAGE STUDIO - Ban chay doc lap cho Windows (.exe)
echo ============================================================
echo.
echo 1. Bam dup vao file "BatchImageStudio.exe" de khoi dong.
echo    (Lan dau co the hien canh bao Windows SmartScreen -> bam "More info" -> "Run anyway".)
echo.
echo 2. Ung dung se tu dong mo giao dien tren trinh duyet (Chrome/Edge)
echo    va hien bieu tuong nho duoi khay he thong (System Tray, goc phai thanh Taskbar).
echo.
echo 3. Muon thoat hoan toan va giai phong RAM:
echo    Chuot phai vao bieu tuong Batch Image Studio duoi System Tray -> "Thoat hoan toan".
echo.
echo 4. Tach nen AI (rembg):
echo    Lan dau su dung, model AI (~176 MB) se tu tai 1 lan vao thu muc "models\"
echo    ben canh file .exe. Tu lan sau chay 100%% offline khong can mang.
echo    (Hoac chep san file .onnx vao thu muc "models\" de dung ngay.)
) > "dist\BatchImageStudio\HuongDanSuDung.txt"

echo [5/5] Dang chay kiem thu nhanh (.exe --smoke-test) va nen ZIP...
powershell -NoProfile -Command "$p = Start-Process -FilePath 'dist\BatchImageStudio\BatchImageStudio.exe' -ArgumentList '--smoke-test' -Wait -PassThru; exit $p.ExitCode"
if errorlevel 1 (
    echo [LOI] Kiem thu file .exe that bai! Xem log tai %LOCALAPPDATA%\BatchImageStudio\launcher.log
    exit /b 1
)

if exist "dist\BatchImageStudio-Windows-Portable.zip" del /f /q "dist\BatchImageStudio-Windows-Portable.zip"
powershell -NoProfile -Command "Compress-Archive -Path 'dist\BatchImageStudio\*' -DestinationPath 'dist\BatchImageStudio-Windows-Portable.zip' -Force"
if errorlevel 1 exit /b 1

echo.
echo ============================================================
echo   HOAN TAT! File san sang gui cho moi nguoi:
echo   - Thu muc chay : dist\BatchImageStudio\BatchImageStudio.exe
echo   - File nen ZIP : dist\BatchImageStudio-Windows-Portable.zip
echo ============================================================
pause
