@echo off
cd /d "%~dp0"
set PORT=8800
py billing_app.py
pause
