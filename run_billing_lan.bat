@echo off
cd /d "%~dp0"
set HOST=0.0.0.0
set ALLOW_LAN=1
py billing_app.py
pause
