@echo off
setlocal
set "PYTHONUTF8=1"
cd /d "%~dp0"
set "research_python=D:\miniforge3\envs\quant\python.exe"
if not exist "%research_python%" set "research_python=%~dp0work\market-signal-venv\Scripts\python.exe"
if not exist "%research_python%" set "research_python=%~dp0.venv\Scripts\python.exe"
if not exist "%research_python%" (
    echo Python environment not found. See README.md for setup.
    exit /b 1
)
if "%~1"=="" (
    "%research_python%" -m market_signal --help
) else (
    "%research_python%" -m market_signal %*
)
exit /b %errorlevel%
