@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" scripts\locker_demo.py --close %*
echo.
pause
