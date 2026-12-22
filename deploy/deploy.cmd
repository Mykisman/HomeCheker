@echo off
chcp 65001 >nul
title HomeChecker deploy
cd /d "%~dp0.."
rem Свіжа історія світла з GitHub (переноситься лише під час першого встановлення)
git pull --ff-only -q 2>nul
tar -czf "%TEMP%\homechecker.tgz" --exclude=__pycache__ HomeChecker/homechecker HomeChecker/tests HomeChecker/requirements.txt HomeChecker/data deploy || goto fail
scp "%TEMP%\homechecker.tgz" tsun:homechecker.tgz || goto fail
ssh -t tsun "sudo rm -rf ~/homechecker-src && mkdir ~/homechecker-src && tar -xzf ~/homechecker.tgz -C ~/homechecker-src && sudo bash ~/homechecker-src/deploy/setup.sh %*" || goto fail
pause
exit /b 0
:fail
echo.
echo Не завершено. Надішліть текст із цього вікна (секретів у ньому немає).
pause
exit /b 1
