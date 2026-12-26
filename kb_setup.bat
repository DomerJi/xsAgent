@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 双击安装知识库组件（Elasticsearch、BGE-M3 模型、Gemma 3 4B 模型、llama-cpp-python），对应 macOS 的 kb_setup.command
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\kb_setup.ps1
echo.
pause
