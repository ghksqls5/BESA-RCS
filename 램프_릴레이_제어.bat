@echo off
rem BESA 램프 릴레이 제어 프로그램 (더블클릭 실행). 램프 서버(8000)가 켜져 있어야 함.
start "" "%~dp0server\venv\Scripts\pythonw.exe" "%~dp0server\relay_tool.py" %*
