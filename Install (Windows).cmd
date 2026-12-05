@echo off
setlocal
title Canvas AI Plugin setup
cd /d "%~dp0"
set "APPDIR=%USERPROFILE%\.canvas_mcp"
set "VENV=%APPDIR%\venv"
set "PY=%VENV%\Scripts\python.exe"

echo ================================================================
echo  Canvas AI Plugin: gives Claude / ChatGPT your Canvas + Gradescope
echo ================================================================
echo.

set "UV=uv"
where uv >nul 2>nul && goto have_uv
set "UV=%USERPROFILE%\.local\bin\uv.exe"
if exist "%UV%" goto have_uv
echo Installing uv, a small Python installer from astral.sh ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
if not exist "%UV%" goto fail

:have_uv
echo Setting up Python in %VENV% ...
if not exist "%PY%" "%UV%" venv --quiet --python 3.12 "%VENV%" || goto fail
"%UV%" pip install --quiet --python "%PY%" --reinstall-package canvas-mcp ./shared || goto fail
echo.
"%PY%" -m canvas_mcp install || goto fail
echo.
pause
exit /b 0

:fail
echo.
echo Setup did not finish. Read the messages above, then run this installer again.
pause
exit /b 1
