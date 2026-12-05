@echo off
cd /d "%~dp0"

git config user.name shunpe
git config user.email shunuehara888@gmail.com

echo [1/3] commit
git add -A
git commit -m update

echo [2/3] pull
git pull --rebase origin main

echo [3/3] push
git push origin main

echo.
pause
