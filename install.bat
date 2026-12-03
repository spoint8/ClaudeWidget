@echo off
title ClaudeWidget installer
cd /d "%~dp0"

echo [1/4] Checking Python...
where python >nul 2>nul
if errorlevel 1 goto nopython
python --version

echo.
echo [2/4] Installing packages...
python -m pip install -r requirements.txt
if errorlevel 1 goto pipfail

echo.
echo [3/4] Adding to Windows startup...
python claude_widget.py --install-startup

echo.
echo [4/4] Starting ClaudeWidget in background...
start "" pythonw "%~dp0claude_widget.py"
echo Done. The widget appears at the bottom-right corner.
echo Drag it anywhere with the left mouse button. Right-click for menu.
echo This window will close in 3 seconds...
timeout /t 3 >nul
exit /b 0

:nopython
echo.
echo ERROR: Python not found.
echo Install Python 3.9+ from https://www.python.org/downloads/
echo and CHECK "Add python.exe to PATH" during install.
goto end

:pipfail
echo.
echo ERROR: package install failed. See messages above.
goto end

:end
echo.
pause
