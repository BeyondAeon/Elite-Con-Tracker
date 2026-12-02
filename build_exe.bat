@echo off
rem Builds a standalone EliteConstructionTracker.exe (needs Python 3 on PATH as "py").
py -m pip install --upgrade pyinstaller
py -m PyInstaller --onefile --windowed --name EliteConstructionTracker elite_tracker.py
echo.
echo Done. The exe is in the dist folder. config.json is created next to the exe when you save Settings.
pause
