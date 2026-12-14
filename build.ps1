# QuickTrim の単体 exe をビルドする（出力: dist\QuickTrim.exe）
# 使い方: PowerShell で  .\build.ps1
#         フォルダ型（exe の横に ffmpeg.exe などを置く形）は  .\build.ps1 -Folder （出力: build_out\dist\QuickTrim\）と dist\QuickTrim_v<版>_win64.zip
param([switch]$Folder)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 1. ビルド用の Python 環境（初回のみ作成）
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3.10 -m venv .venv
}
$py = ".venv\Scripts\python.exe"
& $py -m pip install -q tkinterdnd2 imageio-ffmpeg pyinstaller pillow

# 2. 同梱する ffmpeg とアイコンを用意
if (-not (Test-Path "assets\ffmpeg.exe")) {
    $ff = & $py -c "import imageio_ffmpeg as i; print(i.get_ffmpeg_exe())"
    Copy-Item $ff "assets\ffmpeg.exe"
}
if (-not (Test-Path "assets\icon.ico")) {
    & $py assets\make_icon.py assets\icon.ico
}

$a = (Resolve-Path "assets").Path

if ($Folder) {
    # 3'. フォルダ型をビルド。ffmpeg.exe・README・LICENSES は exe の横に置く（アプリは exe の横の ffmpeg.exe を優先して使う）
    & $py -m PyInstaller --noconfirm --clean --onedir --windowed --name QuickTrim `
        --icon "$a\icon.ico" --version-file "$a\version_info.txt" `
        --add-data "$a\icon.ico;." --add-data "$a\README.txt;." --add-data "$a\LICENSES.txt;." `
        --collect-all tkinterdnd2 --exclude-module imageio_ffmpeg --exclude-module PIL `
        --distpath build_out\dist --workpath build_out\work --specpath build_out `
        quick_trim.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
    foreach ($f in "ffmpeg.exe", "README.txt", "LICENSES.txt") {
        Copy-Item "$a\$f" "build_out\dist\QuickTrim\$f" -Force
    }
    # 配布用 zip（中身は QuickTrim\ フォルダごと）。バージョンは quick_trim.py の APP_VERSION から取る
    $ver = (Select-String -Path quick_trim.py -Pattern '^APP_VERSION = "(.+)"').Matches[0].Groups[1].Value
    $zip = "dist\QuickTrim_v${ver}_win64.zip"
    New-Item -ItemType Directory -Force dist | Out-Null
    & $py -c "import shutil,sys; shutil.make_archive(sys.argv[1][:-4], 'zip', 'build_out/dist', 'QuickTrim')" $zip
    if ($LASTEXITCODE -ne 0) { throw "zip failed" }
    Write-Host "完成: build_out\dist\QuickTrim\ と $zip"
    exit 0
}

# 3. 単体 exe をビルド（--specpath 基準で相対パスが解決されるため assets は絶対パスで渡す）
& $py -m PyInstaller --noconfirm --clean --onefile --windowed --name QuickTrim `
    --icon "$a\icon.ico" --version-file "$a\version_info.txt" `
    --add-binary "$a\ffmpeg.exe;." --add-data "$a\icon.ico;." `
    --add-data "$a\README.txt;." --add-data "$a\LICENSES.txt;." `
    --collect-all tkinterdnd2 --exclude-module imageio_ffmpeg --exclude-module PIL `
    --distpath build_onefile\dist --workpath build_onefile\work --specpath build_onefile `
    quick_trim.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

New-Item -ItemType Directory -Force dist | Out-Null
Copy-Item build_onefile\dist\QuickTrim.exe dist\QuickTrim.exe -Force
Write-Host "完成: dist\QuickTrim.exe"
