<#
.SYNOPSIS
  『棋響 (Kikyo)』Windows 向け PyInstaller (--onedir) 配布パッケージをビルド・検証するスクリプト。
.DESCRIPTION
  1. PyInstaller で dist\Kikyo\Kikyo.exe を生成
  2. 取扱説明書・設定例・SECURITY.md を同梱
  3. 機密ファイル（shogi_local_config.json / .env / *.kif / *.bin）の非混入を自動検査
  4. トップレベル Kikyo\ フォルダ付き ZIP (dist\Kikyo-win64.zip) と SHA256SUMS.txt を生成
#>
param(
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

if (-not $PythonExe) {
    if (Test-Path (Join-Path $RepoRoot ".venv\Scripts\python.exe")) {
        $PythonExe = (Join-Path $RepoRoot ".venv\Scripts\python.exe")
    } else {
        $PythonExe = "python"
    }
}

Write-Host "[Kikyo Build] Python: $PythonExe"
& $PythonExe -m PyInstaller --version
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller が見つかりません。事前に pip install pyinstaller を実行してください。"
}

Write-Host "[Kikyo Build] PyInstaller (--onedir) を実行中..."
& $PythonExe -m PyInstaller --clean --noconfirm (Join-Path $RepoRoot "packaging\kikyo.spec")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller ビルドに失敗しました。"
}

$DistDir = Join-Path $RepoRoot "dist\Kikyo"
if (-not (Test-Path (Join-Path $DistDir "Kikyo.exe"))) {
    throw "dist\Kikyo\Kikyo.exe が生成されませんでした。"
}

# 配布ドキュメント同梱
Copy-Item (Join-Path $RepoRoot "docs\KIKYO_USER_GUIDE.md") (Join-Path $DistDir "取扱説明書.md") -Force
Copy-Item (Join-Path $RepoRoot "shogi_local_config.example.json") (Join-Path $DistDir "shogi_local_config.example.json") -Force
Copy-Item (Join-Path $RepoRoot "SECURITY.md") (Join-Path $DistDir "SECURITY.md") -Force
Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $DistDir "LICENSE") -Force

# 機密・不要ファイルの非混入チェック
$ForbiddenPatterns = @("shogi_local_config.json", ".env", ".env.*", "*.kif", "*.kifu", "*.bin")
foreach ($pat in $ForbiddenPatterns) {
    $hits = Get-ChildItem -Path $DistDir -Recurse -File -Filter $pat -ErrorAction SilentlyContinue
    if ($hits) {
        $names = ($hits | ForEach-Object { $_.FullName }) -join ", "
        throw "配布ディレクトリに禁止ファイルが混入しています ($pat): $names"
    }
}
Write-Host "[Kikyo Build] 機密・不要ファイル非混入チェック OK"

# ZIP 作成 (トップレベル Kikyo/ フォルダ付き)
$ZipPath = Join-Path $RepoRoot "dist\Kikyo-win64.zip"
if (Test-Path $ZipPath) {
    Remove-Item $ZipPath -Force
}
Compress-Archive -Path $DistDir -DestinationPath $ZipPath -CompressionLevel Optimal

# SHA-256 ハッシュ生成
$ExeHash = (Get-FileHash -Path (Join-Path $DistDir "Kikyo.exe") -Algorithm SHA256).Hash.ToLower()
$ZipHash = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLower()
$SumPath = Join-Path $RepoRoot "dist\SHA256SUMS.txt"
$SumLines = @(
    "$ZipHash  Kikyo-win64.zip"
    "$ExeHash  Kikyo/Kikyo.exe"
)
[System.IO.File]::WriteAllLines($SumPath, $SumLines, (New-Object System.Text.UTF8Encoding($false)))

Write-Host "[Kikyo Build] 完了!"
Write-Host "  EXE : $DistDir\Kikyo.exe"
Write-Host "  ZIP : $ZipPath"
Write-Host "  SHA : $SumPath"
