@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul && goto use_pythonw
where pyw >nul 2>nul && goto use_pyw
where python >nul 2>nul && goto use_python
echo Python 3 was not found. Install it from https://www.python.org (tick "Add python.exe to PATH") and try again.
pause
exit /b 1

:use_pythonw
start "" pythonw "%~dp0pm3_tool.pyw" %*
exit /b 0

:use_pyw
start "" pyw -3 "%~dp0pm3_tool.pyw" %*
exit /b 0

:use_python
start "" python "%~dp0pm3_tool.pyw" %*
exit /b 0
