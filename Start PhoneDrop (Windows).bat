@echo off
title PhoneDrop
cd /d "%~dp0"
where py >nul 2>nul && (py -3 phonedrop.py %* & goto end)
python --version >nul 2>nul && (python phonedrop.py %* & goto end)
echo PhoneDrop needs Python. Install it from https://www.python.org/downloads/ and start this again.
:end
pause
