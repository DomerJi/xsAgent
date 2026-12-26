# 安装知识库组件（Windows 版，对应 macOS 的 kb_setup.sh；只需要一次，大约 3.7 GB）：
#   - Elasticsearch 8.19（Windows x86_64 版），校验 sha512
#   - BGE-M3 向量模型、Gemma 3 4B 本地问答模型（GGUF，从 ModelScope 下载），校验 sha256
#   - llama-cpp-python（下载预编译的 CPU 版，不需要 Visual Studio）；先试算一次，
#     这台 CPU 跑不了预编译包时（如不支持 AVX2，报 0xc000001d）改装 Ollama，用它运行这两个模型
# 用法：双击 kb_setup.bat
# 本文件必须保存为 UTF-8 带 BOM，否则 Windows PowerShell 5.1 会按 GBK 读，中文提示变乱码。
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$EsVersion = '8.19.21'
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$Vendor = Join-Path $Root 'vendor'
$Models = Join-Path $Vendor 'models'
$LlamaIndex = 'https://abetlen.github.io/llama-cpp-python/whl/cpu'

if (-not (Test-Path -LiteralPath $Py)) { Write-Host '请先运行 start.bat 创建运行环境'; exit 1 }
if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) { Write-Host '这台电脑没有 curl.exe（需要 Windows 10 1803 或更新版本）'; exit 1 }
New-Item -ItemType Directory -Force -Path $Models | Out-Null

function Get-File([string]$Url, [string]$Out) {
  & curl.exe -fL --retry 3 -o $Out $Url
  if ($LASTEXITCODE -ne 0) { throw "下载失败：$Url" }
}

# ---------------------------------------------------------------- 解压 zip
# 有的电脑没有 tar.exe（Windows 10 1803 之前、精简版系统），PATH 里的 tar 也可能是 Git 自带的 GNU tar（解不了 zip）。
# 依次尝试：系统 tar → 7-Zip / NanaZip / PeaZip / 好压 → Bandizip → WinRAR → .NET → Python → 资源管理器，
# 每种解完都核对文件数，不完整就清掉换下一种。
function Get-RegValue([string]$Key, [string]$Name) {
  try { return (Get-ItemProperty -LiteralPath $Key -Name $Name -ErrorAction Stop).$Name } catch { return $null }
}

function Find-Exe([string[]]$Names, [string[]]$Paths) {
  foreach ($p in $Paths) { if ($p -and (Test-Path -LiteralPath $p -PathType Leaf)) { return $p } }
  foreach ($n in $Names) {
    $c = Get-Command $n -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.Path }
  }
  return $null
}

function Format-Arg([string]$a) {
  if ($a -match '[\s"]') { return '"' + ($a -replace '"', '\"') + '"' }
  return $a
}

function Invoke-Exe([string]$Exe, [string[]]$ArgList, [string]$WorkDir) {
  $line = ($ArgList | ForEach-Object { Format-Arg $_ }) -join ' '
  Start-Process -FilePath $Exe -ArgumentList $line -WorkingDirectory $WorkDir -NoNewWindow -Wait | Out-Null
}

function Get-Extractors {
  $pf = @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)}, (Join-Path $env:LOCALAPPDATA 'Programs')) |
    Where-Object { $_ } | Select-Object -Unique
  $under = { param([string]$rel) $pf | ForEach-Object { Join-Path $_ $rel } }
  $list = @()

  $tars = @((Join-Path $env:SystemRoot 'System32\tar.exe'), (Find-Exe @('tar.exe') @())) |
    Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Sort-Object -Unique
  foreach ($t in $tars) { $list += @{ Name = 'tar'; Kind = 'tar'; Exe = $t } }

  $sevenZipDirs = @(
    (Get-RegValue 'HKLM:\SOFTWARE\7-Zip' 'Path64'), (Get-RegValue 'HKLM:\SOFTWARE\7-Zip' 'Path'),
    (Get-RegValue 'HKCU:\SOFTWARE\7-Zip' 'Path64'), (Get-RegValue 'HKCU:\SOFTWARE\7-Zip' 'Path'),
    (Get-RegValue 'HKLM:\SOFTWARE\WOW6432Node\7-Zip' 'Path')
  ) | Where-Object { $_ } | ForEach-Object { Join-Path $_ '7z.exe' }
  $list += @{ Name = '7-Zip'; Kind = '7z'; Exe = Find-Exe @('7z.exe', '7za.exe', '7zz.exe') (@($sevenZipDirs) + (& $under '7-Zip\7z.exe')) }
  $list += @{ Name = 'NanaZip'; Kind = '7z'; Exe = Find-Exe @('NanaZipC.exe') @() }
  $list += @{ Name = 'PeaZip'; Kind = '7z'; Exe = Find-Exe @() ((& $under 'PeaZip\res\bin\7z\7z.exe') + (& $under 'PeaZip\res\7z\7z.exe')) }
  $list += @{ Name = '好压 HaoZip'; Kind = '7z'; Exe = Find-Exe @('HaoZipC.exe') (& $under '2345Soft\HaoZip\HaoZipC.exe') }
  $list += @{ Name = 'Bandizip'; Kind = 'bz'; Exe = Find-Exe @('bz.exe') ((& $under 'Bandizip\bz.exe') + (Join-Path $env:LOCALAPPDATA 'Bandizip\bz.exe')) }
  $list += @{ Name = 'WinRAR'; Kind = 'rar'; Exe = Find-Exe @('WinRAR.exe') (@(
    (Get-RegValue 'HKLM:\SOFTWARE\WinRAR' 'exe64'), (Get-RegValue 'HKLM:\SOFTWARE\WinRAR' 'exe32'),
    (Get-RegValue 'HKLM:\SOFTWARE\WOW6432Node\WinRAR' 'exe32')
  ) + (& $under 'WinRAR\WinRAR.exe')) }
  $list += @{ Name = '.NET ZipFile'; Kind = 'dotnet'; Exe = 'builtin' }
  if (Test-Path -LiteralPath $Py) { $list += @{ Name = 'Python zipfile'; Kind = 'python'; Exe = $Py } }
  $list += @{ Name = '资源管理器（较慢）'; Kind = 'shell'; Exe = 'builtin' }
  return @($list | Where-Object { $_.Exe })
}

function Invoke-Extractor($X, [string]$Zip, [string]$Dest) {
  switch ($X.Kind) {
    'tar' { Invoke-Exe $X.Exe @('-xf', $Zip, '-C', $Dest) $Dest }
    '7z' { Invoke-Exe $X.Exe @('x', $Zip, "-o$Dest", '-y') $Dest }
    'bz' { Invoke-Exe $X.Exe @('x', '-y', '-aoa', "-o:$Dest", $Zip) $Dest }
    # 不写目标目录，解到工作目录（WinRAR 的目标目录要以 \ 结尾，加引号后容易被误解析）
    'rar' { Invoke-Exe $X.Exe @('x', '-ibck', '-y', '-o+', $Zip) $Dest }
    'dotnet' {
      Add-Type -AssemblyName System.IO.Compression.FileSystem
      [IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Dest)
    }
    # \\?\ 前缀绕开 260 字符的路径长度限制
    'python' { & $X.Exe -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' $Zip ('\\?\' + $Dest) }
    'shell' {
      $shell = New-Object -ComObject Shell.Application
      $shell.NameSpace($Dest).CopyHere($shell.NameSpace($Zip).Items(), 0x614)  # 不显示进度、全部选“是”、不弹错误框
    }
  }
}

function Get-ZipFileCount([string]$Zip) {
  try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $z = [IO.Compression.ZipFile]::OpenRead($Zip)
    try { return @($z.Entries | Where-Object { $_.Name }).Count } finally { $z.Dispose() }
  } catch { return 0 }
}

# 返回解压出来的 Elasticsearch 目录（含 bin\elasticsearch.bat）
function Expand-EsZip([string]$Zip) {
  $dest = Join-Path $Vendor 'es-extract'
  $expect = Get-ZipFileCount $Zip
  $tried = @()
  foreach ($x in (Get-Extractors)) {
    Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    Write-Host "  使用 $($x.Name) 解压（$($x.Exe)）..."
    try {
      $ErrorActionPreference = 'Continue'
      Invoke-Extractor $x $Zip $dest 2>&1 | Out-Null
    } catch {
      Write-Host "  $($x.Name) 出错：$($_.Exception.Message)"
    } finally {
      $ErrorActionPreference = 'Stop'
    }
    $bat = Get-Item -Path (Join-Path $dest '*\bin\elasticsearch.bat'), (Join-Path $dest '*\*\bin\elasticsearch.bat') `
      -ErrorAction SilentlyContinue | Select-Object -First 1
    $got = @(Get-ChildItem -LiteralPath $dest -Recurse -File -Force -ErrorAction SilentlyContinue).Count
    if ($bat -and ($expect -eq 0 -or $got -ge $expect)) {
      Write-Host "  解压完成（$($x.Name)，$got 个文件）"
      return $bat.Directory.Parent.FullName
    }
    Write-Host "  $($x.Name) 没有解压完整（$got / $expect 个文件），换下一种方式"
    $tried += $x.Name
  }
  Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue
  throw "Elasticsearch 解压失败，已尝试：$($tried -join '、')。可以安装 7-Zip（https://www.7-zip.org）后重新运行 kb_setup.bat"
}

# ---------------------------------------------------------------- Elasticsearch
if (-not (Test-Path -LiteralPath (Join-Path $Vendor 'elasticsearch\bin\elasticsearch.bat'))) {
  $url = "https://artifacts.elastic.co/downloads/elasticsearch/elasticsearch-$EsVersion-windows-x86_64.zip"
  $zip = Join-Path $Vendor 'es.zip'
  Get-File "$url.sha512" "$zip.sha512"
  $expect = ((Get-Content -LiteralPath "$zip.sha512" -Raw).Trim() -split '\s+')[0].ToLower()
  # 上次下载完但解压失败时，zip 还在且校验通过就不再重新下载
  if (-not ((Test-Path -LiteralPath $zip) -and (Get-FileHash -LiteralPath $zip -Algorithm SHA512).Hash.ToLower() -eq $expect)) {
    Write-Host "下载 Elasticsearch $EsVersion（约 500 MB）..."
    Get-File $url $zip
  }
  $got = (Get-FileHash -LiteralPath $zip -Algorithm SHA512).Hash.ToLower()
  if ($expect -ne $got) { Remove-Item -LiteralPath $zip, "$zip.sha512" -Force; throw 'Elasticsearch 校验失败，请重新运行' }
  Write-Host '解压 Elasticsearch...'
  $home_ = Expand-EsZip $zip
  Remove-Item -LiteralPath (Join-Path $Vendor 'elasticsearch') -Recurse -Force -ErrorAction SilentlyContinue
  Move-Item -LiteralPath $home_ (Join-Path $Vendor 'elasticsearch')
  Remove-Item -LiteralPath (Join-Path $Vendor 'es-extract') -Recurse -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath $zip, "$zip.sha512" -Force
}
Write-Host 'Elasticsearch：已安装'

# ---------------------------------------------------------------- 模型
function Get-Model([string]$Repo, [string]$File, [string]$Label) {
  $dest = Join-Path $Models $File
  if (Test-Path -LiteralPath $dest) { Write-Host "${Label}：已下载"; return }
  Write-Host "下载 $Label..."
  $part = "$dest.part"
  & curl.exe -fL --retry 3 -C - -o $part "https://www.modelscope.cn/models/$Repo/resolve/master/$File"
  if ($LASTEXITCODE -ne 0) { throw "下载失败：$File（再运行一次会接着下载）" }
  $info = Invoke-RestMethod "https://www.modelscope.cn/api/v1/models/$Repo/repo/files?Recursive=true"
  $expect = ($info.Data.Files | Where-Object { $_.Name -eq $File } | Select-Object -First 1).Sha256.ToLower()
  $got = (Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash.ToLower()
  if ($expect -ne $got) { Remove-Item -LiteralPath $part -Force; throw "$File 校验失败，请重新运行" }
  Move-Item -LiteralPath $part $dest
  Write-Host "${Label}：已下载"
}

# Windows PowerShell 5.1 传给外部程序的参数里不能有双引号（会被吃掉），下面的 Python 代码只用单引号
function Save-Config([string[]]$Pairs) {
  & $Py -c 'import sys; from meagent import modelconfig; modelconfig.save_env(dict(a.split(''='', 1) for a in sys.argv[1:]))' @Pairs
  if ($LASTEXITCODE -ne 0) { throw '写入 config.local.env 失败' }
}

function Test-ConfigOllama {
  $cfg = Join-Path $Root 'config.local.env'
  return (Test-Path -LiteralPath $cfg) -and [bool](Select-String -LiteralPath $cfg -Pattern '^\s*LOCAL_LLM_BACKEND\s*=\s*ollama\s*$' -Quiet)
}

# ---------------------------------------------------------------- llama-cpp-python
function Test-Llama {
  $ErrorActionPreference = 'Continue'  # 5.1 里把外部程序的 stderr 重定向时，Stop 会把它当成异常
  & $Py -c 'import llama_cpp' 2>$null
  return $LASTEXITCODE -eq 0
}

# 只 import 不够：预编译包用到了 CPU 没有的指令（AVX2 等）时，import 能成功，真正计算时才报 0xc000001d
function Test-LlamaRun([string]$Gguf) {
  $ErrorActionPreference = 'Continue'
  $code = 'import sys; from llama_cpp import Llama; m = Llama(model_path=sys.argv[1], embedding=True, n_ctx=512, verbose=False); print(len(m.embed(''test'')))'
  $out = & $Py -c $code $Gguf 2>&1
  if ($LASTEXITCODE -eq 0) { return $true }
  Write-Host "  试算失败（退出码 $LASTEXITCODE）：$((@($out) | Select-Object -Last 1))"
  return $false
}

function Install-Llama {
  if (Test-Llama) { return $true }
  Write-Host '安装 llama-cpp-python（预编译 CPU 版）...'
  & $Py -m pip install -q --disable-pip-version-check --only-binary llama-cpp-python `
    --extra-index-url $LlamaIndex llama-cpp-python
  if ($LASTEXITCODE -ne 0) {
    Write-Host '从默认源安装失败，改用清华镜像下载其他依赖重试...'
    & $Py -m pip install -q --disable-pip-version-check --only-binary llama-cpp-python `
      -i https://pypi.tuna.tsinghua.edu.cn/simple --extra-index-url $LlamaIndex llama-cpp-python
    if ($LASTEXITCODE -ne 0) { Write-Host 'llama-cpp-python 安装失败'; return $false }
  }
  if (-not (Test-Llama)) {
    # 预编译包依赖 Microsoft Visual C++ 运行库（msvcp140.dll 等），新装的系统可能没有
    Write-Host '缺少 Microsoft Visual C++ 运行库，正在下载安装（会弹出管理员权限确认）...'
    $redist = Join-Path $env:TEMP 'vc_redist.x64.exe'
    Get-File 'https://aka.ms/vs/17/release/vc_redist.x64.exe' $redist
    Start-Process -FilePath $redist -ArgumentList '/install', '/quiet', '/norestart' -Verb RunAs -Wait
    if (-not (Test-Llama)) { Write-Host 'llama-cpp-python 无法加载'; return $false }
  }
  return $true
}

# ---------------------------------------------------------------- Ollama（llama-cpp-python 在这台电脑上用不了时）
# Ollama 运行时按 CPU 支持的指令集选择计算方式，旧 CPU 和虚拟机也能用；装在当前用户目录，不需要管理员权限。
$OllamaUrl = 'http://127.0.0.1:11434'

function Find-Ollama {
  $c = Get-Command ollama.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($c) { return $c.Path }
  foreach ($p in @((Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'), (Join-Path $env:ProgramFiles 'Ollama\ollama.exe'))) {
    if (Test-Path -LiteralPath $p) { return $p }
  }
  return $null
}

function Test-OllamaUp {
  $ErrorActionPreference = 'Continue'
  return "$(& curl.exe -s -m 3 --noproxy '*' -o NUL -w '%{http_code}' "$OllamaUrl/api/tags" 2>$null)" -eq '200'
}

function Install-Ollama {
  $exe = Find-Ollama
  if (-not $exe) {
    $setup = Join-Path $env:TEMP 'OllamaSetup.exe'
    $ok = $false
    foreach ($u in @('https://ollama.com/download/OllamaSetup.exe',
                     'https://github.com/ollama/ollama/releases/latest/download/OllamaSetup.exe')) {
      Write-Host "下载 Ollama 安装包（约 1 GB）：$u"
      & curl.exe -fL --retry 3 -o $setup $u
      if ($LASTEXITCODE -eq 0) { $ok = $true; break }
    }
    if (-not $ok) { throw '下载 Ollama 失败。可以手动从 https://ollama.com/download 安装后，重新运行 kb_setup.bat' }
    Write-Host '安装 Ollama...'
    Start-Process -FilePath $setup -ArgumentList '/VERYSILENT', '/NORESTART', '/SUPPRESSMSGBOXES' -Wait
    Remove-Item -LiteralPath $setup -Force -ErrorAction SilentlyContinue
    $exe = Find-Ollama
    if (-not $exe) { throw 'Ollama 安装失败。可以手动从 https://ollama.com/download 安装后，重新运行 kb_setup.bat' }
  }
  # 安装程序通常会自己启动 Ollama；等几秒还没起来再手动启动
  for ($i = 0; $i -lt 30; $i++) {
    if (Test-OllamaUp) { return $exe }
    if ($i -eq 5) { Start-Process -FilePath $exe -ArgumentList 'serve' -WindowStyle Hidden }
    Start-Sleep -Seconds 1
  }
  throw 'Ollama 没有启动，请在开始菜单里打开 Ollama 后重新运行 kb_setup.bat'
}

# 先试 Ollama 官方源，失败再试 ModelScope（国内更快）；返回实际下载成功的模型名
function Get-OllamaModel([string]$Exe, [string[]]$Names, [string]$Label) {
  $ErrorActionPreference = 'Continue'
  foreach ($n in $Names) {
    Write-Host "下载 $Label：ollama pull $n"
    & $Exe pull $n
    if ($LASTEXITCODE -eq 0) { return $n }
  }
  throw "$Label 下载失败，请检查网络后重新运行 kb_setup.bat（会接着下载）"
}

function Use-Ollama {
  $exe = Install-Ollama
  Write-Host "Ollama：已安装（$exe）"
  $embed = Get-OllamaModel $exe @('bge-m3', 'modelscope.cn/gpustack/bge-m3-GGUF:Q8_0') 'BGE-M3 向量模型（约 1.2 GB）'
  $chat = Get-OllamaModel $exe @('gemma3:4b', 'modelscope.cn/unsloth/gemma-3-4b-it-GGUF:Q4_K_M') '本地问答模型 Gemma 3 4B（约 3.3 GB）'
  Save-Config @('EMBED_BACKEND=ollama', "EMBED_MODEL=$embed", 'LOCAL_LLM_BACKEND=ollama', "LOCAL_LLM_OLLAMA_MODEL=$chat")
  Write-Host '已改用 Ollama 运行向量模型和本地问答模型（写入 config.local.env）'
}

# ---------------------------------------------------------------- 选择本地模型的运行方式
$embedFile = 'bge-m3-Q8_0.gguf'
if (Test-ConfigOllama) {
  Write-Host '本地模型：之前已改用 Ollama'
  Use-Ollama
} else {
  $llamaOk = Install-Llama
  if ($llamaOk) {
    Get-Model 'gpustack/bge-m3-GGUF' $embedFile 'BGE-M3 向量模型（约 630 MB）'
    Write-Host '试算一次，确认 llama-cpp-python 能在这台电脑上运行...'
    $llamaOk = Test-LlamaRun (Join-Path $Models $embedFile)
  }
  if ($llamaOk) {
    Write-Host 'llama-cpp-python：已安装，试算通过'
    Get-Model 'unsloth/gemma-3-4b-it-GGUF' 'gemma-3-4b-it-Q4_K_M.gguf' '本地问答模型 Gemma 3 4B（约 2.5 GB，云端模型拒答时兜底）'
    Save-Config @('EMBED_BACKEND=auto', 'LOCAL_LLM_BACKEND=llama')
  } else {
    Write-Host ''
    Write-Host 'llama-cpp-python 在这台电脑上用不了（常见原因：CPU 不支持 AVX2 指令，旧电脑、赛扬/奔腾或虚拟机），改用 Ollama。'
    Use-Ollama
    Remove-Item -LiteralPath (Join-Path $Models $embedFile) -Force -ErrorAction SilentlyContinue
    Write-Host '如果之前建过知识库，请运行 kb_rebuild.bat 重新建立一次（向量的计算方式变了）。'
  }
}

& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'kb_services.ps1') start
Write-Host ''
Write-Host '知识库组件已就绪。把文件放进 meKnowledge 后，用管理员账号在网页里点“更新知识库”，或运行 kb_update.bat。'
