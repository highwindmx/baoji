@echo off
REM 修复宝记局域网访问（右键 → 以管理员身份运行）
REM 根因：电脑所连 Wi-Fi 被 Windows 判为「公用」网络，防火墙 python.exe 规则是「公用阻止/专用允许」，
REM       导致手机等外部设备无法访问 8000 端口。本脚本做两件事：
REM   [1] 放行 TCP 8000 入站（按端口，不依赖 python.exe 路径，覆盖所有网络类别）
REM   [2] 把当前「公用」网络连接改回「专用」（家用环境）
setlocal
chcp 65001 >nul

echo [1/2] 添加防火墙入站规则 BaoJi-8000 ...
REM 先删后加：脚本可重复运行（幂等）
netsh advfirewall firewall delete rule name="BaoJi-8000" >nul 2>&1
netsh advfirewall firewall add rule name="BaoJi-8000" dir=in action=allow protocol=TCP localport=8000 profile=any
if errorlevel 1 echo 失败：请确认本窗口是以「管理员身份」运行的
echo.

echo [2/2] 将「公用」网络连接改回「专用」...
powershell -NoProfile -Command "Get-NetConnectionProfile | Where-Object NetworkCategory -eq Public | Set-NetConnectionProfile -NetworkCategory Private"
echo.

echo [验证] 防火墙规则状态：
netsh advfirewall firewall show rule name="BaoJi-8000" | findstr /C:"已启用" /C:"操作" /C:"方向"
echo.
echo [验证] 当前网络类别：
powershell -NoProfile -Command "Get-NetConnectionProfile | Select-Object InterfaceAlias, NetworkCategory | Format-Table -AutoSize | Out-String"
echo 手机浏览器访问下面这个地址（8000 是端口号）：
powershell -NoProfile -Command "Get-NetIPAddress -AddressFamily IPv4 | Where-Object IPAddress -notlike 127.* | Select-Object -First 1 -ExpandProperty IPAddress"
echo 即：http://<上面的IP>:8000
echo.
pause
