@echo off
rem Windows：双击关闭服务（结束监听本服务端口的进程，并停止知识库的 Elasticsearch）。
chcp 65001 >nul
cd /d "%~dp0"
if exist scripts\kb_services.ps1 powershell -NoProfile -ExecutionPolicy Bypass -File scripts\kb_services.ps1 stop
if "%PORT%"=="" for /f "tokens=1,* delims==" %%a in ('findstr /b /c:"PORT=" config.local.env 2^>nul') do set "PORT=%%b"
if "%PORT%"=="" set PORT=8000
set "PORT=%PORT: =%"
set FOUND=
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"0.0.0.0:%PORT% .*LISTENING" /c:"127.0.0.1:%PORT% .*LISTENING"') do (
  set FOUND=1
  taskkill /PID %%p /T /F >nul 2>nul
)
if defined FOUND (echo 服务已关闭。) else (echo 服务没有在运行。)
timeout /t 2 >nul
