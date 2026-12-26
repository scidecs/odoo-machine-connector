@echo off
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% --version >nul 2>nul || (echo Python is not installed. Get it from python.org, tick "Add to PATH", then start this file again. & pause & exit /b 1)
rem Install the packages the first time, and again when an update brings another list
fc /b requirements.txt packages_ok.txt >nul 2>nul || (
  %PY% -m pip install -r requirements.txt && copy /y requirements.txt packages_ok.txt >nul
)
%PY% machine_program.py
pause
