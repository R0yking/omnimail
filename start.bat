@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 OmniMail 全邮汇多邮箱聚合工作台...
start "" http://127.0.0.1:8765
python server.py
pause
