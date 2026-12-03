@echo off
REM 静默运行 IPv6 DDNS 更新脚本（供 Windows 任务计划程序调用）
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ipv6_ddns.ps1"
