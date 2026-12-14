@echo off
rem QuickTrim launcher: first run creates .venv and installs tkinterdnd2 / imageio-ffmpeg
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo Setting up for first run...
    py -3.10 -m venv .venv || python -m venv .venv
    ".venv\Scripts\python.exe" -m pip install -q tkinterdnd2 imageio-ffmpeg
)
start "" ".venv\Scripts\pythonw.exe" "%~dp0quick_trim.py" %1
