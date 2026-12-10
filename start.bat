@echo off
chcp 65001 >nul
title SCUM Mod Launcher
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Не найден Python. Установите его с https://www.python.org/downloads/
    echo При установке включите галочку "Add python.exe to PATH".
    pause
    exit /b 1
)

python scum_launcher.py
if errorlevel 1 pause
