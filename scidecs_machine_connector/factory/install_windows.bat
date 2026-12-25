@echo off
rem Run as administrator, after start.bat has worked once. The program then starts with Windows, before anyone signs in.
cd /d "%~dp0"
for /f "delims=" %%i in ('python -c "import sys; print(sys.executable)"') do set PYEXE=%%i
if "%PYEXE%"=="" (echo Python was not found for this user. & pause & exit /b 1)
schtasks /create /f /tn "Scidecs Machine Connector" /sc onstart /ru SYSTEM /tr "\"%PYEXE%\" \"%~dp0machine_program.py\"" || (echo Right-click this file and choose Run as administrator. & pause & exit /b 1)
schtasks /run /tn "Scidecs Machine Connector"
echo Installed. To remove it: schtasks /delete /tn "Scidecs Machine Connector"
pause
