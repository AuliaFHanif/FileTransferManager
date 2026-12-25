@echo off
setlocal
pushd "%~dp0"
title PhoneSync CLI
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Sync-PhoneMedia.ps1" %*
set RC=%ERRORLEVEL%
if "%~1"=="" (
  echo.
  if "%RC%"=="0" (echo Finished OK.) else (echo Finished with exit code %RC%.)
  pause
) else (
  if not "%RC%"=="0" echo [exit code %RC%]
)
popd
endlocal
