# ============================================================
# 图片下载诊断脚本  —— 在"慢"的那台机器上运行
# 用法: pwsh -File diag-download.ps1
# ============================================================
$ErrorActionPreference = 'SilentlyContinue'
$urls = @(
  'https://img.quotaclick.de5.net/images/20261204/1a23fa039ac84232fa5.png',
  'https://img.32dxkryyt6.de5.net/images/20261204/1a23fa142173165b5e1.png'
)

function Line($t) { "`n========== $t ==========" }

Line '0. 基础环境'
"OS            : $([System.Environment]::OSVersion.VersionString)"
"PowerShell    : $($PSVersionTable.PSVersion)"
"curl          : $(curl.exe --version 2>&1 | Select-Object -First 1)"

Line '1. Ipv6 能力（关键！主机有 AAAA 记录，IPv6 半通会拖死下载）'
$v6 = Get-NetIPAddress -AddressFamily IPv6 | Where-Object {
  $_.IPAddress -notlike '::1' -and $_.IPAddress -notlike 'fe80*' -and $_.IPAddress -notlike 'fd*'
}
if ($v6) { $v6 | Select-Object InterfaceAlias, IPAddress | Format-Table -AutoSize | Out-String }
else { '没有全局 IPv6 地址（本身不走 IPv6，可排除此项）' }
"IPv6 默认路由: $((Get-NetRoute -AddressFamily IPv6 -DestinationPrefix '::/0').NextHop -join ', ')"

Line '2. 出口 IP / 代理痕迹'
$proxy = [System.Net.WebRequest]::GetSystemWebProxy().GetProxy('https://www.cloudflare.com')
"系统代理(HTTPS): $proxy"
$env:HTTP_PROXY  | ForEach-Object { "HTTP_PROXY  = $_" }
$env:HTTPS_PROXY | ForEach-Object { "HTTPS_PROXY = $_" }
"本机出口 IP : $(curl.exe -s --max-time 15 https://www.cloudflare.com/cdn-cgi/trace 2>&1 | Select-String '^ip=')"
"Cloudflare 机房: $(curl.exe -s --max-time 15 https://www.cloudflare.com/cdn-cgi/trace 2>&1 | Select-String '^colo=')"

Line '3. DNS 解析'
foreach ($u in $urls) {
  $h = ([uri]$u).Host
  "--- $h ---"
  'A   : ' + ((Resolve-DnsName $h -Type A).IPAddress -join ', ')
  'AAAA: ' + ((Resolve-DnsName $h -Type AAAA).IPAddress -join ', ')
}

Line '4. 分步计时：DNS / TCP 连接 / TLS 握手 / 首字节 / 传输'
foreach ($u in $urls) {
  $h = ([uri]$u).Host
  "--- $h ---"
  $o = Join-Path $env:TEMP 'diag.bin'
  $fmt = 'dns=%{time_namelookup}s connect=%{time_connect}s tls=%{time_appconnect}s ttfb=%{time_starttransfer}s total=%{time_total}s speed=%{speed_download}B/s code=%{http_code} size=%{size_download}'
  $r4 = curl.exe -s -o $o -4 -w $fmt --max-time 90 $u
  "  IPv4 强制 : $r4"
  $r6 = curl.exe -s -o $o -6 -w $fmt --max-time 90 $u
  "  IPv6 强制 : $r6  (exit=$LASTEXITCODE)"
  Remove-Item $o -Force
}

Line '5. 断点续传能力（服务器是否支持 Range）'
$u = $urls[0]
curl.exe -s -o NUL -D - -H 'Range: bytes=100000-200000' --max-time 30 $u |
  Select-String 'HTTP/|content-range|Content-Length' | ForEach-Object { '  ' + $_.ToString().Trim() }

Line '6. 稳定性：连续 5 次，看是否有一次莫名中断'
1..5 | ForEach-Object {
  $o = Join-Path $env:TEMP "s$_.bin"
  $r = curl.exe -s -o $o -w "%{http_code} size=%{size_download} total=%{time_total}s" --max-time 90 $urls[0]
  $got = if (Test-Path $o) { (Get-Item $o).Length } else { 0 }
  "  try$_ exit=$LASTEXITCODE got=$got  $r"
  Remove-Item $o -Force
}

Line '7. 并发 8 路（聚合带宽 vs 单连接）'
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$jobs = 1..8 | ForEach-Object {
  Start-Job -ScriptBlock {
    param($u, $i)
    $o = Join-Path $env:TEMP "par$i.bin"
    $r = curl.exe -s -o $o -w '%{http_code} %{size_download}' --max-time 120 $u
    Remove-Item $o -Force
    $r
  } -ArgumentList $urls[0], $_
}
$res = $jobs | Wait-Job | Receive-Job
$jobs | Remove-Job -Force
$sw.Stop()
$bytes = 0; $ok = 0
foreach ($x in $res) { $p = $x -split ' '; if ($p[0] -eq '200') { $ok++ }; $bytes += [double]$p[1] }
"成功 $ok/8，总字节 $bytes，耗时 $([math]::Round($sw.Elapsed.TotalSeconds,1))s"
"聚合吞吐 : $([math]::Round($bytes/1MB/$sw.Elapsed.TotalSeconds,2)) MB/s"

Line '诊断完成 —— 把以上全部输出贴回来'
