# Read text from an image with the built-in Windows OCR (Windows.Media.Ocr), offline.
# Output: one JSON per line {"t": text, "x": left, "y": top, "h": height}, coordinates 0~1, y from the top.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File ocr_windows.ps1 <image path>
# Keep this file ASCII-only: Windows PowerShell 5.1 reads BOM-less scripts in the ANSI code page.
param([Parameter(Mandatory = $true)][string]$Path)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
  $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
  $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
  $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
  } | Select-Object -First 1
  function Await($op, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $null = $task.Wait(-1)
    $task.Result
  }

  $engine = $null
  foreach ($tag in 'zh-Hans-CN', 'zh-CN', 'zh-Hans') {
    $lang = New-Object Windows.Globalization.Language $tag
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
      $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang); break
    }
  }
  if (-not $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
  if (-not $engine) { 'ERROR no-ocr-language'; exit 1 }

  $full = (Resolve-Path -LiteralPath $Path).ProviderPath
  $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($full)) ([Windows.Storage.StorageFile])
  $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

  $w = [double]$bitmap.PixelWidth; $h = [double]$bitmap.PixelHeight
  foreach ($line in $result.Lines) {
    $text = ''; $left = $w; $top = $h; $bottom = 0.0
    foreach ($word in $line.Words) {
      $r = $word.BoundingRect
      # Chinese words come back separated by spaces; only keep a space between two Latin letters/digits
      if ($text -and $text[-1] -match '[A-Za-z0-9]' -and $word.Text[0] -match '[A-Za-z0-9]') { $text += ' ' }
      $text += $word.Text
      $left = [Math]::Min($left, $r.X); $top = [Math]::Min($top, $r.Y)
      $bottom = [Math]::Max($bottom, $r.Y + $r.Height)
    }
    if (-not $text) { continue }
    [ordered]@{ t = $text; x = $left / $w; y = $top / $h; h = ($bottom - $top) / $h } | ConvertTo-Json -Compress
  }
} catch {
  'ERROR ' + $_.Exception.Message
  exit 1
}
