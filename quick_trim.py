"""QuickTrim - wav / mp4 をドラッグ＆ドロップして、開始・終了を指定し高速に軽量変換するツール。

・動画 → H.264 / 最大1920x1080(縦動画は1080x1920) / 最大60fps / AAC の軽量 mp4
         NVIDIA GPU ではデコード〜縮小〜エンコードを GPU 上で一貫処理（失敗時は自動で CPU 経路に切替）
         HDR(HLG / HDR10) 素材は SDR(BT.709) にトーンマップして色褪せを防ぐ
・音声 → AAC の軽量 m4a
"""
import json
import math
from array import array
import os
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

APP_VERSION = "1.2"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
SETTINGS_PATH = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "QuickTrim", "settings.json")

# 画質プリセット: (NVENC/QSV/AMF の品質値, x264 CRF, 最大ビットレート(Mbps), 音声ビットレート)
PRESETS = {
    "高画質": (24, 21, 10, "192k"),
    "標準（おすすめ）": (28, 24, 6, "160k"),
    "軽量": (32, 28, 3, "128k"),
}
DEFAULT_PRESET = "標準（おすすめ）"
MAX_FPS = 60

# 波形表示: モノラル 8kHz の PCM を受け取り、最大 WAVE_BINS 区間のピークに間引く
WAVE_RATE = 8000
WAVE_BINS = 4000
WAVE_WORKERS = 4         # 並列に動かす ffmpeg の数（HDD でのシーク増を考えて控えめ）
WAVE_MIN_SEGMENT = 120   # 1つの ffmpeg に任せる最短の秒数（短いファイルは分割しない）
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
        elif "Audio:" in line:
            info.has_audio = True
    return info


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


def build_commands(ffmpeg, path, info, start, length, out, enc, preset, limit1080, cuda_ok):
    """実行候補のコマンドを優先順に返す（先頭が失敗したら次を試す）。"""
    abr = PRESETS[preset][3]
    head = [ffmpeg, "-hide_banner", "-y"]
    seek = ["-ss", f"{start:.3f}"]
    tail = ["-progress", "pipe:1", "-nostats", out]

    if not info.has_video:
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


def read_wave_peaks(ffmpeg, path, duration, on_update=None, should_stop=None):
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
    nseg = max(1, min(WAVE_WORKERS, int(duration // WAVE_MIN_SEGMENT), nbins))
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


def thumb_cmd(ffmpeg, path, info, t, fast):
    """t 秒のサムネイル 1 枚を PPM で標準出力に出すコマンド。

    fast=True はキーフレームだけをデコードする（t 以前の直近のキーフレーム。約半分の時間）。
    PNG ではなく PPM にするのは、圧縮の手間を省くため（Tk の PhotoImage はそのまま読める）。
    """
    pre = ["-skip_frame", "nokey", "-noaccurate_seek"] if fast else []
    return ([ffmpeg, "-hide_banner", "-loglevel", "error"] + pre
            + ["-ss", f"{t:.3f}", "-i", path, "-an", "-sn", "-dn", "-frames:v", "1",
               "-vf", thumb_filter(info), "-f", "image2pipe", "-vcodec", "ppm", "-"])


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


def thumb_filter(info):
    f = "scale=320:180:force_original_aspect_ratio=decrease"
    if info.hdr:
        f += "," + TONEMAP
    return f


# ---------------------------------------------------------------- GUI
class App:
    def __init__(self, root):
        self.root = root
        root.title(f"QuickTrim {APP_VERSION} - 切り出し＆軽量変換")
        root.geometry("840x730")
        root.minsize(760, 710)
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
        self.thumb_seq = {"start": 0, "end": 0}
        self.thumb_busy = {"start": False, "end": False}   # 正確なフレームを作成中か
        self.thumb_proc = {"start": None, "end": None}     # 作成中の ffmpeg（打ち切り用）
        self.thumb_jobs = {"start": None, "end": None}     # 動きが止まるのを待つタイマー
        self.thumb_want = {"start": None, "end": None}     # 次に作る (seq, 秒)
        self.thumb_shown = {"start": ("none", 0), "end": ("none", 0)}
        self.thumb_cache = None
        self.thumb_cache_seq = 0
        self.wave = None          # (peaks, 1区間の秒数)
        self.wave_state = "none"  # none / loading / ready / noaudio / error
        self.wave_seq = 0
        self.wave_redraw_job = None
        self.wave_drag = None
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
        for i, key in enumerate(("start", "end")):
            f = ttk.LabelFrame(thumbs, text="開始位置" if key == "start" else "終了位置")
            f.grid(row=0, column=i, sticky="nsew", padx=5)
            thumbs.columnconfigure(i, weight=1)
            lbl = tk.Label(f, bg="#222", fg="#aaa", width=40, height=10, text="—")
            lbl.pack(padx=4, pady=4)
            self.thumb_lbl[key] = lbl

        tf = ttk.Frame(self.root)
        tf.pack(fill="x", **pad)
        tf.columnconfigure(1, weight=1)
        self.vars = {"start": tk.DoubleVar(value=0), "end": tk.DoubleVar(value=0)}
        self.txts = {"start": tk.StringVar(value=fmt_time(0)), "end": tk.StringVar(value=fmt_time(0))}
        self.scales = {}
        ttk.Label(tf, text="波形", width=4).grid(row=0, column=0, sticky="w")
        self.wave_cv = tk.Canvas(tf, height="66p", bg=WAVE_COLORS["bg"], highlightthickness=0,
                                 cursor="sb_h_double_arrow")
        self.wave_cv.grid(row=0, column=1, sticky="ew", padx=6, pady=(2, 0))
        self.wave_cv.bind("<Configure>", lambda e: self.schedule_wave_redraw())
        self.wave_cv.bind("<Button-1>", self.on_wave_press)
        self.wave_cv.bind("<B1-Motion>", self.on_wave_drag)
        self.wave_cv.bind("<ButtonRelease-1>", lambda e: setattr(self, "wave_drag", None))
        for row, (key, label) in enumerate((("start", "開始"), ("end", "終了")), start=1):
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
        ttk.Label(tf, textvariable=self.len_var).grid(row=3, column=1, sticky="w", padx=6)
        ttk.Label(tf, text="波形をクリック／ドラッグすると、近い方の位置を動かせます", foreground="#667"
                  ).grid(row=3, column=1, columnspan=3, sticky="e", padx=6)

        of = ttk.LabelFrame(self.root, text="出力設定")
        of.pack(fill="x", **pad)
        ttk.Label(of, text="画質").grid(row=0, column=0, padx=6, pady=4, sticky="w")
        preset = self.settings.get("preset")
        self.preset = tk.StringVar(value=preset if preset in PRESETS else DEFAULT_PRESET)
        ttk.Combobox(of, textvariable=self.preset, values=list(PRESETS), state="readonly",
                     width=16).grid(row=0, column=1, sticky="w")
        self.limit1080 = tk.BooleanVar(value=self.settings.get("limit1080", True))
        ttk.Checkbutton(of, text="フルHDを超える動画は 1920x1080（縦動画は 1080x1920）に縮小",
                        variable=self.limit1080).grid(row=0, column=2, columnspan=2, padx=12, sticky="w")
        ttk.Label(of, text="保存先").grid(row=1, column=0, padx=6, pady=4, sticky="w")
        self.custom_outdir = self.settings.get("outdir") if os.path.isdir(self.settings.get("outdir") or "") else None
        self.outdir = tk.StringVar(value=self.custom_outdir or "（元ファイルと同じフォルダ）")
        ttk.Entry(of, textvariable=self.outdir, state="readonly").grid(row=1, column=1, columnspan=2,
                                                                       sticky="ew", padx=(0, 4))
        ob = ttk.Frame(of)
        ob.grid(row=1, column=3, padx=6)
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
                       "outdir": self.custom_outdir})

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
            kind = "音声 → m4a で出力"
        self.info_var.set(f"{os.path.basename(path)}   [{kind} / {fmt_time(info.duration)}]")
        self.drop.config(text=os.path.basename(path) + "\n（別のファイルをドロップで差し替え）")
        for key in ("start", "end"):
            self.scales[key].config(to=info.duration)
            self.thumb_shown[key] = ("none", 0)
            self.thumb_want[key] = None
        self.start_thumb_cache()
        self.set_time("start", 0)
        self.set_time("end", info.duration)
        self.progress["value"] = 0
        self.open_btn.config(state="disabled")
        self.status.set("開始・終了を指定して「変換開始」を押してください")
        if not info.has_video:
            for lbl in self.thumb_lbl.values():
                lbl.config(image="", text="（音声ファイル）", width=40, height=10)
        self.start_wave()

    # ---- 時間操作
    def set_time(self, key, sec):
        if not self.info:
            return
        sec = min(max(0.0, sec), self.info.duration)
        self.vars[key].set(sec)
        self.txts[key].set(fmt_time(sec))
        self.update_len()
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
        return max(0.0, t - 0.1) if key == "end" else t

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
        if not self.info.has_audio:
            self.wave_state = "noaudio"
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
            res = read_wave_peaks(self.ffmpeg, path, duration, lambda p, s: post(p, s, "loading"),
                                  lambda: seq != self.wave_seq)
        except Exception:
            res = False
        if res is None:
            return  # 別のファイルに切り替わった
        if res and res[0]:
            post(res[0], res[1], "ready")
        else:
            post(None, 0, "error")

    def _set_wave(self, seq, peaks, spb, state):
        if seq != self.wave_seq:
            return
        self.wave = (peaks, spb) if peaks else None
        self.wave_state = state
        self.schedule_wave_redraw()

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
        dur = max(info.duration, 1e-6)
        s, e = self.vars["start"].get(), self.vars["end"].get()
        sx = x0 + (x1 - x0) * s / dur
        ex = x0 + (x1 - x0) * e / dur
        if ex > sx:
            cv.create_rectangle(sx, 0, ex, h, fill=c["bg_sel"], width=0)
        mid = h / 2
        msg = {"noaudio": "音声なし", "loading": "波形を読み込み中…",
               "error": "波形を読み込めませんでした"}.get(self.wave_state)
        if self.wave:
            peaks, spb = self.wave
            top = max((v for v in peaks if v is not None), default=0) or 1
            amp = (h / 2 - 3)
            n = len(peaks)
            for px in range(int(x0), int(math.ceil(x1))):
                t0 = (px - x0) / (x1 - x0) * dur
                t1 = (px + 1 - x0) / (x1 - x0) * dur
                i0 = int(t0 / spb)
                if i0 >= n:
                    break
                i1 = min(n, max(i0 + 1, int(math.ceil(t1 / spb))))
                vals = [p for p in peaks[i0:i1] if p is not None]
                if not vals:
                    continue  # まだ読み込んでいない部分
                v = max(vals) / top
                y = max(0.5, amp * v)
                col = c["wave_sel"] if sx <= px + 0.5 <= ex else c["wave"]
                cv.create_line(px, mid - y, px, mid + y + 1, fill=col)
            if self.wave_state == "loading":
                msg = "波形を読み込み中…"
            else:
                msg = None
        else:
            cv.create_line(x0, mid, x1, mid, fill=c["wave"])
        if msg:
            cv.create_text(w / 2, h / 2, text=msg, fill="#c8d2e0" if self.wave else c["text"],
                           font=("Yu Gothic UI", 11, "bold" if msg == "音声なし" else "normal"))
        for x, col in ((sx, c["start"]), (ex, c["end"])):
            cv.create_line(x, 0, x, h, fill=col, width=2)
        cv.create_polygon(sx - 6, 0, sx + 6, 0, sx, 8, fill=c["start"], outline="")
        cv.create_polygon(ex - 6, h, ex + 6, h, ex, h - 8, fill=c["end"], outline="")

    def _wave_x_to_time(self, x):
        x0, x1 = self.wave_span()
        return min(max(0.0, (x - x0) / max(1, x1 - x0) * self.info.duration), self.info.duration)

    def on_wave_press(self, event):
        if not self.info or self.busy:
            return
        t = self._wave_x_to_time(event.x)
        s, e = self.vars["start"].get(), self.vars["end"].get()
        if abs(t - s) < abs(t - e) or (abs(t - s) == abs(t - e) and t < s):
            self.wave_drag = "start"
        else:
            self.wave_drag = "end"
        self.set_time(self.wave_drag, round(t, 2))

    def on_wave_drag(self, event):
        if self.wave_drag and self.info and not self.busy:
            self.set_time(self.wave_drag, round(self._wave_x_to_time(event.x), 2))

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
        ext = ".mp4" if self.info.has_video else ".m4a"
        tag = f"{fmt_time(start).replace(':', '')[:6]}-{fmt_time(end).replace(':', '')[:6]}"
        out = unique_path(os.path.join(folder, f"{stem}_{tag}{ext}"))
        cmds = build_commands(self.ffmpeg, self.path, self.info, start, length, out, self.encoder,
                              self.preset.get(), self.limit1080.get(), self.cuda_ok)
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
