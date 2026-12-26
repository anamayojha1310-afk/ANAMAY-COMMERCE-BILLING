@echo off
setlocal
cd /d "%~dp0"
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set STAMP=%%i
set DEST=pre-upgrade-backup-%STAMP%
mkdir "%DEST%" 2>nul
if exist billing.db copy /y billing.db "%DEST%\billing.db" >nul
if exist shops xcopy shops "%DEST%\shops\" /E /I /H /Y >nul
if exist backup xcopy backup "%DEST%\backup\" /E /I /H /Y >nul
echo Existing business data copied to: %DEST%
echo Keep this folder safe until the upgraded app is verified.
pause
