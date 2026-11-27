@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
    set "PYW=%%I"
    goto :found_py
)
echo [ОШИБКА] pythonw.exe не найден в PATH.
pause
exit /b 1

:found_py
set "BUILD=PetWaiter.%RANDOM%.%RANDOM%.exe"
gcc -O2 -Wall -Wextra -municode waiter.c -o "%BUILD%" -luser32 -lkernel32 -ladvapi32 -lshlwapi -lshell32
if errorlevel 1 (
    echo [ОШИБКА] Не удалось скомпилировать waiter.c
    pause
    exit /b 1
)

powershell.exe -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $target=Join-Path (Get-Location) 'PetWaiter.exe'; $build=Join-Path (Get-Location) $env:BUILD; $running=@(Get-Process -Name PetWaiter -ErrorAction SilentlyContinue | Where-Object Path -eq $target); try { foreach ($p in $running) { $p.Kill(); $p.WaitForExit() }; if ([IO.File]::Exists($target)) { [IO.File]::Replace($build,$target,[NullString]::Value) } else { [IO.File]::Move($build,$target) } } catch { if ($running.Count -and [IO.File]::Exists($target)) { Start-Process -FilePath $target -WindowStyle Hidden }; throw }"
if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить новую сборку ожидателя.
    exit /b 1
)

if not exist "waiter.ini" (
    > "waiter.ini" echo [runtime]
    >> "waiter.ini" echo python=%PYW%
)

start "" "%~dp0PetWaiter.exe"
echo Готово! Ожидатель запущен в фоне.
