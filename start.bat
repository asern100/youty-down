@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -c "import sys, os; sys.path.insert(0, os.path.abspath('libs')); import yt_dlp" 2>nul
if errorlevel 1 (
    echo Installing yt-dlp...
    python -m pip install -r requirements.txt --target libs
)
echo Starting youty-down at http://127.0.0.1:8787 ...
python app.py
pause
