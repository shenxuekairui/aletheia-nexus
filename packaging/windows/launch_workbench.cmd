@echo off
setlocal
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "PYTHONPATH="
set "PYTHONHOME="
set "VIRTUAL_ENV="
set "PYTHONUSERBASE="
set "PYTHONUTF8=1"
set "TESSDATA_PREFIX=%APP_DIR%\tesseract\tessdata"
set "PATH=%APP_DIR%\python;%APP_DIR%\poppler\Library\bin;%APP_DIR%\tesseract;%PATH%"
"%APP_DIR%\python\python.exe" -B -m aletheia_nexus.ui_cli %*
endlocal & exit /b %ERRORLEVEL%
