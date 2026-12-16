@echo off
chcp 65001 > nul
title Telegram Cloud Drive

cd /d "%~dp0"
echo Starting Telegram Cloud Drive...
python -u tg_drive.py

echo.
echo Press any key to exit...
pause