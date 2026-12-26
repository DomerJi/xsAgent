@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 双击重设超级管理员（root）密码——忘记密码时使用，只能在这台电脑上运行。
if not exist .venv\Scripts\python.exe goto novenv
.venv\Scripts\python.exe -m meagent.migrate
.venv\Scripts\python.exe -m meagent.auth.reset_root
echo.
pause
exit /b 0

:novenv
echo 请先运行 start.bat 创建运行环境
pause
exit /b 1
