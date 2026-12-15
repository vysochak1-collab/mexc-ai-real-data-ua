#!/usr/bin/env bash
cd "$(dirname "$0")"
echo "Запуск локального сервера на http://127.0.0.1:8788 ..."
(sleep 1 && (xdg-open http://127.0.0.1:8788 || open http://127.0.0.1:8788)) >/dev/null 2>&1 &
python3 web/server.py
