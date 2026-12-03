@echo off
title Build ClaudeWidget.exe
cd /d "%~dp0"

echo [1/3] Installing build tools...
python -m pip install --upgrade pyinstaller psutil pywin32 nvidia-ml-py pystray pillow
if errorlevel 1 goto fail

echo.
echo [2/3] Building ClaudeWidget.exe (takes about 1 minute)...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name ClaudeWidget --icon claude_widget.ico ^
  --hidden-import pynvml --hidden-import pythoncom --hidden-import win32com.client ^
  --hidden-import pystray._win32 ^
  claude_widget.py
if errorlevel 1 goto fail

echo.
echo [3/3] Cleaning up...
copy /y "dist\ClaudeWidget.exe" "%~dp0ClaudeWidget.exe" >nul
rmdir /s /q build >nul 2>nul
rmdir /s /q dist >nul 2>nul
del /q ClaudeWidget.spec >nul 2>nul

echo.
echo ============================================================
echo  Done!  ClaudeWidget.exe is in this folder:
echo  %~dp0ClaudeWidget.exe
echo  Copy it anywhere and double-click to run. No Python needed.
echo ============================================================
goto end

:fail
echo.
echo ERROR: build failed. Please screenshot the messages above.

:end
echo.
pause
