param(
  [switch]$SeedLocalUserData
)

$ErrorActionPreference = "Stop"
$Root = Resolve-Path "$PSScriptRoot\.."
$Py = "$Root\.venv\Scripts\python.exe"
$DistDir = "$Root\dist\MTGA_AI_Koc"
$ZipPath = "$Root\dist\MTGA_AI_Koc_Windows_x64.zip"
$HashPath = "$Root\dist\SHA256SUMS.txt"

Set-Location $Root

Write-Host "==> 1) Ikon uretiliyor..."
& $Py "$Root\build\make_icon.py"
if ($LASTEXITCODE -ne 0) { throw "Ikon uretimi basarisiz" }

Write-Host "==> 2) Eski dist temizleniyor..."
if (Test-Path $DistDir) { Remove-Item -Recurse -Force $DistDir }
if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
if (Test-Path $HashPath) { Remove-Item -Force $HashPath }

Write-Host "==> 3) PyInstaller calistiriliyor..."
& $Py -m PyInstaller --noconfirm --clean "$Root\build\MTGA_AI_Koc.spec"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build basarisiz" }

Write-Host "==> 4) Gizli veri sizintisi kontrol ediliyor..."
$Leaks = Get-ChildItem -Recurse -File $DistDir | Where-Object {
  $_.Name -eq ".env" -or $_.Name -like "*.db" -or $_.Name -like "*.db-wal" -or $_.Name -like "*.db-shm" -or $_.Name -like "collection*.json"
}
if ($Leaks) {
  throw "PAKET ICINDE GIZLI DOSYA BULUNDU: $($Leaks.FullName -join ', ')"
}

Write-Host "==> 5) Paylasilabilir ZIP olusturuluyor..."
Compress-Archive -Path "$DistDir\*" -DestinationPath $ZipPath -CompressionLevel Optimal

Write-Host "==> 6) SHA256SUMS.txt olusturuluyor..."
$Hashes = @()
foreach ($f in @("$DistDir\MTGA_AI_Koc.exe", $ZipPath)) {
  $h = (Get-FileHash -Algorithm SHA256 $f).Hash.ToLower()
  $Hashes += "$h  $(Split-Path -Leaf $f)"
}
$Hashes | Out-File -FilePath $HashPath -Encoding ascii

$Iscc = Get-Command iscc -ErrorAction SilentlyContinue
if ($Iscc) {
  Write-Host "==> 7) Inno Setup kurulumu uretiliyor..."
  & $Iscc.Source "$Root\build\installer.iss"
} else {
  Write-Host "==> 7) Inno Setup (iscc) kurulu degil; ZIP paketi hazir."
}

if ($SeedLocalUserData) {
  Write-Host "==> Opsiyonel: mevcut data/coach.db %LOCALAPPDATA%\MTGA_AI_Coach altina yedekleniyor (WAL guvenli)..."
  $TargetData = Join-Path $env:LOCALAPPDATA "MTGA_AI_Coach"
  New-Item -ItemType Directory -Force -Path $TargetData | Out-Null
  & $Py -c "import sqlite3; src=sqlite3.connect(r'$Root\data\coach.db'); dst=sqlite3.connect(r'$TargetData\coach.db'); src.backup(dst); dst.close(); src.close(); print('Backup OK')"
}

Write-Host ""
Write-Host "TAMAMLANDI:"
Write-Host "  EXE: $DistDir\MTGA_AI_Koc.exe"
Write-Host "  ZIP: $ZipPath"
Write-Host "  SHA: $HashPath"
