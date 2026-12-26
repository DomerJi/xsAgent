# 知识库用到的 Elasticsearch（Windows 版，对应 macOS 的 kb_services.sh）：只监听本机，带密码（data\es_secret，首次启动时随机生成）。
# 用法：powershell -ExecutionPolicy Bypass -File scripts\kb_services.ps1 start|stop|status   （start.bat / stop.bat 会自动调用）
# 本文件必须保存为 UTF-8 带 BOM，否则 Windows PowerShell 5.1 会按 GBK 读，中文提示变乱码。
param([ValidateSet('start', 'stop', 'status')][string]$Action = 'status')
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$EsHome = Join-Path $Root 'vendor\elasticsearch'
$Data = Join-Path $Root 'data'
$Secret = Join-Path $Data 'es_secret'
$EsUrl = 'http://127.0.0.1:9200'

function Get-Secret {
  if (Test-Path -LiteralPath $Secret) { return (Get-Content -LiteralPath $Secret -Raw).Trim() }
  return ''
}

# 用系统自带的 curl.exe 访问本机：不走系统代理（VPN 会把 127.0.0.1 也转走）
function Get-EsCode([string]$Path, [switch]$NoAuth) {
  $ErrorActionPreference = 'Continue'  # 5.1 里把外部程序的 stderr 重定向时，Stop 会把它当成异常
  $curlArgs = @('-s', '-m', '3', '--noproxy', '*', '-o', 'NUL', '-w', '%{http_code}')
  if (-not $NoAuth) { $curlArgs += @('-u', "elastic:$(Get-Secret)") }
  $code = & curl.exe @curlArgs "$EsUrl$Path" 2>$null
  return "$code"
}

function Test-EsUp {
  if (-not (Get-Secret)) { return $false }
  return (Get-EsCode '/_cluster/health') -eq '200'
}

function New-RandomHex {
  $bytes = New-Object byte[] 16
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  return (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
}

# bootstrap.password 只在 es-data 第一次初始化时生效；之后 es_secret 变了（删过 data、从备份恢复、换电脑拷来），
# ES 里的 elastic 密码不会跟着变。这里用一个临时的文件用户把 elastic 密码改成 es_secret，改完删掉临时用户。
function Repair-EsPassword {
  $ErrorActionPreference = 'Continue'
  $users = Join-Path $EsHome 'bin\elasticsearch-users.bat'
  $name = 'kb_repair_' + (Get-Random -Maximum 999999)
  $pass = New-RandomHex
  & $users useradd $name -p $pass -r superuser 2>&1 | Out-Null
  $body = Join-Path $Data 'es_repair.json'
  [IO.File]::WriteAllText($body, (@{ password = (Get-Secret) } | ConvertTo-Json -Compress))
  $ok = $false
  try {
    # 文件用户大约 5 秒后才生效
    for ($i = 0; $i -lt 30; $i++) {
      $code = & curl.exe -s -m 5 --noproxy '*' -o NUL -w '%{http_code}' -u "${name}:$pass" -X POST `
        -H 'Content-Type: application/json' --data-binary "@$body" "$EsUrl/_security/user/elastic/_password" 2>$null
      if ("$code" -eq '200') { $ok = $true; break }
      Start-Sleep -Seconds 1
    }
  } finally {
    Remove-Item -LiteralPath $body -Force -ErrorAction SilentlyContinue
    & $users userdel $name 2>&1 | Out-Null
  }
  return $ok
}

function Get-OurEsProcesses {
  $needle = $EsHome.ToLower()
  Get-CimInstance Win32_Process -Filter "Name = 'java.exe' OR Name = 'cmd.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains($needle) }
}

# kb_setup 改用 Ollama 运行本地模型时（config.local.env 里 LOCAL_LLM_BACKEND=ollama），启动时确认它在运行
function Start-OllamaIfNeeded {
  $cfg = Join-Path $Root 'config.local.env'
  if (-not ((Test-Path -LiteralPath $cfg) -and (Select-String -LiteralPath $cfg -Pattern '^\s*(LOCAL_LLM|EMBED)_BACKEND\s*=\s*ollama\s*$' -Quiet))) { return }
  $ErrorActionPreference = 'Continue'
  $up = { "$(& curl.exe -s -m 3 --noproxy '*' -o NUL -w '%{http_code}' 'http://127.0.0.1:11434/api/tags' 2>$null)" -eq '200' }
  if (& $up) { Write-Host 'Ollama 已在运行'; return }
  $exe = @((Get-Command ollama.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Path,
           (Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe')) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
  if (-not $exe) { Write-Host '（没有找到 Ollama，知识库和本地模型暂不可用；运行 kb_setup.bat 安装）'; return }
  Start-Process -FilePath $exe -ArgumentList 'serve' -WindowStyle Hidden
  for ($i = 0; $i -lt 20; $i++) {
    if (& $up) { Write-Host 'Ollama 已启动'; return }
    Start-Sleep -Seconds 1
  }
  Write-Host 'Ollama 20 秒内没有启动，请在开始菜单里打开 Ollama'
}

function Write-EsConfig {
  # 每次启动都重写：项目文件夹换了位置时路径跟着变
  $yml = @(
    'cluster.name: agent-kb'
    'discovery.type: single-node'
    'network.host: 127.0.0.1'
    'http.port: 9200'
    "path.data: `"$((Join-Path $Data 'es-data') -replace '\\', '/')`""
    "path.logs: `"$((Join-Path $Data 'logs\es') -replace '\\', '/')`""
    'xpack.security.enabled: true'
    'xpack.security.http.ssl.enabled: false'
    'xpack.security.transport.ssl.enabled: false'
    'xpack.ml.enabled: false'
    'cluster.routing.allocation.disk.threshold_enabled: false'
  )
  [IO.File]::WriteAllLines((Join-Path $EsHome 'config\elasticsearch.yml'), $yml)
}

function Start-Es {
  if (-not (Test-Path -LiteralPath (Join-Path $EsHome 'bin\elasticsearch.bat'))) {
    Write-Host '（没有安装 Elasticsearch，知识库暂不可用；运行 kb_setup.bat 安装）'
    return
  }
  # Elasticsearch 自带 JDK；系统里的 CLASSPATH / JAVA_HOME 会让它启动检查失败
  Remove-Item Env:CLASSPATH, Env:JAVA_HOME, Env:ES_JAVA_HOME -ErrorAction SilentlyContinue
  New-Item -ItemType Directory -Force -Path $Data, (Join-Path $Data 'es-data'), (Join-Path $Data 'logs\es') | Out-Null
  if (-not (Get-Secret)) { [IO.File]::WriteAllText($Secret, (New-RandomHex)) }
  $code = Get-EsCode '/_cluster/health'
  if ($code -eq '200') { Write-Host 'Elasticsearch 已在运行'; return }
  if ($code -ne '000') {
    if ($code -eq '401' -and @(Get-OurEsProcesses).Count -gt 0) {
      Write-Host 'Elasticsearch 的密码和 data\es_secret 不一致，正在按 data\es_secret 重设...'
      if (Repair-EsPassword) { Write-Host 'Elasticsearch 已在运行（密码已重设）'; return }
      Write-Host '重设 Elasticsearch 密码失败，请运行 stop.bat 后再运行 start.bat'
      exit 1
    }
    Write-Host '端口 9200 被其他程序占用，知识库无法启动 Elasticsearch'
    exit 1
  }
  if (-not $env:ES_JAVA_OPTS) { $env:ES_JAVA_OPTS = '-Xms1g -Xmx1g' }
  $ks = Join-Path $EsHome 'bin\elasticsearch-keystore.bat'
  if (-not (Test-Path -LiteralPath (Join-Path $EsHome 'config\elasticsearch.keystore'))) {
    & $ks create | Out-Null
  }
  # 每次都覆盖写入，保证新建 es-data 时用的是当前 es_secret
  Get-Secret | & $ks add -x -f bootstrap.password | Out-Null
  Write-EsConfig
  Write-Host '正在启动 Elasticsearch（第一次大约需要 30 秒）...'
  $log = Join-Path $Data 'logs\es-start.log'
  Start-Process -FilePath (Join-Path $EsHome 'bin\elasticsearch.bat') -WindowStyle Hidden `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err" | Out-Null
  for ($i = 0; $i -lt 90; $i++) {
    $code = Get-EsCode '/_cluster/health'
    if ($code -eq '200') { Write-Host 'Elasticsearch 已启动'; return }
    if ($code -eq '401') {
      Write-Host 'Elasticsearch 的密码和 data\es_secret 不一致，正在按 data\es_secret 重设...'
      if (Repair-EsPassword) { Write-Host 'Elasticsearch 已启动（密码已重设）'; return }
      Write-Host '重设 Elasticsearch 密码失败，详见 data\logs\es\agent-kb.log'
      exit 1
    }
    Start-Sleep -Seconds 1
  }
  Write-Host "Elasticsearch 90 秒内没有就绪，详见 data\logs\es\agent-kb.log 和 data\logs\es-start.log"
  exit 1
}

function Stop-Es {
  $procs = @(Get-OurEsProcesses)
  if ($procs.Count -eq 0) { return }
  $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Write-Host '已停止 Elasticsearch'
}

switch ($Action) {
  'start' { Start-OllamaIfNeeded; Start-Es }
  'stop' { Stop-Es }
  'status' { if (Test-EsUp) { 'Elasticsearch 运行中' } else { 'Elasticsearch 未运行' } }
}
