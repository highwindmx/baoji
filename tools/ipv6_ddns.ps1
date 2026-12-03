# ipv6_ddns.ps1 —— 宝记 IPv6 动态 DNS 更新（无依赖，配合 Windows 任务计划程序每 5 分钟跑一次）
#
# 工作原理：
#   1. 取本机当前全球单播 IPv6（电信 240e 段，排除 fe80 链路本地 / fd00 唯一本地 / 临时隐私地址）
#   2. 调 dynv6 API 把域名 AAAA 指向该地址（电信重拨换前缀后自动跟随）
#   3. 地址未变则跳过，避免无谓请求
#
# 使用前请先在 https://dynv6.com 注册一个免费主机（如 baoji.dynv6.net）并拿到 token，填到下面。

$ErrorActionPreference = 'SilentlyContinue'

# ===== 配置（改这里）=====
$Dynv6Host = "baoji.dynv6.net"      # 你在 dynv6 注册的主机名
$Dynv6Token = "YOUR_TOKEN_HERE"     # dynv6 后台的 token
$CacheFile  = "$env:TEMP\baoji_ddns_lastip.txt"
$LogFile    = "$env:TEMP\baoji_ddns.log"

# ===== 取全球 IPv6（稳定地址，排除临时隐私地址）=====
$ip6 = Get-NetIPAddress -AddressFamily IPv6 |
       Where-Object {
           $_.PrefixOrigin -eq 'RouterAdvertisement' -and
           $_.SuffixOrigin  -ne 'Random' -and
           $_.AddressState  -eq 'Preferred' -and
           $_.IPAddress -notmatch '^fe80' -and
           $_.IPAddress -notmatch '^fd'
       } | Select-Object -ExpandProperty IPAddress -First 1

# ===== 取内网 IPv4（可选，给 A 记录用；纯 IPv6 外网访问可不填）=====
$ip4 = Get-NetIPAddress -AddressFamily IPv4 |
       Where-Object {
           $_.IPAddress -notmatch '^127' -and
           $_.IPAddress -notmatch '^169.254'
       } | Select-Object -ExpandProperty IPAddress -First 1

$ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
function Log($m) { Add-Content -Path $LogFile -Value "$ts $m" }

if (-not $ip6) {
    Log "SKIP: 未检测到全球 IPv6 地址（仍只有 fe80？），不更新。"
    exit 0
}

# 地址未变则跳过
$last = ""
if (Test-Path $CacheFile) { $last = (Get-Content $CacheFile -Raw).Trim() }
if ($last -eq $ip6) {
    Log "NOCHG: $ip6 (IPv4 $ip4)"
    exit 0
}

# 组装更新 URL（ipv6 显式传入，避免 dynv6 误用请求源 IPv4）
$url = "https://dynv6.com/api/update?hostname=$Dynv6Host&ipv6=$ip6&token=$Dynv6Token"
if ($ip4) { $url += "&ipv4=$ip4" }

try {
    $resp = (Invoke-WebRequest -Uri $url -Method Get -UseBasicParsing -TimeoutSec 15).Content
    Set-Content -Path $CacheFile -Value $ip6
    Log "UPDATED: $ip6 (IPv4 $ip4) -> $resp"
} catch {
    Log "ERROR: $($_.Exception.Message)"
}
