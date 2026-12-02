<#
.SYNOPSIS
    一键打包 OmniMail 公网上传部署包（自动排除本地隐私数据与缓存）
.PARAMETER IncludeData
    可选：加上 -IncludeData 会连同您本机的 data/（已接邮箱与加密缓存）一并打包用于个人迁移。
#>
param(
    [switch]$IncludeData
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$DistDir = Join-Path $Root "dist"
$StageDir = Join-Path $DistDir "_stage"
$ZipName = if ($IncludeData) { "omnimail-upload-with-data.zip" } else { "omnimail-upload-bundle.zip" }
$ZipPath = Join-Path $DistDir $ZipName

if (Test-Path $StageDir) { Remove-Item -Recurse -Force $StageDir }
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

$Items = @(
    "server.py",
    "backend",
    "static",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.prod.yml",
    "Caddyfile",
    "deploy.sh",
    ".env.example",
    ".gitignore",
    "LICENSE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "DEPLOY.md",
    "README.md"
)

foreach ($item in $Items) {
    $src = Join-Path $Root $item
    if (Test-Path $src) {
        Copy-Item -Path $src -Destination (Join-Path $StageDir $item) -Recurse -Force
    }
}

# Remove any __pycache__ or *.pyc from stage
Get-ChildItem -Path $StageDir -Recurse -Force -Include "__pycache__","*.pyc" | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

if ($IncludeData) {
    $dataSrc = Join-Path $Root "data"
    if (Test-Path $dataSrc) {
        Copy-Item -Path $dataSrc -Destination (Join-Path $StageDir "data") -Recurse -Force
    }
}

if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
Compress-Archive -Path (Join-Path $StageDir "*") -DestinationPath $ZipPath -CompressionLevel Optimal
Remove-Item -Recurse -Force $StageDir

$SizeKB = [Math]::Round((Get-Item $ZipPath).Length / 1024, 1)
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  公网满防上传包生成成功！" -ForegroundColor Green
Write-Host "  文件位置: $ZipPath ($SizeKB KB)"
if ($IncludeData) {
    Write-Host "  包含内容: 程序代码 + 公网 HTTPS 部署套件 + 本地加密数据(data/)" -ForegroundColor Yellow
} else {
    Write-Host "  包含内容: 纯净代码 + 公网 HTTPS 部署套件（已自动排除本地私密 data/ 与 .env）"
}
Write-Host "  上传后在服务器执行: unzip $ZipName -d omnimail && cd omnimail && bash deploy.sh"
Write-Host "============================================================" -ForegroundColor Green
