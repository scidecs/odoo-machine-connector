@echo off
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% --version >nul 2>nul || (echo Python is not installed. Get it from python.org, tick "Add to PATH", then start this file again. & pause & exit /b 1)
if not exist packages_ok.txt (
  %PY% -m pip install -r requirements.txt && echo ok> packages_ok.txt
)
%PY% machine_program.py
pause
