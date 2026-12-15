"""QuickTrim - wav / mp4 をドラッグ＆ドロップして、開始・終了を指定し高速に軽量変換するツール。

・動画 → H.264 / 最大1920x1080(縦動画は1080x1920) / 最大60fps / AAC の軽量 mp4
         NVIDIA GPU ではデコード〜縮小〜エンコードを GPU 上で一貫処理（失敗時は自動で CPU 経路に切替）
         HDR(HLG / HDR10) 素材は SDR(BT.709) にトーンマップして色褪せを防ぐ
・音声 → AAC の軽量 m4a
"""
import json
import math
from array import array
import ctypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

APP_VERSION = "1.7.1"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
SETTINGS_PATH = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "QuickTrim", "settings.json")

# 画質プリセット: (NVENC/QSV/AMF の品質値, x264 CRF, 最大ビットレート(Mbps), 音声ビットレート)
PRESETS = {
    "高画質": (24, 21, 10, "192k"),
    "標準（おすすめ）": (28, 24, 6, "160k"),
    "軽量": (32, 28, 3, "128k"),
}
DEFAULT_PRESET = "標準（おすすめ）"
# 音声だけ取り出すときの mp3 のビットレート（画質プリセットに合わせる）
MP3_BITRATE = {"高画質": "320k", "標準（おすすめ）": "192k", "軽量": "128k"}
# 音声のビットレート: 表示名 → "source"（元と同じ）/ "preset"（画質に合わせる）/ kbps
AUDIO_BITRATES = {
    "元と同じ（おすすめ）": "source",
    "画質に合わせる": "preset",
    "320 kbps": 320, "256 kbps": 256, "192 kbps": 192, "160 kbps": 160, "128 kbps": 128, "96 kbps": 96,
}
DEFAULT_AUDIO_BITRATE = "元と同じ（おすすめ）"
AUDIO_KBPS_MIN, AUDIO_KBPS_MAX = 32, 320   # wav などの元が 320k より大きいときは 320k にする
MP3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)  # mp3 で使える値
# 出力形式: 表示名 → 内部名
OUT_FORMATS = {
    "自動（動画→mp4／音声→m4a）": "auto",
    "mp3（音声だけ取り出す）": "mp3",
    "m4a（音声だけ取り出す・AAC）": "m4a",
}
DEFAULT_FORMAT = "自動（動画→mp4／音声→m4a）"
MAX_FPS = 60

# 波形表示: モノラル 8kHz の PCM を受け取り、最大 WAVE_BINS 区間のピークに間引く
WAVE_RATE = 8000
WAVE_BINS = 4000
WAVE_WORKERS = 4         # 並列に動かす ffmpeg の数（HDD でのシーク増を考えて控えめ）
WAVE_MIN_SEGMENT = 120   # 1つの ffmpeg に任せる最短の秒数（短いファイルは分割しない）
# 波形の拡大表示: 表示できる最短の幅(秒)、1 回の拡大率、細かい波形を読み始めるまでの待ち(ms)
WAVE_ZOOM_MIN_SPAN = 0.5
WAVE_ZOOM_STEP = 1.5
WAVE_DETAIL_DELAY_MS = 150
WAVE_GRAB_PX = 6          # 開始・終了の線をつかめる距離（ピクセル）
# サムネイルの一覧（ドラッグ中にすぐ出す用）: 最大枚数、最小間隔(秒)、並列数
THUMB_CACHE_MAX = 120
THUMB_CACHE_MIN_STEP = 0.5
THUMB_CACHE_WORKERS = 3
THUMB_SETTLE_MS = 30     # スライダーがこの時間止まったら正確なフレームを作る
WAVE_COLORS = {"bg": "#1d2330", "bg_sel": "#263a52", "wave": "#56606f", "wave_sel": "#5ec8f2",
               "start": "#4cd964", "end": "#ff6b5e", "text": "#8a96a8"}

# NVDEC で確実にデコードできる組み合わせだけ GPU 一貫処理にする
GPU_CODECS = {"h264", "hevc", "av1", "vp9"}
GPU_PIXFMTS = {"yuv420p", "yuvj420p", "yuv420p10le"}

# HDR → SDR トーンマップ（CPU / zscale）
TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
           "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


# ---------------------------------------------------------------- ffmpeg 周り
def resource_path(name):
    """単体 exe では一時展開先（sys._MEIPASS）、開発時はスクリプトのフォルダから探す。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    for d in (base, os.path.join(base, "assets")):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return None


def find_ffmpeg():
    # exe の横に ffmpeg.exe を置けばそちらを優先（差し替え用）
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    local = os.path.join(here, "ffmpeg.exe")
    if os.path.isfile(local):
        return local
    bundled = resource_path("ffmpeg.exe")
    if bundled:
        return bundled
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW, **kw)


def detect_encoder(ffmpeg):
    """実際に短くエンコードしてみて、使えるハードウェアエンコーダを選ぶ。"""
    for enc in ("h264_nvenc", "h264_qsv", "h264_amf"):
        r = run([ffmpeg, "-hide_banner", "-f", "lavfi", "-i", "color=black:s=1280x720:d=0.5",
                 "-c:v", enc, "-f", "null", "-"])
        if r.returncode == 0:
            return enc
    return "libx264"


def detect_cuda_filters(ffmpeg):
    """CUDA のフレーム転送とスケーラが使えるか（GPU 一貫処理の前提）。"""
    r = run([ffmpeg, "-hide_banner", "-init_hw_device", "cuda=gpu", "-filter_hw_device", "gpu",
             "-f", "lavfi", "-i", "color=black:s=640x360:d=0.2",
             "-vf", "format=nv12,hwupload,scale_cuda=320:180,hwdownload,format=nv12", "-f", "null", "-"])
    return r.returncode == 0


class MediaInfo:
    def __init__(self):
        self.duration = 0.0
        self.width = self.height = 0      # 保存されている（回転前の）解像度
        self.codec = ""
        self.pix_fmt = ""
        self.fps = 0.0
        self.hdr = False
        self.rotation = 0                 # 表示時の回転（ffmpeg 表示値, 0/90/180/270）
        self.has_video = False
        self.has_audio = False
        self.audio_kbps = 0               # 先頭の音声トラックのビットレート（分からなければ 0）

    @property
    def display_size(self):
        if self.rotation in (90, 270):
            return self.height, self.width
        return self.width, self.height


def probe(ffmpeg, path):
    """ffmpeg -i の出力からメディア情報を読む。"""
    r = run([ffmpeg, "-hide_banner", "-i", path])
    text = r.stderr.decode("utf-8", "replace")
    info = MediaInfo()
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not m:
        raise RuntimeError("このファイルは読み込めませんでした。\n\n" + text[-800:])
    info.duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "Video:" in line and "attached pic" not in line and not info.has_video:
            vm = re.search(r"\b(\d{2,5})x(\d{2,5})\b", line)
            if not vm:
                continue
            info.has_video = True
            info.width, info.height = int(vm.group(1)), int(vm.group(2))
            cm = re.search(r"Video:\s*(\w+)", line)
            info.codec = cm.group(1) if cm else ""
            pm = re.search(r"\b(yuvj?\d{3}p\w*|nv12|p010\w*|gbrp\w*|rgb\w+|bgr\w+)\b", line)
            info.pix_fmt = pm.group(1) if pm else ""
            fm = re.search(r"([\d.]+)\s*fps", line)
            info.fps = float(fm.group(1)) if fm else 0.0
            info.hdr = "smpte2084" in line or "arib-std-b67" in line
            # 回転情報はストリーム行の直後の side data に出る
            for sub in lines[i + 1:i + 12]:
                if "Stream #" in sub:
                    break
                rm = re.search(r"rotation of (-?[\d.]+) degrees", sub)
                if rm:
                    info.rotation = int(round(float(rm.group(1)))) % 360
                    break
        elif "Audio:" in line and not info.has_audio:
            info.has_audio = True
            am = re.search(r"(\d+)\s*kb/s", line)
            if am:
                info.audio_kbps = int(am.group(1))
    if info.has_audio and not info.has_video and not info.audio_kbps:
        # 音声だけのファイルで、ストリームにビットレートが無いとき（opus など）は全体の値を使う
        bm = re.search(r"Duration:.*?bitrate:\s*(\d+)\s*kb/s", text)
        if bm:
            info.audio_kbps = int(bm.group(1))
    return info


def audio_kbps(info, choice, preset, kind):
    """出力する音声のビットレート(kbps)と、その決め方の説明。

    choice は AUDIO_BITRATES の値。"source" で元が分からないときは画質に合わせる。
    """
    note = ""
    if choice == "source" and info.audio_kbps:
        k = info.audio_kbps
        note = "元と同じ" if k <= AUDIO_KBPS_MAX else f"元は {k}kbps のため上限"
    elif isinstance(choice, int):
        k = choice
    else:
        k = int((MP3_BITRATE[preset] if kind == "mp3" else PRESETS[preset][3]).rstrip("k"))
        note = "元が不明のため画質に合わせる" if choice == "source" else "画質に合わせる"
    k = min(max(k, AUDIO_KBPS_MIN), AUDIO_KBPS_MAX)
    if kind == "mp3":
        # mp3 は決まった値しか使えないので、元を下回らない一番近い値にする（3% の誤差は許す）
        k = next((r for r in MP3_KBPS if r >= k * 0.97), MP3_KBPS[-1])
    return k, note


def fmt_time(sec):
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    s = sec - h * 3600 - m * 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def parse_time(text):
    text = text.strip().replace("：", ":")
    if not text:
        raise ValueError
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    return sec


def unique_path(path):
    base, ext = os.path.splitext(path)
    n = 1
    out = path
    while os.path.exists(out):
        n += 1
        out = f"{base}_{n}{ext}"
    return out


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(data):
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


# ---------------------------------------------------------------- コマンド生成
def target_box(info, limit1080):
    """縮小先の枠（縦動画は 1080x1920）。縮小不要なら None。"""
    w, h = info.display_size
    if not limit1080 or (max(w, h) <= 1920 and min(w, h) <= 1080):
        return None
    return (1920, 1080) if w >= h else (1080, 1920)


def video_encoder_args(enc, preset):
    q_hw, crf, maxrate, _ = PRESETS[preset]
    mr, buf = f"{maxrate}M", f"{maxrate * 2}M"
    if enc == "h264_nvenc":
        args = ["-c:v", enc, "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", str(q_hw),
                "-b:v", "0", "-maxrate", mr, "-bufsize", buf, "-spatial-aq", "1"]
    elif enc == "h264_qsv":
        args = ["-c:v", enc, "-preset", "faster", "-global_quality", str(q_hw), "-maxrate", mr, "-bufsize", buf]
    elif enc == "h264_amf":
        args = ["-c:v", enc, "-quality", "speed", "-rc", "qvbr", "-qvbr_quality_level", str(q_hw),
                "-maxrate", mr, "-bufsize", buf]
    else:
        args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-maxrate", mr, "-bufsize", buf]
    return args + ["-profile:v", "high"]


def gpu_filters(info, box):
    """NVDEC → (回転) → (fps制限) → scale_cuda → NVENC。HDR は縮小後に CPU でトーンマップ。"""
    f = []
    rot = {90: ["transpose_cuda=dir=cclock"], 270: ["transpose_cuda=dir=clock"],
           180: ["transpose_cuda=dir=clock", "transpose_cuda=dir=clock"]}.get(info.rotation, [])
    f += rot
    if info.fps > MAX_FPS + 0.5:
        f.append(f"fps={MAX_FPS}")
    out_fmt = "p010le" if info.hdr else "nv12"
    if box:
        f.append(f"scale_cuda={box[0]}:{box[1]}:force_original_aspect_ratio=decrease"
                 f":force_divisible_by=2:interp_algo=lanczos:format={out_fmt}")
    else:
        f.append(f"scale_cuda=trunc(iw/2)*2:trunc(ih/2)*2:format={out_fmt}")
    if info.hdr:
        f += [f"hwdownload,format={out_fmt}", TONEMAP]
    return ",".join(f)


def cpu_filters(info, box):
    f = []
    if info.fps > MAX_FPS + 0.5:
        f.append(f"fps={MAX_FPS}")
    if box:
        f.append(f"scale={box[0]}:{box[1]}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bicubic")
    else:
        f.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    f.append(TONEMAP if info.hdr else "format=yuv420p")
    return ",".join(f)


def output_kind(info, fmt):
    """実際に出力する形式（mp4 / m4a / mp3）。fmt は OUT_FORMATS の内部名。"""
    if fmt in ("mp3", "m4a"):
        return fmt
    return "mp4" if info.has_video else "m4a"


def build_commands(ffmpeg, path, info, start, length, out, enc, preset, limit1080, cuda_ok, fmt="auto",
                   abitrate="source"):
    """実行候補のコマンドを優先順に返す（先頭が失敗したら次を試す）。abitrate は AUDIO_BITRATES の値。"""
    head = [ffmpeg, "-hide_banner", "-y"]
    seek = ["-ss", f"{start:.3f}"]
    tail = ["-progress", "pipe:1", "-nostats", out]

    kind = output_kind(info, fmt)
    abr = f"{audio_kbps(info, abitrate, preset, kind)[0]}k"
    if kind == "mp3":
        # mp3 は 2ch まで。5.1ch などもステレオにまとめる
        return [("CPU", head + seek + ["-i", path, "-t", f"{length:.3f}", "-map", "0:a:0", "-vn", "-ac", "2",
                                       "-c:a", "libmp3lame", "-b:a", abr, "-id3v2_version", "3"]
                 + tail)]
    if kind == "m4a":
        return [("CPU", head + seek + ["-i", path, "-t", f"{length:.3f}", "-map", "0:a:0", "-vn",
                                       "-c:a", "aac", "-b:a", abr] + tail)]

    box = target_box(info, limit1080)
    common = ["-t", f"{length:.3f}", "-map", "0:v:0"]
    if info.has_audio:
        common += ["-map", "0:a:0"]
    enc_args = video_encoder_args(enc, preset)
    audio = (["-c:a", "aac", "-b:a", abr, "-ac", "2"] if info.has_audio else []) + ["-movflags", "+faststart"]

    cmds = []
    if (cuda_ok and enc == "h264_nvenc" and info.codec in GPU_CODECS and info.pix_fmt in GPU_PIXFMTS
            and info.rotation in (0, 90, 180, 270)):
        # 回転は transpose_cuda で画素に適用し、元の回転メタデータは 0 に上書きして二重回転を防ぐ
        rot_opts = ["-display_rotation", "0", "-noautorotate"] if info.rotation else []
        cmds.append(("GPU", head + rot_opts + ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
                     + seek + ["-i", path] + common + ["-vf", gpu_filters(info, box)]
                     + enc_args + audio + tail))
    cmds.append(("CPU", head + seek + ["-i", path] + common + ["-vf", cpu_filters(info, box)]
                 + enc_args + audio + tail))
    return cmds


try:
    import audioop  # Python 3.12 まで。C で絶対値の最大を求めるので array より約数倍速い

    def _peak16(data):
        return audioop.max(data, 2)
except ImportError:
    def _peak16(data):
        a = array("h")
        a.frombytes(bytes(data))
        if sys.byteorder != "little":
            a.byteswap()
        return max(max(a), -min(a))


def _wave_segment(ffmpeg, path, start, length, per, out, stop):
    """start 秒から length 秒（None なら最後まで）の音声を読み、per サンプルごとのピークを out に追加する。

    stop["flag"] が立ったら ffmpeg を止める。途中で止めたら False を返す。
    """
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.6f}"]
    if length is not None:
        cmd += ["-t", f"{length:.6f}"]
    cmd += ["-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(WAVE_RATE),
            "-c:a", "pcm_s16le", "-f", "s16le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    buf = bytearray()
    size = per * 2  # 16bit なので 1サンプル 2バイト
    try:
        while True:
            if stop["flag"]:
                return False
            data = proc.stdout.read(1 << 17)
            if not data:
                break
            buf += data
            pos = 0
            while len(buf) - pos >= size:
                out.append(_peak16(buf[pos:pos + size]))
                pos += size
            del buf[:pos]
        if len(buf) >= 2:
            out.append(_peak16(buf[:len(buf) & ~1]))
        proc.wait()
        return True
    finally:
        if proc.poll() is None:
            proc.kill()


_ssd_cache = {}


def is_ssd(path):
    """ファイルのあるドライブが SSD（シークの遅れが無い）と確認できたら True。

    HDD・USB 接続（多くは判別できない）・ネットワークなど、確認できないときは False。
    HDD で複数の ffmpeg が同じファイルのあちこちを読むとヘッドの移動が増え、1 本で順に読むより 2.5 倍遅くなるため。
    """
    drive = os.path.splitdrive(os.path.abspath(path))[0].upper()
    if len(drive) != 2 or drive[1] != ":" or os.name != "nt":
        return False
    if drive in _ssd_cache:
        return _ssd_cache[drive]
    result = False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = ctypes.c_void_p
        if k32.GetDriveTypeW(drive + "\\") == 3:  # DRIVE_FIXED
            h = k32.CreateFileW("\\\\.\\" + drive, 0, 3, None, 3, 0, None)
            if h and h != ctypes.c_void_p(-1).value:
                query = (ctypes.c_uint32 * 3)(7, 0, 0)   # StorageDeviceSeekPenaltyProperty, PropertyStandardQuery
                out = (ctypes.c_uint32 * 3)()             # Version, Size, IncursSeekPenalty
                ret = ctypes.c_uint32()
                ok = k32.DeviceIoControl(ctypes.c_void_p(h), 0x2D1400, query, ctypes.sizeof(query), out,
                                         ctypes.sizeof(out), ctypes.byref(ret), None)
                k32.CloseHandle(ctypes.c_void_p(h))
                result = bool(ok) and (out[2] & 0xFF) == 0
    except (OSError, AttributeError, ValueError):
        result = False
    _ssd_cache[drive] = result
    return result


WAVE_CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "QuickTrim", "wavecache")
WAVE_CACHE_KEEP = 300


def _wave_cache_path(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    import hashlib
    key = f"{os.path.abspath(path).lower()}|{st.st_size}|{st.st_mtime_ns}|{WAVE_RATE}|{WAVE_BINS}"
    return os.path.join(WAVE_CACHE_DIR, hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")


def load_wave_cache(path):
    """前に作った波形（同じパス・大きさ・更新日時のとき）。無ければ None。"""
    p = _wave_cache_path(path)
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        os.utime(p)  # 使ったものを新しく見せる（古いものから消すため）
        return d["peaks"], d["spb"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_wave_cache(path, peaks, spb):
    p = _wave_cache_path(path)
    if not p or not peaks or any(v is None for v in peaks):
        return
    try:
        os.makedirs(WAVE_CACHE_DIR, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"spb": spb, "peaks": peaks}, f, separators=(",", ":"))
        files = sorted((os.path.join(WAVE_CACHE_DIR, n) for n in os.listdir(WAVE_CACHE_DIR)),
                       key=os.path.getmtime, reverse=True)
        for old in files[WAVE_CACHE_KEEP:]:
            os.remove(old)
    except OSError:
        pass


def read_wave_peaks(ffmpeg, path, duration, on_update=None, should_stop=None, workers=WAVE_WORKERS):
    """先頭の音声トラックを 8kHz モノラルの 16bit PCM で受け取り、区間ごとのピーク(0〜32768)を返す。

    長いファイルは時間で分割して ffmpeg を並列に動かす（デコードが律速なので約3倍速くなる）。
    戻り値: (peaks, 1区間の秒数)。peaks の未読の部分は None。
    on_update(peaks, sec_per_bin) は途中経過で呼ばれる。
    should_stop() が True になったら ffmpeg を止めて None を返す。
    """
    total = max(1, int(duration * WAVE_RATE))
    per = max(1, math.ceil(total / WAVE_BINS))
    sec_per_bin = per / WAVE_RATE
    nbins = math.ceil(total / per)
    nseg = max(1, min(workers, int(duration // WAVE_MIN_SEGMENT), nbins))
    # 区間の境目はピークの区間に揃える。最後の区間は終わりまで読む（長さの誤差を吸収）
    bounds = [nbins * k // nseg for k in range(nseg + 1)]
    outs = [[] for _ in range(nseg)]
    stop = {"flag": False}
    results = [None] * nseg

    def work(k):
        b0, b1 = bounds[k], bounds[k + 1]
        length = None if k == nseg - 1 else (b1 - b0) * sec_per_bin
        try:
            results[k] = _wave_segment(ffmpeg, path, b0 * sec_per_bin, length, per, outs[k], stop)
        except Exception:
            results[k] = False

    def snapshot():
        peaks = []
        for k in range(nseg):
            got = outs[k][:]
            if k < nseg - 1:
                want = bounds[k + 1] - bounds[k]
                got = got[:want] + [None] * (want - len(got))
            peaks += got
        return peaks

    threads = [threading.Thread(target=work, args=(k,), daemon=True) for k in range(nseg)]
    for t in threads:
        t.start()
    last = time.time()
    while True:
        alive = [t for t in threads if t.is_alive()]
        if not alive:
            break
        if should_stop and should_stop():
            stop["flag"] = True
            for t in threads:
                t.join(timeout=5)
            return None
        alive[0].join(timeout=0.05)  # 終わったスレッドを待つと空回りして GIL を取り続けるので、動いているものを待つ
        if on_update and time.time() - last > 0.3:
            last = time.time()
            on_update(snapshot(), sec_per_bin)
    if not all(results):
        raise RuntimeError("波形の読み込みに失敗しました")
    return snapshot(), sec_per_bin


def thumb_cmd(ffmpeg, path, info, t, fast, size=(320, 180)):
    """t 秒のサムネイル 1 枚を PPM で標準出力に出すコマンド。

    fast=True はキーフレームだけをデコードする（t 以前の直近のキーフレーム。約半分の時間）。
    PNG ではなく PPM にするのは、圧縮の手間を省くため（Tk の PhotoImage はそのまま読める）。
    """
    pre = ["-skip_frame", "nokey", "-noaccurate_seek"] if fast else []
    return ([ffmpeg, "-hide_banner", "-loglevel", "error"] + pre
            + ["-ss", f"{t:.3f}", "-i", path, "-an", "-sn", "-dn", "-frames:v", "1",
               "-vf", thumb_filter(info, *size), "-f", "image2pipe", "-vcodec", "ppm", "-"])


def coarse_to_fine(n):
    """0..n-1 を、粗い間隔から細かい間隔へ埋まっていく順に並べる（一覧が早くから全体を覆うように）。"""
    order, seen = [], set()
    step = 1
    while step * 2 < n:
        step *= 2
    for i in (0, n - 1):
        order.append(i)
        seen.add(i)
    while step >= 1:
        for i in range(0, n, step):
            if i not in seen:
                seen.add(i)
                order.append(i)
        step //= 2
    return order


def thumb_filter(info, w=320, h=180):
    f = f"scale={w}:{h}:force_original_aspect_ratio=decrease"
    if info.hdr:
        f += "," + TONEMAP
    return f


# ---------------------------------------------------------------- プレビュー再生
PLAY_RATE = 48000      # 再生用の音声: 48kHz・ステレオ・16bit
PLAY_MAX_FPS = 30      # 再生用の映像は最大 30fps に間引く（表示が追いつくように）
PLAY_MAX_SIZE = (1280, 720)
TAIL_SECONDS = 3         # 「終了の手前を再生」で終了の何秒前から再生するか
REPLAY_DELAY_MS = 400    # 再生中に位置を動かしたあと、この時間動かなければ再生し直す

if os.name == "nt":
    import ctypes
    from ctypes import wintypes as _wt

    class _WAVEFORMATEX(ctypes.Structure):
        _fields_ = [("wFormatTag", _wt.WORD), ("nChannels", _wt.WORD), ("nSamplesPerSec", _wt.DWORD),
                    ("nAvgBytesPerSec", _wt.DWORD), ("nBlockAlign", _wt.WORD), ("wBitsPerSample", _wt.WORD),
                    ("cbSize", _wt.WORD)]

    class _WAVEHDR(ctypes.Structure):
        pass

    _WAVEHDR._fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", _wt.DWORD),
                         ("dwBytesRecorded", _wt.DWORD), ("dwUser", ctypes.c_size_t), ("dwFlags", _wt.DWORD),
                         ("dwLoops", _wt.DWORD), ("lpNext", ctypes.POINTER(_WAVEHDR)), ("reserved", ctypes.c_size_t)]

    class _MMTIME(ctypes.Structure):
        _fields_ = [("wType", _wt.UINT), ("u", _wt.DWORD), ("pad", _wt.DWORD)]

    try:
        _winmm = ctypes.WinDLL("winmm")
        _winmm.waveOutOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), _wt.UINT, ctypes.POINTER(_WAVEFORMATEX),
                                       ctypes.c_size_t, ctypes.c_size_t, _wt.DWORD]
        for _fn in ("waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite"):
            getattr(_winmm, _fn).argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), _wt.UINT]
        _winmm.waveOutGetPosition.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MMTIME), _wt.UINT]
        for _fn in ("waveOutReset", "waveOutClose", "waveOutPause", "waveOutRestart"):
            getattr(_winmm, _fn).argtypes = [ctypes.c_void_p]
    except (OSError, AttributeError):
        _winmm = None
else:
    _winmm = None


class AudioOut:
    """waveOut（Windows 標準の音声出力）で 48kHz・ステレオ・16bit の PCM を鳴らす。

    鳴らし終えたサンプル数から再生位置がわかるので、映像はこの位置に合わせて出す（音ズレしない）。
    """
    NBUF = 8
    BUF_BYTES = PLAY_RATE * 4 // 20   # 1つ 50ms
    WHDR_DONE = 1

    def __init__(self):
        if _winmm is None:
            raise OSError("waveOut が使えません")
        self.h = ctypes.c_void_p()
        fmt = _WAVEFORMATEX(1, 2, PLAY_RATE, PLAY_RATE * 4, 4, 16, 0)
        rc = _winmm.waveOutOpen(ctypes.byref(self.h), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0)
        if rc != 0:
            raise OSError(f"音声出力を開けませんでした（{rc}）")
        self.bufs = [ctypes.create_string_buffer(self.BUF_BYTES) for _ in range(self.NBUF)]
        self.hdrs = [_WAVEHDR() for _ in range(self.NBUF)]
        self.queued = [False] * self.NBUF
        self.lock = threading.Lock()
        self.closed = False
        self.eof = False

    def _reclaim(self):
        """鳴らし終えたバッファを回収し、空いているバッファの番号を返す（lock 内で呼ぶ）。"""
        free = None
        size = ctypes.sizeof(_WAVEHDR)
        for i in range(self.NBUF):
            if self.queued[i] and self.hdrs[i].dwFlags & self.WHDR_DONE:
                _winmm.waveOutUnprepareHeader(self.h, ctypes.byref(self.hdrs[i]), size)
                self.queued[i] = False
            if not self.queued[i] and free is None:
                free = i
        return free

    def feed(self, stream, stop):
        """stream（ffmpeg の標準出力）を最後まで流し込む。別スレッドで呼ぶ。"""
        size = ctypes.sizeof(_WAVEHDR)
        try:
            while not stop.is_set():
                with self.lock:
                    if self.closed:
                        return
                    i = self._reclaim()
                if i is None:
                    time.sleep(0.01)
                    continue
                data = stream.read(self.BUF_BYTES)
                n = len(data) & ~3
                if n == 0:
                    break
                with self.lock:
                    if self.closed:
                        return
                    hd = self.hdrs[i]
                    ctypes.memmove(self.bufs[i], data, n)
                    hd.lpData = ctypes.cast(self.bufs[i], ctypes.c_void_p)
                    hd.dwBufferLength = n
                    hd.dwFlags = 0
                    _winmm.waveOutPrepareHeader(self.h, ctypes.byref(hd), size)
                    _winmm.waveOutWrite(self.h, ctypes.byref(hd), size)
                    self.queued[i] = True
        except (OSError, ValueError):
            pass
        finally:
            self.eof = True

    def done(self):
        """流し込みが終わり、全部鳴らし終えたか。"""
        if not self.eof:
            return False
        with self.lock:
            return self.closed or all(not q or self.hdrs[i].dwFlags & self.WHDR_DONE
                                      for i, q in enumerate(self.queued))

    def position(self):
        """鳴らし終えた秒数。"""
        with self.lock:
            if self.closed:
                return 0.0
            m = _MMTIME(2, 0, 0)  # TIME_SAMPLES
            _winmm.waveOutGetPosition(self.h, ctypes.byref(m), ctypes.sizeof(_MMTIME))
            return m.u / PLAY_RATE

    def pause(self):
        with self.lock:
            if not self.closed:
                _winmm.waveOutPause(self.h)

    def resume(self):
        with self.lock:
            if not self.closed:
                _winmm.waveOutRestart(self.h)

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            _winmm.waveOutReset(self.h)
            size = ctypes.sizeof(_WAVEHDR)
            for i, q in enumerate(self.queued):
                if q:
                    _winmm.waveOutUnprepareHeader(self.h, ctypes.byref(self.hdrs[i]), size)
            _winmm.waveOutClose(self.h)


AUDIO_PAD_BEFORE = 0.2   # 「音声の前後に合わせる」で、音の出だしより前に残す秒数
AUDIO_PAD_AFTER = 0.3    # 音の終わりより後に残す秒数
AUDIO_BLOCK = 0.01       # 音量を測る単位（秒）


def find_audio_bounds(ffmpeg, path, start, length):
    """start 秒から length 秒の中で、音が鳴っている最初と最後の時刻（秒）を返す。無ければ None。

    10ms ごとの音量（RMS）を測り、雑音の大きさ（下から 10% の音量）より 12dB 以上大きいところを「音がある」とする。
    ただし -50dBFS より小さい音は無視し、いちばん大きいところより 30dB 以上小さい音も無視する。
    """
    r = run([ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
             "-i", path, "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(WAVE_RATE), "-f", "s16le", "-"])
    data = r.stdout
    step = int(WAVE_RATE * AUDIO_BLOCK) * 2
    n = len(data) // step
    if n == 0:
        return None
    try:
        import audioop
        levels = [audioop.rms(data[i * step:(i + 1) * step], 2) for i in range(n)]
    except ImportError:
        levels = []
        for i in range(n):
            a = array("h")
            a.frombytes(data[i * step:(i + 1) * step])
            levels.append(int(math.sqrt(sum(v * v for v in a) / len(a))))
    db = [20 * math.log10(v / 32768) if v > 0 else -120.0 for v in levels]
    floor = sorted(db)[len(db) // 10]
    thr = max(-50.0, floor + 12.0)
    thr = min(thr, max(db) - 30.0) if max(db) - 30.0 > -50.0 else thr
    loud = [i for i, v in enumerate(db) if v >= thr]
    if not loud:
        return None
    return start + loud[0] * AUDIO_BLOCK, start + (loud[-1] + 1) * AUDIO_BLOCK


def fit_size(src, box):
    """src(w,h) を box(w,h) に収まるよう縮小した偶数サイズ（拡大はしない）。"""
    sw, sh = max(1, src[0]), max(1, src[1])
    k = min(box[0] / sw, box[1] / sh, 1.0)
    return max(2, int(sw * k) // 2 * 2), max(2, int(sh * k) // 2 * 2)


class Player:
    """start 秒から until 秒までを再生する。映像は ffmpeg から rgb24 の生フレームを受け、音声は AudioOut で鳴らす。

    時計は音声の再生位置（音声が無い・鳴らせない・先に終わったときは実時間）。
    GUI は next_frame() を短い間隔で呼び、返ってきたフレームを表示する。
    """

    def __init__(self, ffmpeg, path, info, start, until, box):
        self.start, self.until = start, max(start + 0.05, until)
        self.stop_evt = threading.Event()
        self.procs = []
        self.frames = queue.Queue(maxsize=8)
        self.pending = None
        self.next_idx = 0
        self.video_eof = True
        self.audio = None
        self.audio_over = False   # 音声が先に終わり、実時間の時計に切り替えたか
        self.paused = False
        self.pause_at = 0.0
        self.wall_base = None     # 実時間の時計で 0 秒にあたる perf_counter の値
        self.preroll = False      # 最初の映像待ちで音声を止めているか
        length = f"{self.until - start:.3f}"
        base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-i", path, "-t", length]
        self.w = self.h = 0
        if info.has_video:
            self.w, self.h = fit_size(info.display_size, box)
            self.fps = min(info.fps or 30.0, PLAY_MAX_FPS)
            vf = f"scale={self.w}:{self.h}" + ("," + TONEMAP if info.hdr else "") + f",fps={self.fps:g}"
            p = self._spawn(base + ["-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
                                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
            self.video_eof = False
            threading.Thread(target=self._read_video, args=(p,), daemon=True).start()
        if info.has_audio:
            try:
                self.audio = AudioOut()
            except OSError:
                self.audio = None   # 音声出力が無い PC では映像だけ
            if self.audio:
                # 映像の最初のフレームが届くまで音声を止めておき、頭を揃える（4K などはデコーダの立ち上がりが遅い）
                self.preroll = info.has_video
                if self.preroll:
                    self.audio.pause()
                p = self._spawn(base + ["-map", "0:a:0", "-vn", "-ac", "2", "-ar", str(PLAY_RATE),
                                        "-f", "s16le", "-"])
                threading.Thread(target=self.audio.feed, args=(p.stdout, self.stop_evt), daemon=True).start()

    def _spawn(self, cmd):
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                             creationflags=NO_WINDOW)
        self.procs.append(p)
        return p

    def _read_video(self, proc):
        size = self.w * self.h * 3
        try:
            while not self.stop_evt.is_set():
                data = proc.stdout.read(size)
                if len(data) < size:
                    break
                while not self.stop_evt.is_set():
                    try:
                        self.frames.put(data, timeout=0.1)
                        break
                    except queue.Full:
                        pass
        except (OSError, ValueError):
            pass
        finally:
            self.video_eof = True

    def clock(self):
        """再生開始からの秒数。"""
        if self.audio and not self.audio_over:
            t = self.audio.position()
            if not self.audio.done():
                return t
            # 音声が先に終わった（音声の短いファイルなど）。ここからは実時間で進める
            self.audio_over = True
            self.wall_base = (self.pause_at if self.paused else time.perf_counter()) - t
        if self.wall_base is None:
            return 0.0
        return (self.pause_at if self.paused else time.perf_counter()) - self.wall_base

    def next_frame(self):
        """表示すべき時刻になった最新のフレーム（rgb24 の bytes）。新しいものが無ければ None。間に合わない分は捨てる。"""
        if self.preroll and (self.pending is not None or not self.frames.empty() or self.video_eof):
            self.preroll = False
            if not self.paused:
                self.audio.resume()
        t = self.clock()
        latest = None
        while True:
            if self.pending is None:
                try:
                    self.pending = self.frames.get_nowait()
                except queue.Empty:
                    break
                if self.wall_base is None and not self.audio:
                    self.wall_base = time.perf_counter()  # 映像だけのときは最初のフレームが来た時点を 0 秒に
                    t = 0.0
            if self.next_idx / self.fps <= t + 0.005:
                latest, self.pending = self.pending, None
                self.next_idx += 1
            else:
                break
        return latest

    def position(self):
        return min(self.until, self.start + self.clock())

    def finished(self):
        if self.start + self.clock() >= self.until - 0.001:
            return True
        video_done = self.video_eof and self.pending is None and self.frames.empty()
        audio_done = self.audio is None or self.audio.done()
        return video_done and audio_done

    def pause(self):
        if not self.paused:
            self.paused = True
            self.pause_at = time.perf_counter()
            if self.audio:
                self.audio.pause()

    def resume(self):
        if self.paused:
            if self.wall_base is not None:
                self.wall_base += time.perf_counter() - self.pause_at
            self.paused = False
            if self.audio and not self.preroll:
                self.audio.resume()

    def stop(self):
        self.stop_evt.set()
        for p in self.procs:
            try:
                p.kill()
            except OSError:
                pass
        if self.audio:
            self.audio.close()


# ---------------------------------------------------------------- GUI
class App:
    def __init__(self, root):
        self.root = root
        root.title(f"QuickTrim {APP_VERSION} - 切り出し＆軽量変換")
        root.geometry("1060x845")
        root.minsize(1000, 830)
        icon = resource_path("icon.ico")
        if icon:
            try:
                root.iconbitmap(default=icon)
            except tk.TclError:
                pass

        self.ffmpeg = find_ffmpeg()
        self.encoder = None
        self.cuda_ok = False
        self.path = None
        self.info = None
        self.proc = None
        self.busy = False
        self.cancelled = False
        self.current_out = None
        self.thumb_imgs = {}
        keys = ("start", "play", "end")   # 開始位置・再生位置・終了位置の欄
        self.thumb_seq = {k: 0 for k in keys}
        self.thumb_busy = {k: False for k in keys}   # 正確なフレームを作成中か
        self.thumb_proc = {k: None for k in keys}    # 作成中の ffmpeg（打ち切り用）
        self.thumb_jobs = {k: None for k in keys}    # 動きが止まるのを待つタイマー
        self.thumb_want = {k: None for k in keys}    # 次に作る (seq, 秒)
        self.thumb_shown = {k: ("none", 0) for k in keys}
        self.thumb_cache = None
        self.thumb_cache_seq = 0
        self.wave = None          # (peaks, 1区間の秒数)
        self.wave_state = "none"  # none / loading / ready / noaudio / error
        self.wave_seq = 0
        self.wave_redraw_job = None
        self.wave_drag = None
        self.wave_pan = None      # 右／中ボタンで波形を引っぱって動かしている途中 (x, 表示の左端)
        self.view = None          # 波形の表示範囲 (開始秒, 終了秒)。None は全体
        self.wave_detail = None   # 拡大時の細かい波形 (開始秒, 終了秒, peaks, 1区間の秒数)
        self.detail_seq = 0
        self.detail_stop = None
        self.detail_job = None
        self.detail_loading = False
        self.detail_failed = None
        self.player = None       # 再生中（一時停止中も含む）の Player。再生は「再生」の欄に出し、開始〜終了の間だけ
        self.play_img = None
        self.play_job = None
        self.replay_job = None    # 位置を動かした後、少し待ってから再生し直すタイマー
        self.marking = False
        self.playhead = None      # 再生位置（波形に白い線で出す）
        self.settings = load_settings()

        self._build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        if not self.ffmpeg:
            messagebox.showerror("ffmpeg が見つかりません",
                                 "ffmpeg.exe をこのツールと同じフォルダに置くか、PATH に追加してください。")
        else:
            self.status.set("GPUエンコーダを確認中…")
            threading.Thread(target=self._detect, daemon=True).start()

    # ---- 画面構築
    def _build(self):
        pad = {"padx": 10, "pady": 4}
        style = ttk.Style()
        style.configure("Big.TButton", font=("Yu Gothic UI", 12, "bold"), padding=8)

        self.drop = tk.Label(self.root, text="ここに wav / mp4 をドラッグ＆ドロップ\n（クリックでファイルを選択）",
                             font=("Yu Gothic UI", 13), bg="#eef3fb", fg="#345", relief="ridge",
                             bd=2, height=3, cursor="hand2")
        self.drop.pack(fill="x", **pad)
        self.drop.bind("<Button-1>", lambda e: self.browse())
        if HAS_DND:
            for w in (self.drop, self.root):
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", self.on_drop)

        self.info_var = tk.StringVar(value="ファイル未選択")
        ttk.Label(self.root, textvariable=self.info_var, font=("Yu Gothic UI", 10)).pack(anchor="w", **pad)

        thumbs = ttk.Frame(self.root)
        thumbs.pack(fill="x", **pad)
        self.thumb_lbl = {}
        panels = (("start", "開始位置", self.play_range), ("play", "再生（クリックで再生／一時停止）", self.toggle_play),
                  ("end", "終了位置", self.play_tail))
        for i, (key, title, fn) in enumerate(panels):
            f = ttk.LabelFrame(thumbs, text=title)
            f.grid(row=0, column=i, sticky="nsew", padx=5)
            thumbs.columnconfigure(i, weight=1)
            lbl = tk.Label(f, bg="#222", fg="#aaa", width=40, height=10, text="—", cursor="hand2")
            lbl.pack(padx=4, pady=4)
            lbl.bind("<Button-1>", lambda e, fn=fn: fn())
            self.thumb_lbl[key] = lbl

        pf = ttk.Frame(self.root)
        pf.pack(fill="x", padx=15, pady=(0, 2))
        self.play_btn = ttk.Button(pf, text="▶ 再生 (Space)", width=20, command=self.toggle_play)
        self.play_btn.pack(side="left")
        ttk.Button(pf, text="▶ 開始から再生", command=self.play_range).pack(side="left", padx=(6, 0))
        ttk.Button(pf, text=f"▶ 終了の手前 {TAIL_SECONDS:g} 秒を再生", command=self.play_tail
                   ).pack(side="left", padx=(6, 0))
        self.stop_btn = ttk.Button(pf, text="■ 停止", width=7, command=self.stop_play, state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 0))
        self.play_time = tk.StringVar(value="")
        ttk.Label(pf, textvariable=self.play_time, font=("Consolas", 10)).pack(side="left", padx=10)
        # 再生ボタンの段のすぐ下に「ここを開始に／終了に」
        mf = ttk.Frame(self.root)
        mf.pack(fill="x", padx=15, pady=(2, 2))
        self.mark_btns = {
            "start": ttk.Button(mf, text="ここを開始に (S)", width=20, command=lambda: self.mark("start"),
                                state="disabled"),
            "end": ttk.Button(mf, text="ここを終了に (E)", width=20, command=lambda: self.mark("end"),
                              state="disabled"),
        }
        self.mark_btns["start"].pack(side="left")
        self.mark_btns["end"].pack(side="left", padx=(6, 0))
        # Space でボタン自身も押されて二重に動かないよう、フォーカスを取らせない
        for w in pf.winfo_children() + mf.winfo_children():
            if isinstance(w, ttk.Button):
                w.configure(takefocus=False)

        tf = ttk.Frame(self.root)
        tf.pack(fill="x", **pad)
        tf.columnconfigure(1, weight=1)
        self.vars = {k: tk.DoubleVar(value=0) for k in ("start", "end", "play")}
        self.txts = {k: tk.StringVar(value=fmt_time(0)) for k in ("start", "end", "play")}
        self.scales = {}
        ttk.Label(tf, text="波形", width=4).grid(row=0, column=0, sticky="nw", pady=(2, 0))
        wf = ttk.Frame(tf)
        wf.grid(row=0, column=1, sticky="ew", padx=6, pady=(2, 0))
        wf.columnconfigure(0, weight=1)
        self.wave_cv = tk.Canvas(wf, height="66p", bg=WAVE_COLORS["bg"], highlightthickness=0)
        self.wave_cv.grid(row=0, column=0, sticky="ew")
        self.wave_sb = ttk.Scrollbar(wf, orient="horizontal", command=self.on_wave_scroll)
        self.wave_sb.grid(row=1, column=0, sticky="ew")
        self.wave_cv.bind("<Configure>", lambda e: self.schedule_wave_redraw())
        self.wave_cv.bind("<Button-1>", self.on_wave_press)
        self.wave_cv.bind("<B1-Motion>", self.on_wave_drag)
        self.wave_cv.bind("<ButtonRelease-1>", self.on_wave_release)
        self.wave_cv.bind("<Motion>", self.on_wave_motion)
        self.wave_cv.bind("<MouseWheel>", self.on_wave_wheel)
        self.wave_sb.bind("<MouseWheel>", self.on_wave_wheel)
        for b in (2, 3):
            self.wave_cv.bind(f"<Button-{b}>", self.on_wave_pan_press)
            self.wave_cv.bind(f"<B{b}-Motion>", self.on_wave_pan_drag)
            self.wave_cv.bind(f"<ButtonRelease-{b}>", lambda e: setattr(self, "wave_pan", None))
        zf = ttk.Frame(tf)
        zf.grid(row=0, column=2, columnspan=2, sticky="nw", pady=(2, 0))
        zb = ttk.Frame(zf)
        zb.pack(anchor="w")
        for text, fn in (("＋ 拡大", lambda: self.zoom(WAVE_ZOOM_STEP)), ("－ 縮小", lambda: self.zoom(1 / WAVE_ZOOM_STEP))):
            ttk.Button(zb, text=text, width=7, command=fn, takefocus=False).pack(side="left", padx=(0, 4))
        zb2 = ttk.Frame(zf)
        zb2.pack(anchor="w", pady=(3, 0))
        ttk.Button(zb2, text="範囲に合わせる", width=13, command=self.zoom_to_range, takefocus=False
                   ).pack(side="left", padx=(0, 4))
        ttk.Button(zb2, text="全体", width=5, command=self.zoom_all, takefocus=False).pack(side="left")
        self.zoom_var = tk.StringVar(value="表示: 全体")
        ttk.Label(zf, textvariable=self.zoom_var, foreground="#667", font=("Yu Gothic UI", 9)
                  ).pack(anchor="w", pady=(3, 0))
        for row, (key, label) in enumerate((("start", "開始"), ("end", "終了"), ("play", "再生")), start=1):
            ttk.Label(tf, text=label, width=4).grid(row=row, column=0, sticky="w")
            sc = ttk.Scale(tf, from_=0, to=1, variable=self.vars[key], orient="horizontal",
                           command=lambda v, k=key: self.on_scale(k))
            sc.grid(row=row, column=1, sticky="ew", padx=6, pady=3)
            ent = ttk.Entry(tf, textvariable=self.txts[key], width=14, font=("Consolas", 11), justify="center")
            ent.grid(row=row, column=2)
            ent.bind("<Return>", lambda e, k=key: self.on_entry(k))
            ent.bind("<FocusOut>", lambda e, k=key: self.on_entry(k))
            nudge = ttk.Frame(tf)
            nudge.grid(row=row, column=3, padx=4)
            for d, t in ((-1, "-1s"), (-0.1, "-0.1"), (0.1, "+0.1"), (1, "+1s")):
                ttk.Button(nudge, text=t, width=4, command=lambda k=key, d=d: self.nudge(k, d)).pack(side="left")
            self.scales[key] = sc
        self.len_var = tk.StringVar(value="切り出し長さ: —")
        lf = ttk.Frame(tf)
        lf.grid(row=4, column=1, columnspan=3, sticky="ew", padx=6)
        ttk.Label(lf, textvariable=self.len_var).pack(side="left")
        self.fit_btn = ttk.Button(lf, text="音声の前後に合わせる", command=self.fit_to_audio, takefocus=False)
        self.fit_btn.pack(side="left", padx=12)
        ttk.Label(lf, text="波形: クリックで再生位置を移動、緑・赤の線はドラッグで移動、ホイールで拡大・縮小、"
                           "Shift+ホイール・右ドラッグで左右に移動", foreground="#667"
                  ).pack(side="right")

        of = ttk.LabelFrame(self.root, text="出力設定")
        of.pack(fill="x", **pad)
        ttk.Label(of, text="形式").grid(row=0, column=0, padx=6, pady=4, sticky="w")
        fmt = self.settings.get("format")
        self.out_format = tk.StringVar(value=fmt if fmt in OUT_FORMATS else DEFAULT_FORMAT)
        ff = ttk.Frame(of)
        ff.grid(row=0, column=1, columnspan=3, sticky="w")
        fcb = ttk.Combobox(ff, textvariable=self.out_format, values=list(OUT_FORMATS), state="readonly", width=34)
        fcb.pack(side="left")
        fcb.bind("<<ComboboxSelected>>", lambda e: self.update_format_hint())
        self.format_hint = tk.StringVar(value="")
        ttk.Label(ff, textvariable=self.format_hint, foreground="#667").pack(side="left", padx=12)
        ttk.Label(of, text="画質").grid(row=1, column=0, padx=6, pady=4, sticky="w")
        preset = self.settings.get("preset")
        self.preset = tk.StringVar(value=preset if preset in PRESETS else DEFAULT_PRESET)
        qf = ttk.Frame(of)
        qf.grid(row=1, column=1, sticky="w")
        pcb = ttk.Combobox(qf, textvariable=self.preset, values=list(PRESETS), state="readonly", width=16)
        pcb.pack(side="left")
        pcb.bind("<<ComboboxSelected>>", lambda e: self.update_format_hint())
        ttk.Label(qf, text="音声").pack(side="left", padx=(14, 6))
        ab = self.settings.get("abitrate")
        self.abitrate = tk.StringVar(value=ab if ab in AUDIO_BITRATES else DEFAULT_AUDIO_BITRATE)
        acb = ttk.Combobox(qf, textvariable=self.abitrate, values=list(AUDIO_BITRATES), state="readonly", width=18)
        acb.pack(side="left")
        acb.bind("<<ComboboxSelected>>", lambda e: self.update_format_hint())
        self.limit1080 = tk.BooleanVar(value=self.settings.get("limit1080", True))
        ttk.Checkbutton(of, text="フルHDを超える動画は 1920x1080（縦動画は 1080x1920）に縮小",
                        variable=self.limit1080).grid(row=1, column=2, columnspan=2, padx=12, sticky="w")
        ttk.Label(of, text="保存先").grid(row=2, column=0, padx=6, pady=4, sticky="w")
        self.custom_outdir = self.settings.get("outdir") if os.path.isdir(self.settings.get("outdir") or "") else None
        self.outdir = tk.StringVar(value=self.custom_outdir or "（元ファイルと同じフォルダ）")
        ttk.Entry(of, textvariable=self.outdir, state="readonly").grid(row=2, column=1, columnspan=2,
                                                                       sticky="ew", padx=(0, 4))
        ob = ttk.Frame(of)
        ob.grid(row=2, column=3, padx=6)
        ttk.Button(ob, text="変更…", command=self.choose_outdir).pack(side="left")
        ttk.Button(ob, text="元に戻す", command=self.reset_outdir).pack(side="left", padx=(4, 0))
        of.columnconfigure(2, weight=1)

        bf = ttk.Frame(self.root)
        bf.pack(fill="x", **pad)
        self.go_btn = ttk.Button(bf, text="変換開始", style="Big.TButton", command=self.convert)
        self.go_btn.pack(side="left")
        self.cancel_btn = ttk.Button(bf, text="中止", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=8)
        ttk.Button(bf, text="ライセンス", command=self.show_licenses).pack(side="right")
        self.open_btn = ttk.Button(bf, text="出力フォルダを開く", command=self.open_folder, state="disabled")
        self.open_btn.pack(side="right", padx=8)
        self.progress = ttk.Progressbar(self.root, maximum=100)
        self.progress.pack(fill="x", **pad)
        self.status = tk.StringVar(value="")
        ttk.Label(self.root, textvariable=self.status).pack(anchor="w", **pad)
        self.last_output = None

        self.root.bind("<Control-o>", lambda e: self.browse())
        self.root.bind("<space>", lambda e: self._key(self.toggle_play))
        for ks, f in (("plus", WAVE_ZOOM_STEP), ("KP_Add", WAVE_ZOOM_STEP),
                      ("minus", 1 / WAVE_ZOOM_STEP), ("KP_Subtract", 1 / WAVE_ZOOM_STEP)):
            self.root.bind(f"<KeyPress-{ks}>", lambda e, f=f: self._key(lambda: self.zoom(f)))
        for k, key in (("s", "start"), ("e", "end")):
            self.root.bind(f"<KeyPress-{k}>", lambda e, key=key: self._key(lambda: self.mark(key)))
            self.root.bind(f"<KeyPress-{k.upper()}>", lambda e, key=key: self._key(lambda: self.mark(key)))
        if not HAS_DND:
            self.drop.config(text="クリックしてファイルを選択\n（ドラッグ＆ドロップには tkinterdnd2 が必要です）")

    def _detect(self):
        enc = detect_encoder(self.ffmpeg)
        cuda = enc == "h264_nvenc" and detect_cuda_filters(self.ffmpeg)
        names = {"h264_nvenc": "NVIDIA NVENC", "h264_qsv": "Intel QSV",
                 "h264_amf": "AMD AMF", "libx264": "CPU (x264)"}
        label = names[enc] + ("（GPU一貫処理）" if cuda else "")

        def apply():
            self.encoder, self.cuda_ok = enc, cuda
            if not self.busy:
                self.status.set(f"準備完了 — エンコーダ: {label}")
        self.root.after(0, apply)

    def persist(self):
        save_settings({"preset": self.preset.get(), "limit1080": bool(self.limit1080.get()),
                       "outdir": self.custom_outdir, "format": self.out_format.get(),
                       "abitrate": self.abitrate.get()})

    def fmt_key(self):
        return OUT_FORMATS.get(self.out_format.get(), "auto")

    def abitrate_key(self):
        return AUDIO_BITRATES.get(self.abitrate.get(), "source")

    def update_format_hint(self):
        """出力形式の横に、実際に何が出力されるかを出す（音声のビットレートも）。"""
        fmt, preset, choice = self.fmt_key(), self.preset.get(), self.abitrate_key()
        info = self.info
        if not info:
            text = {"mp3": "→ .mp3", "m4a": "→ .m4a（AAC）"}.get(fmt, "")
        else:
            kind = output_kind(info, fmt)
            text = {"mp3": "→ .mp3", "m4a": "→ .m4a（AAC", "mp4": "→ .mp4（H.264 + AAC"}[kind]
            if info.has_audio:
                k, note = audio_kbps(info, choice, preset, kind)
                text += ("（" if kind == "mp3" else " ") + f"{k}kbps" + (f"・{note}" if note else "") + "）"
            elif kind == "mp4":
                text += "・音声なし）"
            else:
                text += "）" if kind == "m4a" else ""
            if fmt in ("mp3", "m4a") and not info.has_audio:
                text = "⚠ この動画には音声がありません"
        self.format_hint.set(text)

    # ---- ファイル読み込み
    def on_drop(self, event):
        files = self.root.tk.splitlist(event.data)
        if files:
            self.load(files[0])

    def browse(self):
        if self.busy:
            return
        p = filedialog.askopenfilename(filetypes=[("動画/音声", "*.mp4 *.mov *.mkv *.m4v *.webm *.avi *.wav *.mp3 *.m4a *.flac"),
                                                  ("すべて", "*.*")])
        if p:
            self.load(p)

    def load(self, path):
        if self.busy or not self.ffmpeg:
            return
        if not os.path.isfile(path):
            messagebox.showwarning("QuickTrim", "ファイルをドロップしてください（フォルダは非対応です）。")
            return
        self.status.set("読み込み中…")
        self.root.config(cursor="watch")
        threading.Thread(target=self._load_worker, args=(path,), daemon=True).start()

    def _load_worker(self, path):
        try:
            info = probe(self.ffmpeg, path)
            err = None if (info.has_video or info.has_audio) else "映像・音声のどちらも見つかりませんでした。"
        except Exception as e:
            info, err = None, str(e)
        self.root.after(0, lambda: self._loaded(path, info, err))

    def _loaded(self, path, info, err):
        self.root.config(cursor="")
        if err:
            self.status.set("")
            messagebox.showerror("読み込みエラー", err)
            return
        self.stop_play()
        self.path, self.info = path, info
        if info.has_video:
            w, h = info.display_size
            extra = []
            if info.fps:
                extra.append(f"{info.fps:g}fps")
            if info.hdr:
                extra.append("HDR→SDR変換")
            if not info.has_audio:
                extra.append("音声なし")
            kind = f"動画 {w}x{h}" + (" " + " ".join(extra) if extra else "")
        else:
            kind = "音声のみ"
        if info.has_audio and info.audio_kbps:
            kind += f"  音声 {info.audio_kbps}kbps"
        self.info_var.set(f"{os.path.basename(path)}   [{kind} / {fmt_time(info.duration)}]")
        self.drop.config(text=os.path.basename(path) + "\n（別のファイルをドロップで差し替え）")
        for key in ("start", "end", "play"):
            self.scales[key].config(to=info.duration)
            self.thumb_shown[key] = ("none", 0)
            self.thumb_want[key] = None
        self.thumb_cache_seq += 1   # 前のファイルの一覧作りを止める。新しい一覧は波形ができてから
        self.thumb_cache = None
        self.set_time("start", 0)
        self.set_time("end", info.duration)
        self.seek(0)
        self.progress["value"] = 0
        self.open_btn.config(state="disabled")
        self.status.set("開始・終了を指定して「変換開始」を押してください")
        self.update_format_hint()
        if not info.has_video:
            for key in ("start", "end"):
                self.thumb_lbl[key].config(image="", text="（音声ファイル）", width=40, height=10)
            self._refresh_thumb("play")
        self.start_wave()

    # ---- 時間操作
    def set_time(self, key, sec):
        if not self.info:
            return
        if key == "play":
            self.seek(sec)
            return
        sec = min(max(0.0, sec), self.info.duration)
        self.vars[key].set(sec)
        self.txts[key].set(fmt_time(sec))
        self.update_len()
        self.on_time_changed(key)
        self.schedule_thumb(key)
        self.schedule_wave_redraw()

    def on_scale(self, key):
        if self.info:
            self.set_time(key, round(self.vars[key].get(), 2))

    def on_entry(self, key):
        if not self.info:
            return
        try:
            sec = parse_time(self.txts[key].get())
        except ValueError:
            self.txts[key].set(fmt_time(self.vars[key].get()))
            return
        if abs(sec - self.vars[key].get()) > 1e-6:
            self.set_time(key, sec)

    def nudge(self, key, d):
        if self.info:
            self.set_time(key, round(self.vars[key].get() + d, 3))

    def update_len(self):
        ln = self.vars["end"].get() - self.vars["start"].get()
        self.len_var.set("⚠ 終了は開始より後にしてください" if ln <= 0 else f"切り出し長さ: {fmt_time(ln)}")

    # ---- サムネイル
    # ドラッグ中は、読み込み時に作っておいたキーフレームの一覧（thumb_cache）から一番近い 1 枚をすぐ出し、
    # 動きが THUMB_SETTLE_MS 止まったら正確なフレームを作って差し替える。
    # 一覧がその付近にまだ無いときは、ffmpeg を 1 本ずつ、終わりしだい最新の位置で作り直して出し続ける。
    def thumb_time(self, key):
        t = self.vars[key].get()
        if key == "end" or (key == "play" and t > self.info.duration - 0.1):
            return max(0.0, t - 0.1)  # 最後ちょうどのフレームは無いことがある
        return t

    def schedule_thumb(self, key):
        if not (self.info and self.info.has_video):
            return
        self.thumb_seq[key] += 1
        t = self.thumb_time(key)
        self.show_cached_thumb(key, t)
        self.thumb_want[key] = (self.thumb_seq[key], t)
        job = self.thumb_jobs[key]
        if job:
            self.root.after_cancel(job)
            self.thumb_jobs[key] = None
        if self.thumb_shown[key][0] == "cache":
            # 一覧の 1 枚で代用できている間は、動きが止まるまで正確なフレームを作らない。古い位置の作成は打ち切る
            proc = self.thumb_proc[key]
            if proc:
                try:
                    proc.kill()
                except OSError:
                    pass
            self.thumb_jobs[key] = self.root.after(THUMB_SETTLE_MS, lambda: self._kick_if_idle(key))
        elif not self.thumb_busy[key]:
            self._kick_thumb(key)

    def _kick_if_idle(self, key):
        self.thumb_jobs[key] = None
        if not self.thumb_busy[key]:
            self._kick_thumb(key)

    def _kick_thumb(self, key):
        want = self.thumb_want[key]
        if not want or not (self.info and self.info.has_video):
            return
        self.thumb_want[key] = None
        self.thumb_busy[key] = True
        args = (key, want[0], want[1], self.path, self.info)
        threading.Thread(target=self._thumb_worker, args=args, daemon=True).start()

    def _thumb_worker(self, key, seq, t, path, info):
        data = None
        try:
            proc = subprocess.Popen(thumb_cmd(self.ffmpeg, path, info, t, fast=False), stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            self.thumb_proc[key] = proc
            out, _ = proc.communicate()
            if proc.returncode == 0 and out:
                data = out
        except Exception:
            pass
        finally:
            self.thumb_proc[key] = None
        try:
            self.root.after(0, lambda: self._thumb_done(key, seq, path, data))
        except (tk.TclError, RuntimeError):
            pass

    def _thumb_done(self, key, seq, path, data):
        self.thumb_busy[key] = False
        if data and path == self.path:
            # 位置が変わっていなければ正確なフレームを出す。動いている最中は一覧の 1 枚を優先し、
            # 一覧がその付近にまだ無いときだけ、少し前の位置の正確なフレームで代用する
            if seq == self.thumb_seq[key] or (self.thumb_shown[key][0] != "cache" and seq > self.thumb_shown[key][1]):
                self._show_thumb(key, data, ("exact", seq))
        self._kick_thumb(key)

    def _show_thumb(self, key, data, shown):
        if self.player and key == "play":
            return  # 再生中。止めたときに出し直す
        try:
            img = tk.PhotoImage(data=data)
        except tk.TclError:
            return
        self.thumb_imgs[key] = img
        self.thumb_shown[key] = shown
        self.thumb_lbl[key].config(image=img, text="", width=320, height=180)

    def show_cached_thumb(self, key, t):
        c = self.thumb_cache
        if not c or c["path"] != self.path:
            return
        n = len(c["frames"])
        i = min(n - 1, max(0, int(t / c["step"])))
        for d in range(0, 4):  # 近くにまだ無ければ、前後 3 枚まで探す
            for j in (i - d, i + d):
                if 0 <= j < n and c["frames"][j]:
                    shown = ("cache", j, self.thumb_seq[key])
                    if self.thumb_shown[key][:2] == shown[:2]:
                        self.thumb_shown[key] = shown  # 同じ 1 枚なら作り直さない
                    else:
                        self._show_thumb(key, c["frames"][j], shown)
                    return
        if self.thumb_shown[key][0] == "cache":
            self.thumb_shown[key] = ("stale", 0)  # 近くに一覧が無い。正確なフレームが届きしだい出す

    def start_thumb_cache(self):
        self.thumb_cache_seq += 1
        self.thumb_cache = None
        if not self.info.has_video or self.info.duration <= 0:
            return
        n = max(2, min(THUMB_CACHE_MAX, int(self.info.duration / THUMB_CACHE_MIN_STEP)))
        step = self.info.duration / n
        self.thumb_cache = {"path": self.path, "step": step, "frames": [None] * n}
        args = (self.thumb_cache_seq, self.path, self.info, n, step)
        threading.Thread(target=self._thumb_cache_worker, args=args, daemon=True).start()

    def _thumb_cache_worker(self, seq, path, info, n, step):
        order = coarse_to_fine(n)
        lock = threading.Lock()

        def work():
            while seq == self.thumb_cache_seq:
                with lock:
                    if not order:
                        return
                    i = order.pop(0)
                try:
                    t = (i + 0.5) * step
                    r = run(thumb_cmd(self.ffmpeg, path, info, t, fast=True))
                    if r.returncode != 0 or not r.stdout:
                        # 最後のキーフレームより後ろでは fast だと何も出ない（終了コードは 0）ので通常の方法で
                        r = run(thumb_cmd(self.ffmpeg, path, info, t, fast=False))
                except Exception:
                    continue
                if r.returncode == 0 and r.stdout:
                    data = r.stdout
                    try:
                        self.root.after(0, lambda i=i, d=data: self._thumb_cached(seq, i, d))
                    except (tk.TclError, RuntimeError):
                        return

        threads = [threading.Thread(target=work, daemon=True) for _ in range(THUMB_CACHE_WORKERS)]
        for t in threads:
            t.start()

    def _thumb_cached(self, seq, i, data):
        if seq != self.thumb_cache_seq or not self.thumb_cache:
            return
        self.thumb_cache["frames"][i] = data
        # まだ何も出ていない側は、できたものですぐ埋める
        for key in ("start", "end"):
            if self.thumb_shown[key][0] == "none":
                self.show_cached_thumb(key, self.thumb_time(key))

    # ---- 音声波形
    def start_wave(self):
        self.wave_seq += 1
        self.wave = None
        self.view = None
        self._drop_detail()
        self._update_zoom_ui()
        if not self.info.has_audio:
            self.wave_state = "noaudio"
            self.start_thumb_cache()
        else:
            cached = load_wave_cache(self.path)
            if cached:
                self._set_wave(self.wave_seq, cached[0], cached[1], "ready")
            else:
                self.wave_state = "loading"
                args = (self.wave_seq, self.path, self.info.duration)
                threading.Thread(target=self._wave_worker, args=args, daemon=True).start()
        self.schedule_wave_redraw()

    def _wave_worker(self, seq, path, duration):
        def post(peaks, spb, state):
            try:
                self.root.after(0, lambda: self._set_wave(seq, peaks, spb, state))
            except (tk.TclError, RuntimeError):
                pass  # ウィンドウを閉じた後
        try:
            workers = WAVE_WORKERS if is_ssd(path) else 1
            res = read_wave_peaks(self.ffmpeg, path, duration, lambda p, s: post(p, s, "loading"),
                                  lambda: seq != self.wave_seq, workers=workers)
        except Exception:
            res = False
        if res is None:
            return  # 別のファイルに切り替わった
        if res and res[0]:
            save_wave_cache(path, res[0], res[1])
            post(res[0], res[1], "ready")
        else:
            post(None, 0, "error")

    def _set_wave(self, seq, peaks, spb, state):
        if seq != self.wave_seq:
            return
        self.wave = (peaks, spb) if peaks else None
        self.wave_state = state
        self.schedule_wave_redraw()
        if state == "ready" and self.view:
            self._want_detail()
        if state in ("ready", "error"):
            # サムネイル一覧は波形の後に作る（同時だと同じファイルを取り合い、HDD では波形が大幅に遅れる）
            self.start_thumb_cache()

    def schedule_wave_redraw(self):
        if self.wave_redraw_job is None:
            self.wave_redraw_job = self.root.after_idle(self.draw_wave)

    def wave_span(self):
        """波形を描く横の範囲（ピクセル）。シークバーのつまみの位置と揃える。"""
        w = self.wave_cv.winfo_width()
        x0, x1 = 0, w
        try:
            sc = self.scales["start"]
            a = sc.coords(0)[0]
            b = sc.coords(float(sc.cget("to")))[0]
            if 0 <= a < b <= w:
                x0, x1 = a, b
        except (tk.TclError, IndexError, ValueError):
            pass
        return x0, x1

    def wave_view(self):
        """波形の表示範囲 (開始秒, 終了秒)。"""
        if self.view:
            return self.view
        return 0.0, max(self.info.duration if self.info else 0, 1e-6)

    def _t2x(self, t, x0, x1, vs, ve):
        return x0 + (x1 - x0) * (t - vs) / (ve - vs)

    def draw_wave(self):
        self.wave_redraw_job = None
        cv, c = self.wave_cv, WAVE_COLORS
        cv.delete("all")
        w, h = cv.winfo_width(), cv.winfo_height()
        if w < 10 or h < 10:
            return
        info = self.info
        if not info:
            cv.create_text(w / 2, h / 2, text="ファイルを読み込むと音声波形を表示します",
                           fill=c["text"], font=("Yu Gothic UI", 10))
            return
        x0, x1 = self.wave_span()
        vs, ve = self.wave_view()
        s, e = self.vars["start"].get(), self.vars["end"].get()
        sx = self._t2x(s, x0, x1, vs, ve)
        ex = self._t2x(e, x0, x1, vs, ve)
        csx, cex = min(max(sx, x0), x1), min(max(ex, x0), x1)
        if cex > csx:
            cv.create_rectangle(csx, 0, cex, h, fill=c["bg_sel"], width=0)
        mid = h / 2
        msg = {"noaudio": "音声なし", "loading": "波形を読み込み中…",
               "error": "波形を読み込めませんでした"}.get(self.wave_state)
        if self.wave:
            peaks, spb = self.wave
            top = max((v for v in peaks if v is not None), default=0) or 1
            amp = (h / 2 - 3)
            n = len(peaks)
            d = self.wave_detail
            tpp = (ve - vs) / (x1 - x0)  # 1ピクセルの秒数
            for px in range(int(x0), int(math.ceil(x1))):
                t0 = vs + (px - x0) * tpp
                t1 = t0 + tpp
                vals = None
                if d and d[0] <= t0 and t1 <= d[1] + d[3]:
                    # 拡大時の細かい波形
                    a, dpk, dspb = d[0], d[2], d[3]
                    i0 = int((t0 - a) / dspb)
                    i1 = min(len(dpk), max(i0 + 1, int(math.ceil((t1 - a) / dspb))))
                    if i0 < len(dpk):
                        vals = dpk[i0:i1]
                if vals is None:
                    i0 = int(t0 / spb)
                    if i0 >= n:
                        break
                    i1 = min(n, max(i0 + 1, int(math.ceil(t1 / spb))))
                    vals = [p for p in peaks[i0:i1] if p is not None]
                if not vals:
                    continue  # まだ読み込んでいない部分
                v = min(1.0, max(vals) / top)
                y = max(0.5, amp * v)
                col = c["wave_sel"] if sx <= px + 0.5 <= ex else c["wave"]
                cv.create_line(px, mid - y, px, mid + y + 1, fill=col)
            if self.wave_state == "loading":
                msg = "波形を読み込み中…"
            else:
                msg = None
            if self.view and not msg and self.detail_loading and not self._detail_ok():
                cv.create_text(x1 - 4, 3, text="細かい波形を読み込み中…", anchor="ne", fill="#8a96a8",
                               font=("Yu Gothic UI", 8))
        else:
            cv.create_line(x0, mid, x1, mid, fill=c["wave"])
        if msg:
            cv.create_text(w / 2, h / 2, text=msg, fill="#c8d2e0" if self.wave else c["text"],
                           font=("Yu Gothic UI", 11, "bold" if msg == "音声なし" else "normal"))
        # 開始=上の三角、終了=下の三角。表示の外にあるときは端に外向きの三角だけ出す
        for x, col, y, tip in ((sx, c["start"], 0, 8), (ex, c["end"], h, h - 8)):
            if x0 - 0.5 <= x <= x1 + 0.5:
                cv.create_line(x, 0, x, h, fill=col, width=2)
                cv.create_polygon(x - 6, y, x + 6, y, x, tip, fill=col, outline="")
            else:
                ox, dx = (x0, -1) if x < x0 else (x1, 1)
                cy = 6 if y == 0 else h - 6
                cv.create_polygon(ox + dx * 1, cy - 6, ox + dx * 1, cy + 6, ox + dx * 9, cy, fill=col, outline="")
        if self.playhead is not None:
            px = self._t2x(self.playhead, x0, x1, vs, ve)
            if not x0 - 0.5 <= px <= x1 + 0.5:
                px = -10
            cv.create_line(px, 0, px, h, fill="#ffffff", width=1, tags="playhead")
        if (self.view and not self.detail_job and not self.detail_loading and self.view != self.detail_failed
                and not self._detail_ok()):
            self._want_detail()

    def set_playhead(self, t):
        """再生位置の線を動かす（None で消す）。波形全体は描き直さずに線だけ動かす。"""
        self.playhead = t
        cv = self.wave_cv
        if t is not None and self.view and self.info and self.player is not None and not self.player.paused:
            vs, ve = self.view
            if not vs <= t <= ve:
                # 再生が表示の外に出たら、表示を送る
                span = ve - vs
                self.set_view(t - span * 0.05, t + span * 0.95)
                return
        if t is None or not self.info or not cv.find_withtag("playhead"):
            self.schedule_wave_redraw()
            return
        x0, x1 = self.wave_span()
        vs, ve = self.wave_view()
        px = self._t2x(t, x0, x1, vs, ve)
        if not x0 - 0.5 <= px <= x1 + 0.5:
            px = -10
        cv.coords("playhead", px, 0, px, cv.winfo_height())

    # ---- 波形の拡大表示
    def set_view(self, vs, ve):
        """波形の表示範囲を変える（全体以上なら全体に戻す）。"""
        if not self.info:
            return
        dur = self.info.duration
        span = min(max(ve - vs, WAVE_ZOOM_MIN_SPAN), dur)
        if span >= dur * 0.999:
            self.view = None
        else:
            vs = min(max(vs, 0.0), dur - span)
            self.view = (vs, vs + span)
        self._update_zoom_ui()
        self.schedule_wave_redraw()
        if self.view:
            self._want_detail()

    def zoom(self, factor, anchor=None):
        """factor 倍に拡大（1 未満で縮小）。anchor の時刻は画面上の位置を変えない。"""
        if not self.info:
            return
        vs, ve = self.wave_view()
        if anchor is None:
            ph = self.play_pos()
            anchor = ph if vs <= ph <= ve else (vs + ve) / 2
        frac = (anchor - vs) / (ve - vs)
        span = (ve - vs) / factor
        self.set_view(anchor - frac * span, anchor - frac * span + span)

    def zoom_all(self):
        if self.info:
            self.set_view(0, self.info.duration)

    def zoom_to_range(self):
        """開始〜終了が画面いっぱいになるように拡大（両側に少し余白）。"""
        if not self.info:
            return
        s, e = self.vars["start"].get(), self.vars["end"].get()
        span = max(e - s, WAVE_ZOOM_MIN_SPAN)
        m = span * 0.05
        c = (s + e) / 2
        self.set_view(c - span / 2 - m, c + span / 2 + m)

    def _update_zoom_ui(self):
        if not self.info or not self.view:
            self.wave_sb.set(0, 1)
            self.zoom_var.set("表示: 全体")
            return
        vs, ve = self.view
        dur = max(self.info.duration, 1e-6)
        self.wave_sb.set(vs / dur, ve / dur)
        self.zoom_var.set(f"表示: ×{dur / (ve - vs):.1f}（幅 {ve - vs:.2f} 秒）")

    def on_wave_scroll(self, *args):
        """波形の下のスクロールバー。"""
        if not self.info or not self.view:
            return
        vs, ve = self.view
        span = ve - vs
        if args[0] == "moveto":
            nvs = float(args[1]) * self.info.duration
        else:
            step = span * (0.9 if args[2] == "pages" else 0.1)
            nvs = vs + int(args[1]) * step
        self.set_view(nvs, nvs + span)

    def on_wave_wheel(self, event):
        if not self.info:
            return
        notches = event.delta / 120
        if event.state & 0x0001:  # Shift: 左右に移動
            if self.view:
                vs, ve = self.view
                d = -(ve - vs) * 0.1 * notches
                self.set_view(vs + d, ve + d)
            return
        anchor = None
        if event.widget is self.wave_cv:
            x0, x1 = self.wave_span()
            if x0 <= event.x <= x1:
                anchor = self._wave_x_to_time(event.x)
        self.zoom(WAVE_ZOOM_STEP ** notches, anchor)

    def on_wave_pan_press(self, event):
        if self.info and self.view:
            self.wave_pan = (event.x, self.view[0])

    def on_wave_pan_drag(self, event):
        if not self.wave_pan or not self.info or not self.view:
            return
        x, vs0 = self.wave_pan
        x0, x1 = self.wave_span()
        span = self.view[1] - self.view[0]
        nvs = vs0 - (event.x - x) / max(1, x1 - x0) * span
        self.set_view(nvs, nvs + span)

    # 拡大したときは、表示範囲（とその前後）だけを細かく読み直す
    def _detail_need(self):
        """今の表示で 1 区間に許される秒数（1 ピクセル分）。"""
        x0, x1 = self.wave_span()
        vs, ve = self.wave_view()
        return (ve - vs) / max(1, x1 - x0)

    def _detail_ok(self):
        """全体の波形か、読み込み済みの細かい波形で、今の表示を十分な細かさで描けるか。"""
        if not self.view or not self.wave:
            return True
        need = self._detail_need()
        if self.wave[1] <= need:
            return True
        d = self.wave_detail
        vs, ve = self.view
        return bool(d) and d[0] <= vs + 1e-6 and ve <= d[1] + d[3] and d[3] <= need * 1.01

    def _drop_detail(self):
        self.detail_seq += 1
        if self.detail_stop:
            self.detail_stop["flag"] = True
        self.detail_stop = None
        self.detail_loading = False
        if self.detail_job:
            self.root.after_cancel(self.detail_job)
            self.detail_job = None
        self.wave_detail = None

    def _want_detail(self):
        if self.detail_job:
            self.root.after_cancel(self.detail_job)
        self.detail_job = self.root.after(WAVE_DETAIL_DELAY_MS, self._load_detail)

    def _load_detail(self):
        self.detail_job = None
        if (not self.info or not self.view or not self.wave or self.wave_state != "ready"
                or self._detail_ok()):
            return
        x0, x1 = self.wave_span()
        px = max(1, int(x1 - x0))
        vs, ve = self.view
        span = ve - vs
        a = max(0.0, vs - span / 2)
        b = min(self.info.duration, ve + span / 2)
        per = max(1, int(span * WAVE_RATE / (2 * px)))  # 1 ピクセルに 2 区間
        if self.detail_stop:
            self.detail_stop["flag"] = True
        self.detail_seq += 1
        seq, stop = self.detail_seq, {"flag": False}
        self.detail_stop = stop
        self.detail_loading = True
        ffmpeg, path = self.ffmpeg, self.path

        def work():
            out = []
            try:
                ok = _wave_segment(ffmpeg, path, a, b - a, per, out, stop)
            except Exception:
                ok = False
            try:
                self.root.after(0, lambda: self._set_detail(seq, a, b, out if ok else None, per / WAVE_RATE))
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=work, daemon=True).start()

    def _set_detail(self, seq, a, b, peaks, spb):
        if seq != self.detail_seq:
            return
        self.detail_loading = False
        self.detail_stop = None
        if peaks:
            self.wave_detail = (a, min(b, a + len(peaks) * spb), peaks, spb)
        else:
            self.detail_failed = self.view  # 同じ表示で読み直し続けないように
        self.schedule_wave_redraw()

    # ---- 再生（「再生」の欄で。再生位置は開始・終了とは別に持ち、開始〜終了の間だけ動く）
    def _key(self, fn):
        """キー操作。時刻の入力欄などで文字を打っているときは何もしない。"""
        w = self.root.focus_get()
        if isinstance(w, (tk.Entry, ttk.Entry, ttk.Combobox)):
            return
        fn()

    def play_pos(self):
        return self.vars["play"].get()

    def _set_pos(self, sec):
        """再生位置を開始〜終了の間に収めて記録し、波形の線を動かす。"""
        s, e = self.vars["start"].get(), self.vars["end"].get()
        sec = min(max(sec, s), max(s, e))
        self.vars["play"].set(sec)
        self.txts["play"].set(fmt_time(sec))
        self.set_playhead(sec)
        return sec

    def seek(self, sec):
        """再生位置を移す。再生中なら止めてその位置の画面を見せ、動きが止まったらそこから再生し直す。"""
        if not self.info:
            return
        playing = (self.player is not None and not self.player.paused) or self.replay_job is not None
        self._halt_player()
        self._set_pos(sec)
        self._refresh_thumb("play")
        if playing:
            self.replay_job = self.root.after(REPLAY_DELAY_MS, self._replay)
        self._update_play_ui()

    def _replay(self):
        self.replay_job = None
        if self.info and self.player is None:
            self.start_play()

    def _halt_player(self):
        """再生を止める（位置はそのまま。欄の出し直しは呼んだ側で）。"""
        for job in ("play_job", "replay_job"):
            if getattr(self, job):
                self.root.after_cancel(getattr(self, job))
                setattr(self, job, None)
        if self.player:
            self.player.stop()
            self.player = None
        self.play_img = None

    def toggle_play(self):
        if not self.info:
            return
        p = self.player
        if p:
            if p.paused:
                p.resume()
            else:
                p.pause()
            self._update_play_ui()
        elif self.replay_job:
            self.stop_play()  # 位置を動かした直後の「再生し直し待ち」を取り消す
        else:
            self.start_play()

    def play_range(self):
        """開始から再生。"""
        if self.info:
            self.start_play(self.vars["start"].get())

    def play_tail(self):
        """終了の手前 TAIL_SECONDS 秒から再生。"""
        if self.info:
            s, e = self.vars["start"].get(), self.vars["end"].get()
            self.start_play(max(s, e - TAIL_SECONDS))

    def start_play(self, start=None):
        self._halt_player()
        s, e = self.vars["start"].get(), self.vars["end"].get()
        a = self.play_pos() if start is None else start
        if a >= e - 0.05:
            a = s  # 終わりまで来ていたら開始から
        a = self._set_pos(a)
        if e - a <= 0.05:
            self.status.set("範囲が短すぎて再生できません")
            self._refresh_thumb("play")
            self._update_play_ui()
            return
        self.player = Player(self.ffmpeg, self.path, self.info, a, e, (320, 180))
        if self.player.w:
            self.play_img = tk.PhotoImage(width=self.player.w, height=self.player.h)
            self.thumb_lbl["play"].config(image=self.play_img, text="", width=320, height=180)
        self._update_play_ui()
        self._play_tick()

    def stop_play(self):
        self._halt_player()
        self._refresh_thumb("play")
        self._update_play_ui()

    def _refresh_thumb(self, key):
        """欄にその位置のサムネイルを出し直す。"""
        if not self.info:
            return
        if self.info.has_video:
            self.thumb_shown[key] = ("none", 0)
            self.schedule_thumb(key)
        elif key == "play":
            self.thumb_lbl[key].config(image="", text=f"（音声ファイル）\n{fmt_time(self.play_pos())}",
                                       width=40, height=10)
        else:
            self.thumb_lbl[key].config(image="", text="（音声ファイル）", width=40, height=10)

    def _update_play_ui(self):
        p = self.player
        if p:
            self.play_btn.config(text="▶ 再開 (Space)" if p.paused else "❚❚ 一時停止 (Space)")
        else:
            self.play_btn.config(text="▶ 再生 (Space)")
        self.stop_btn.config(state="normal" if (p or self.replay_job) else "disabled")
        for b in self.mark_btns.values():
            b.config(state="normal" if self.info else "disabled")
        if not p:
            self.play_time.set("")

    def _play_tick(self):
        self.play_job = None
        p = self.player
        if p is None:
            return
        f = p.next_frame()
        if f is not None and self.play_img is not None:
            self.play_img.configure(data=b"P6 %d %d 255 " % (p.w, p.h) + f)
        pos = self._set_pos(p.position())
        self.play_time.set(("❚❚ " if p.paused else "▶ ") + fmt_time(pos))
        if not p.w:  # 音声だけのファイルは欄に再生位置を出す
            self.thumb_lbl["play"].config(text=f"再生中\n{fmt_time(pos)}")
        if p.finished():
            self._set_pos(min(p.until, self.vars["end"].get()))
            self.stop_play()
            return
        self.play_job = self.root.after(8, self._play_tick)

    def mark(self, key):
        """再生位置を開始／終了にする（再生中でも止まっていても）。"""
        if not self.info:
            return
        pos = round(self.player.position() if self.player else self.play_pos(), 3)
        self.marking = True
        try:
            self.set_time(key, pos)
        finally:
            self.marking = False

    def on_time_changed(self, key):
        """開始・終了が変わったとき。再生位置は動かさず、範囲の外に出たときだけ範囲の端へ寄せる。"""
        s, e = self.vars["start"].get(), self.vars["end"].get()
        p = self.player
        if p:
            pos = p.position()
            if key == "end":
                if self.marking:
                    p.until = min(p.until, e)  # 「ここを終了に」: そこで止まる
                elif e > p.until + 0.01 and not p.paused:
                    self.start_play(pos)  # 延ばした: 今の位置から作り直す
                else:
                    p.until = e
                return
            if s > pos + 0.01:
                self.seek(s)  # 開始が再生位置を追い越した: 開始から再生し直す
            return
        pos = self.play_pos()
        if not (s <= pos <= max(s, e)):
            if self.replay_job:
                self.seek(pos)
            else:
                self._set_pos(pos)
                self._refresh_thumb("play")

    # ---- 音声の前後に合わせる
    def fit_to_audio(self):
        if not self.info or self.busy:
            return
        if not self.info.has_audio:
            messagebox.showinfo("QuickTrim", "このファイルには音声がありません。")
            return
        s, e = self.vars["start"].get(), self.vars["end"].get()
        if e - s <= 0.05:
            return
        self.fit_btn.config(state="disabled")
        self.status.set("音声の範囲を調べています…")
        path = self.path

        def work():
            try:
                res = find_audio_bounds(self.ffmpeg, path, s, e - s)
            except Exception:
                res = None
            self.root.after(0, lambda: self._fitted(path, s, e, res))
        threading.Thread(target=work, daemon=True).start()

    def _fitted(self, path, s, e, res):
        self.fit_btn.config(state="normal")
        if path != self.path:
            return
        if not res:
            self.status.set("この範囲には音声が見つかりませんでした")
            return
        a = max(s, res[0] - AUDIO_PAD_BEFORE)
        b = min(e, res[1] + AUDIO_PAD_AFTER)
        self.set_time("start", round(a, 3))
        self.set_time("end", round(b, 3))
        self.status.set(f"音声に合わせました: 音の出だし {fmt_time(res[0])} / 終わり {fmt_time(res[1])}"
                        f"（前に {AUDIO_PAD_BEFORE:g} 秒、後に {AUDIO_PAD_AFTER:g} 秒の余白）")

    def _wave_x_to_time(self, x):
        x0, x1 = self.wave_span()
        vs, ve = self.wave_view()
        x = min(max(x, x0), x1)
        return min(max(0.0, vs + (x - x0) / max(1, x1 - x0) * (ve - vs)), self.info.duration)

    def _wave_round(self, t):
        """波形で指した時刻の丸め。拡大しているときは細かく。"""
        return round(t, 3 if self.view and self.view[1] - self.view[0] < 60 else 2)

    def _wave_marker_at(self, x):
        """x の近く（WAVE_GRAB_PX 以内）にある開始・終了の線。無ければ None。"""
        x0, x1 = self.wave_span()
        vs, ve = self.wave_view()
        best = None
        for key in ("start", "end"):
            mx = self._t2x(self.vars[key].get(), x0, x1, vs, ve)
            d = abs(mx - x)
            if x0 - 0.5 <= mx <= x1 + 0.5 and d <= WAVE_GRAB_PX and (best is None or d < best[0]):
                best = (d, key)
        return best[1] if best else None

    def on_wave_motion(self, event):
        """開始・終了の線の上ではカーソルを左右の矢印にする。"""
        if self.wave_drag:
            return
        grab = self.info and self._wave_marker_at(event.x)
        cur = "sb_h_double_arrow" if grab else "hand2" if self.info else ""
        if self.wave_cv.cget("cursor") != cur:
            self.wave_cv.config(cursor=cur)

    def on_wave_press(self, event):
        """波形のクリック: 開始・終了の線をつかんだらその線を、それ以外は再生位置を動かす。"""
        if not self.info or self.busy:
            return
        self.wave_drag = self._wave_marker_at(event.x) or "play"
        self.set_time(self.wave_drag, self._wave_round(self._wave_x_to_time(event.x)))

    def on_wave_release(self, event):
        self.wave_drag = None
        self.on_wave_motion(event)

    def on_wave_drag(self, event):
        if self.wave_drag and self.info and not self.busy:
            self.set_time(self.wave_drag, self._wave_round(self._wave_x_to_time(event.x)))

    # ---- 変換
    def choose_outdir(self):
        d = filedialog.askdirectory()
        if d:
            self.custom_outdir = d
            self.outdir.set(d)
            self.persist()

    def reset_outdir(self):
        self.custom_outdir = None
        self.outdir.set("（元ファイルと同じフォルダ）")
        self.persist()

    def set_busy(self, busy):
        self.busy = busy
        self.go_btn.config(state="disabled" if busy else "normal")
        self.cancel_btn.config(state="normal" if busy else "disabled")

    def convert(self):
        if self.busy:
            return
        if not self.info:
            messagebox.showinfo("QuickTrim", "先にファイルをドロップしてください。")
            return
        if self.encoder is None:
            messagebox.showinfo("QuickTrim", "エンコーダを確認中です。少し待ってからもう一度押してください。")
            return
        self.on_entry("start")
        self.on_entry("end")
        start, end = self.vars["start"].get(), self.vars["end"].get()
        length = end - start
        if length <= 0:
            messagebox.showwarning("QuickTrim", "終了は開始より後にしてください。")
            return
        folder = self.custom_outdir or os.path.dirname(self.path)
        if not os.access(folder, os.W_OK):
            messagebox.showerror("QuickTrim", f"保存先に書き込めません:\n{folder}\n\n「変更…」で別の保存先を選んでください。")
            return
        self.persist()
        stem = os.path.splitext(os.path.basename(self.path))[0]
        kind = output_kind(self.info, self.fmt_key())
        if kind in ("mp3", "m4a") and not self.info.has_audio:
            messagebox.showwarning("QuickTrim", "この動画には音声がないため、mp3 / m4a には出力できません。")
            return
        ext = "." + kind
        tag = f"{fmt_time(start).replace(':', '')[:6]}-{fmt_time(end).replace(':', '')[:6]}"
        out = unique_path(os.path.join(folder, f"{stem}_{tag}{ext}"))
        cmds = build_commands(self.ffmpeg, self.path, self.info, start, length, out, self.encoder,
                              self.preset.get(), self.limit1080.get(), self.cuda_ok, self.fmt_key(),
                              self.abitrate_key())
        self.set_busy(True)
        self.open_btn.config(state="disabled")
        self.progress["value"] = 0
        self.status.set("変換中…")
        self.cancelled = False
        self.current_out = out
        threading.Thread(target=self._convert_worker, args=(cmds, length, out), daemon=True).start()

    def _run_ffmpeg(self, cmd, length, t0):
        err = []
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=NO_WINDOW)
        reader = threading.Thread(target=lambda: err.extend(
            self.proc.stderr.read().decode("utf-8", "replace").splitlines()), daemon=True)
        reader.start()
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("out_time_us="):
                try:
                    us = int(line.split("=")[1])
                except ValueError:
                    continue
                pct = min(100.0, us / 1e6 / length * 100)
                el = time.time() - t0
                speed = (us / 1e6) / el if el > 0 else 0
                self.root.after(0, lambda p=pct, s=speed: self._progress(p, s))
        rc = self.proc.wait()
        reader.join(timeout=2)
        self.proc = None
        return rc, err

    def _convert_worker(self, cmds, length, out):
        t0 = time.time()
        rc, err, mode = -1, [], ""
        for i, (mode, cmd) in enumerate(cmds):
            try:
                rc, err = self._run_ffmpeg(cmd, length, t0)
            except Exception as e:
                rc, err = -1, [str(e)]
            if rc == 0 or self.cancelled:
                break
            if i + 1 < len(cmds):
                self.root.after(0, lambda: self.status.set("GPU処理に失敗したため CPU で再試行しています…"))
                t0 = time.time()
        el = time.time() - t0
        self.root.after(0, lambda: self._done(rc, out, el, err, mode))

    def _progress(self, pct, speed):
        if self.busy:
            self.progress["value"] = pct
            self.status.set(f"変換中… {pct:5.1f}%  （速度 x{speed:.1f}）")

    def _remove_partial(self, out):
        try:
            if os.path.exists(out):
                os.remove(out)
        except OSError:
            pass

    def _done(self, rc, out, elapsed, err_lines, mode):
        self.set_busy(False)
        self.current_out = None
        if self.cancelled:
            self._remove_partial(out)
            self.status.set("中止しました")
            self.progress["value"] = 0
            return
        if rc != 0:
            self._remove_partial(out)
            self.status.set("変換に失敗しました")
            messagebox.showerror("変換エラー", "\n".join(err_lines[-15:]) or f"終了コード {rc}")
            return
        self.progress["value"] = 100
        size = os.path.getsize(out) / 1024 / 1024
        self.last_output = out
        self.open_btn.config(state="normal")
        self.status.set(f"完了: {os.path.basename(out)}  （{size:.1f} MB / {elapsed:.1f} 秒 / {mode}）")

    def cancel(self):
        proc = self.proc
        if proc:
            self.cancelled = True
            proc.terminate()

    def on_close(self):
        if self.busy:
            if not messagebox.askyesno("QuickTrim", "変換中です。中止して終了しますか？"):
                return
            self.cancelled = True
            proc = self.proc
            if proc:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            if self.current_out:
                self._remove_partial(self.current_out)
        self.stop_play()
        self.wave_seq += 1  # 波形の読み込み中なら ffmpeg を止める
        self.thumb_cache_seq += 1  # サムネイル一覧の作成も止める
        for proc in self.thumb_proc.values():
            if proc:
                try:
                    proc.kill()
                except OSError:
                    pass
        self.persist()
        self.root.destroy()

    def show_licenses(self):
        texts = []
        for name in ("README.txt", "LICENSES.txt"):
            p = resource_path(name)
            if p:
                with open(p, encoding="utf-8") as f:
                    texts.append(f.read())
        win = tk.Toplevel(self.root)
        win.title(f"QuickTrim {APP_VERSION} — 使い方とライセンス")
        win.geometry("720x560")
        txt = tk.Text(win, wrap="word", font=("Yu Gothic UI", 10), padx=10, pady=10)
        sb = ttk.Scrollbar(win, command=txt.yview)
        txt.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(fill="both", expand=True)
        txt.insert("1.0", ("\n\n" + "-" * 60 + "\n\n").join(texts) or "ライセンス情報が見つかりません。")
        txt.config(state="disabled")

    def open_folder(self):
        if self.last_output and os.path.exists(self.last_output):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(self.last_output)])


def main():
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    app = App(root)
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        root.after(300, lambda: app.load(sys.argv[1]))
    root.mainloop()


if __name__ == "__main__":
    main()
