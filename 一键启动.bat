@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

rem 找 Python：优先 python，找不到就试 py（Windows 的启动器）
set "PY=python"
where python >nul 2>nul
if errorlevel 1 (
    where py >nul 2>nul
    if errorlevel 1 (
        echo.
        echo 没有找到 Python。请先安装 Python 3.9 或更高版本，
        echo 安装时记得勾选 "Add Python to PATH"。
        echo.
        pause
        exit /b 1
    )
    set "PY=py"
)

echo ============================================================
echo   QuantCrypto 虚拟货币量化验证平台
echo ============================================================
echo.
echo   [1] 离线演示    只启动量化平台，用内置模拟行情（最省事）
echo   [2] 完整联动    先启动模拟币交所，再启动量化平台连上去
echo   [3] 只启动模拟币交所（SimMarket）
echo   [0] 退出
echo.
set /p CHOICE=请输入数字后回车：

if "%CHOICE%"=="1" goto solo
if "%CHOICE%"=="2" goto full
if "%CHOICE%"=="3" goto exchange
if "%CHOICE%"=="0" exit /b 0
goto menu_error

:solo
echo.
echo 正在启动 QuantCrypto（离线模式）...
start "QuantCrypto 量化平台" /D "%~dp0QuantCore" %PY% run.py
goto done

:full
echo.
echo 正在启动 SimMarket 模拟币交所...
start "SimMarket 模拟币交所" /D "%~dp0SimMarket" %PY% run.py
echo 等待交易所就绪...
timeout /t 4 /nobreak >nul
echo 正在启动 QuantCrypto（连接币交所）...
start "QuantCrypto 量化平台" /D "%~dp0QuantCore" %PY% run.py --config config.simmarket.json
goto done

:exchange
echo.
echo 正在启动 SimMarket 模拟币交所...
start "SimMarket 模拟币交所" /D "%~dp0SimMarket" %PY% run.py
goto done

:menu_error
echo.
echo 没有这个选项，请重新运行本文件。
pause
exit /b 1

:done
echo.
echo 已启动。两个窗口都不要关，关掉就等于停止服务。
echo   QuantCrypto  http://127.0.0.1:8910
echo   SimMarket    http://127.0.0.1:8810
echo.
echo 提示：完整联动模式下，想用「时间加速」需要在
echo       QuantCore\config.simmarket.json 里填上管理员密码
echo       （密码在 SimMarket\data\admin_password.txt）。
echo.
pause
