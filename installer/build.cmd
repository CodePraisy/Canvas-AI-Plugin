@echo off
rem Builds "Canvas AI Plugin Setup.exe" (Windows) with PyInstaller. Needs uv.
setlocal
cd /d "%~dp0.."
set "ROOT=%CD%"
uv run --quiet --python 3.12 --with pyinstaller pyinstaller --noconfirm --clean --onefile --console ^
  --name "Canvas AI Plugin Setup" --add-data "%ROOT%\shared;shared" ^
  --distpath "%ROOT%" --workpath "%TEMP%\canvas-ai-build" --specpath "%TEMP%\canvas-ai-build" ^
  "%ROOT%\installer\setup_app.py"
