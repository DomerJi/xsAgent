@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 双击增量更新知识库（只处理新增、修改、删除的文件；还没有建过索引时自动首次建立）。需要管理员账号。
if not exist .venv\Scripts\python.exe goto novenv
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\kb_services.ps1 start
.venv\Scripts\python.exe -m meagent.kb update
echo.
pause
exit /b 0

:novenv
echo 请先运行 start.bat 创建运行环境
pause
exit /b 1
