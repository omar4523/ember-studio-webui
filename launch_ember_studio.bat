@echo off
title Ember Studio WebUI V2
cd /d "c:\video file\ember_studio"
echo Starting Ember Studio WebUI V2 on http://127.0.0.1:8765 ...
start "" http://127.0.0.1:8765
python -m uvicorn server:app --host 127.0.0.1 --port 8765
pause
