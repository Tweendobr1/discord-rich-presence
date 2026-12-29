@echo off
cd /d "%~dp0"
python -c "import pypresence, pystray, PIL" >nul 2>&1
if errorlevel 1 (
    echo Installing dependencies...
    python -m pip install -r requirements.txt
)
python rich_presence.py
if errorlevel 1 pause
