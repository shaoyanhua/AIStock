@echo off
cd /d "%~dp0"

echo.
echo ============================================
echo   股票智能监控系统 - 重启服务器
echo ============================================
echo.

:: 杀掉占用 8080 端口的进程
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8080" ^| findstr "LISTENING"') do (
    echo   停止旧进程 PID: %%a
    taskkill /f /pid %%a >nul 2>nul
)

:: 等待端口释放
timeout /t 1 /nobreak >nul

:: 检查 Python 是否可用
where python >nul 2>nul
if %errorlevel% neq 0 (
    echo   [错误] 找不到 python，请确认已安装 Python 并添加到 PATH
    echo.
    pause
    exit /b 1
)

:: 启动服务器
echo   启动服务器...
start "StockMonitor" python server.py

echo   服务器已启动！浏览器访问: http://localhost:8080
echo.
echo   关闭此窗口即可，服务器继续在后台运行。
echo ============================================
echo.

timeout /t 3 /nobreak >nul
