@echo off
cd /d "%~dp0"
if not exist debug mkdir debug
".venv\Scripts\python.exe" -B main.py observe > debug\observe.log 2>&1
