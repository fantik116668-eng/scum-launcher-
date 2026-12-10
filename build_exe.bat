@echo off
chcp 65001 >nul
title SCUM Mod Launcher - сборка exe
cd /d "%~dp0"

echo Устанавливаю PyInstaller (один раз)...
python -m pip install --upgrade pyinstaller || goto :error

echo Собираю SCUMLauncher.exe...
python -m PyInstaller --noconfirm --onefile --windowed --name SCUMLauncher ^
    --add-data "README.md;." scum_launcher.py || goto :error

echo.
echo Готово. Файл: dist\SCUMLauncher.exe
pause
exit /b 0

:error
echo.
echo Сборка не удалась. Проверьте, что установлен Python 3.8+ с сайта python.org
echo и галочка "Add python.exe to PATH" была включена при установке.
pause
exit /b 1
