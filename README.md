# QuickTrim

動画（mp4 など）や音声（wav など）をドラッグ＆ドロップし、開始・終了位置を指定して、フルHDで見られる軽量なファイルに高速変換する Windows 用ツールです。

![QuickTrim の画面](docs/screenshot.png)

## ダウンロード
[Releases](https://github.com/stella-apex/QuickTrim/releases/latest) から次のどちらかをダウンロードしてください（どちらもインストール不要・ffmpeg 内蔵）。

- **`QuickTrim.exe`** … 単体の exe。ダブルクリックで起動します
- **`QuickTrim_v<版>_win64.zip`** … フォルダ型。展開した `QuickTrim\QuickTrim.exe` を起動します（単体 exe より起動が速い）

初回起動時に Windows SmartScreen の警告が出る場合は「詳細情報」→「実行」を選んでください。

## 主な機能
- **範囲の指定**: スライダー / 時刻入力（例 `00:01:23.500`）/ ±ボタン
- **サムネイル**: 開始・終了位置のフレームを、スライダーの動きに合わせてリアルタイムに表示
- **音声波形**: 選択範囲が色付きで見え、波形をクリックすると再生位置が移り、開始（緑）・終了（赤）の線はドラッグで動かせる（音声のない動画は「音声なし」と表示）
- **波形の拡大表示**: マウスホイール（または ＋／－キー・ボタン）で拡大・縮小、Shift＋ホイールや右ドラッグで左右に移動。拡大すると細かい波形を読み直すので、音の切れ目にぴったり合わせられる
- **再生**: 開始位置と終了位置の間の「再生」の欄で音声付き再生。再生位置は開始・終了とは別のシークバーで、開始〜終了の間を動かせる（「▶ 再生」「開始から再生」「終了の手前 3 秒を再生」）。「ここを開始に」「ここを終了に」（キー S / E）で再生位置を開始・終了にでき、再生中に開始・終了を動かしても再生は止まらない（Space: 一時停止／再開）
- **音声の前後に合わせる**: 範囲の中の音の出だし直前（0.2 秒前）と終わり直後（0.3 秒後）に、開始・終了をまとめて合わせる
- **高速変換**
  - 動画 → mp4（H.264 + AAC）。フルHDを超える動画は 1920x1080（縦動画は 1080x1920）に縮小、60fps 超は 60fps に
  - NVIDIA GPU ではデコード〜縮小〜エンコードを GPU 上で一貫処理。Intel QSV / AMD AMF にも対応し、使えない環境では CPU（x264）で変換
  - HDR 動画（iPhone の HLG など）は SDR に変換して色あせを防止
  - 音声 → m4a（AAC）
- **出力形式**: 自動（動画→mp4／音声→m4a）、mp3、m4a。mp3 / m4a を選ぶと動画からも音声だけを取り出す（mp3 は 320 / 192 / 128 kbps）
- **画質プリセット**: 高画質 / 標準 / 軽量（ビットレート上限 10 / 6 / 3 Mbps）

## 動作環境
Windows 10 / 11（64bit）

## 開発・ビルド
Python 3.10（`py -3.10`）を使います。依存パッケージは `build.ps1` が `.venv` に入れます。

```powershell
.\build.ps1           # 単体 exe → dist\QuickTrim.exe
.\build.ps1 -Folder   # フォルダ型 → build_out\dist\QuickTrim\ と dist\QuickTrim_v<版>_win64.zip
```

同梱する `assets\ffmpeg.exe` はリポジトリに含めていません（100MB を超えるため）。無ければ `build.ps1` が imageio-ffmpeg から取得します。
開発中に Python から直接起動するときは `QuickTrim.bat` を使います。

## ライセンス
QuickTrim のソースコードは [MIT License](LICENSE) です。

配布物には FFmpeg（GPL v3。gyan.dev の essentials ビルド）などのサードパーティ製ソフトウェアを同梱しています。
詳しくは [assets/LICENSES.txt](assets/LICENSES.txt) を参照してください。QuickTrim は ffmpeg.exe を別プロセスとして呼び出しているだけで、FFmpeg のコードを組み込んだり改変したりはしていません。
