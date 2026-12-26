@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 双击重新建立知识库（重新解析全部文件；完成前旧索引照常可用）。需要管理员账号。
if not exist .venv\Scripts\python.exe goto novenv
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\kb_services.ps1 start
.venv\Scripts\python.exe -m meagent.kb rebuild
echo.
pause
exit /b 0

:novenv
echo 请先运行 start.bat 创建运行环境
pause
exit /b 1
