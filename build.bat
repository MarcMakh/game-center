@echo off
rem Rebuild "Game Center.exe" from app.py.
rem Needs: py -3.13 with pyinstaller + pywebview (pythonnet, bottle, proxy_tools).
cd /d "%~dp0"
py -3.13 -m PyInstaller ^
  --onefile --windowed --name "Game Center" ^
  --icon "%~dp0night-pad.ico" ^
  --add-data "%~dp0index.html;." ^
  --add-data "%~dp0night-pad.ico;." ^
  --collect-all webview ^
  --collect-all pythonnet ^
  --collect-all clr_loader ^
  --distpath build_out --workpath build_tmp --specpath build_tmp ^
  --noconfirm --clean app.py
if errorlevel 1 (echo BUILD FAILED & pause & exit /b 1)
taskkill /IM "Game Center.exe" /F >nul 2>&1
copy /y "build_out\Game Center.exe" "Game Center.exe" >nul
rmdir /s /q build_tmp build_out 2>nul
echo Done — Game Center.exe updated.
pause
