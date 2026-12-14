@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [ERRO] Ambiente .venv nao encontrado. Execute iniciar_windows.bat primeiro.
    exit /b 1
)
".venv\Scripts\python.exe" -c "import sys; assert sys.version_info[:2] == (3,11), 'Python 3.11 necessario'"
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" sync_sources.py --index
exit /b %errorlevel%
