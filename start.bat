@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title Agent
rem Windows 一键启动：双击运行。没有 Python 3.10+ 时自动用 uv 下载到用户目录（不需要管理员权限）。
rem 命令的系统级沙箱只在 macOS 上有，Windows 上只做静态检查。
rem 本文件必须是 CRLF 换行，否则 cmd 找不到 goto 标签。

set "UV="
where uv >nul 2>nul && set "UV=uv"
if not defined UV if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV=%USERPROFILE%\.cargo\bin\uv.exe"

rem 从 macOS 拷过来的 .venv 或版本太旧的虚拟环境都不能用，直接重建
if exist .venv\Scripts\python.exe call :check_venv
if exist .venv if not exist .venv\Scripts\python.exe rmdir /s /q .venv
if exist .venv\Scripts\python.exe goto deps

rem 1. 找 Python 3.10+。会实际运行一次，排除 Windows 自带的「应用商店占位 python.exe」
set "PY="
call :try_py py -3
if not defined PY call :try_py python
if not defined PY call :try_py python3
if not defined PY for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
  if not defined PY call :try_py "%%~d\python.exe"
)
if defined PY goto mkvenv
if defined UV goto uvvenv

echo.
echo 没有找到 Python 3.10 或更新的版本。
echo 可以自动安装 uv，并用它下载 Python 3.12 到你的用户目录（不需要管理员权限）。
choice /c YN /m "是否自动安装"
if errorlevel 2 goto manual

echo 正在安装 uv...
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; irm https://astral.sh/uv/install.ps1 | iex"
if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV=%USERPROFILE%\.cargo\bin\uv.exe"
if defined UV goto uvvenv

where winget >nul 2>nul || goto manual
echo uv 安装失败，改用 Windows 自带的 winget 安装 Python 3.12...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :try_py "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if defined PY goto mkvenv
goto manual

:uvvenv
echo 第一次运行：下载 Python 3.12 并创建虚拟环境...
"%UV%" venv --seed --python 3.12 .venv
if errorlevel 1 goto uvfail
goto deps

:mkvenv
echo 第一次运行：创建虚拟环境...
%PY% -m venv .venv
if errorlevel 1 goto fail

rem 2. 依赖：requirements.txt 有变化才重新安装。
rem    不用 requirements.lock.txt：它来自 macOS，含需要 C++ 编译器的 llama-cpp-python
:deps
fc /b requirements.txt .venv\.installed-requirements.txt >nul 2>nul && goto config
echo 安装依赖（第一次需要几分钟）...
.venv\Scripts\python.exe -m pip --version >nul 2>nul || .venv\Scripts\python.exe -m ensurepip -q
.venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -r requirements.txt
if not errorlevel 1 goto deps_ok
echo 从默认源安装失败，改用清华镜像重试...
.venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
if errorlevel 1 goto fail
:deps_ok
copy /y requirements.txt .venv\.installed-requirements.txt >nul

rem 3. 配置：没有就从模板复制。API Key 由管理员登录后在「模型设置」里填写
:config
if exist config.local.env goto port
copy config.example.env config.local.env >nul
echo 还没有配置大模型：用管理员登录后，在弹出的「模型设置」里填写。

rem 4. 端口：环境变量 PORT 优先，其次 config.local.env，默认 8000
:port
if not defined PORT for /f "tokens=1,* delims==" %%a in ('findstr /b /c:"PORT=" config.local.env 2^>nul') do set "PORT=%%b"
if not defined PORT set "PORT=8000"
set "PORT=%PORT: =%"
netstat -ano | findstr /r /c:"0.0.0.0:%PORT% .*LISTENING" /c:"127.0.0.1:%PORT% .*LISTENING" >nul
if errorlevel 1 goto run
echo 服务已经在运行：http://127.0.0.1:%PORT%/
start "" http://127.0.0.1:%PORT%/
timeout /t 3 >nul
exit /b 0

:run
.venv\Scripts\python.exe -m meagent.migrate
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\kb_services.ps1 start
if errorlevel 1 echo （知识库暂不可用，其他功能不受影响）
start "" cmd /c "timeout /t 4 >nul & start http://127.0.0.1:%PORT%/"
echo 启动服务：http://127.0.0.1:%PORT%/   （关闭这个窗口即停止）
echo 手机连同一个 WiFi 后，点页面右上角「连接」扫码打开。
.venv\Scripts\python.exe -m uvicorn meagent.api:app --host 0.0.0.0 --port %PORT%
pause
exit /b 0

:manual
echo.
echo 请从 https://www.python.org/downloads/ 安装 Python 3.12，
echo 安装第一页一定要勾选 "Add python.exe to PATH"，装好后重新双击 start.bat。
start "" https://www.python.org/downloads/
pause
exit /b 1

:uvfail
echo.
echo 下载 Python 失败（通常是网络连不上 GitHub）。可以：
echo   1. 重试几次；或
echo   2. 按下面的提示手动安装 Python 后重新双击 start.bat。
goto manual

:fail
echo.
echo 安装失败，请把上面的报错截图发给管理员。
pause
exit /b 1

:try_py
%* -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul && set "PY=%*"
exit /b 0

:check_venv
.venv\Scripts\python.exe -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 rmdir /s /q .venv
exit /b 0
