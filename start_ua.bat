@echo off
chcp 65001 >nul
title MEXC AI — Реальні дані та чесний бектест v26.8 (UA)
cd /d "%~dp0"
echo Запуск локального сервера на http://127.0.0.1:8788 ...
start "" http://127.0.0.1:8788
python web/server.py
pause
