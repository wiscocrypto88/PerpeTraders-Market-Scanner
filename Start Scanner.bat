@echo off
title Market Scanner
cd /d "%~dp0"
echo Starting Market Scanner on http://127.0.0.1:8797
echo Keep this window open. Close it (or press Ctrl+C) to stop the scanner.
start "" "http://127.0.0.1:8797"
python -I scanner.py
pause
