# QuickTrim のアイコンを生成する
# デザイン: 青紫→シアンのグラデーション角丸に、黄色の「切り出し枠」（左右に太いハンドル）と白い再生マーク。
#           枠の外側には暗くしたフィルムのコマを置いて「範囲だけを切り出す」ことを表す。
# 使い方: python make_icon.py 出力.ico [プレビュー.png]
# 16〜32px は細部を省いた簡略版を、48px 以上は詳細版を、それぞれ 4 倍で描いて縮小する。
import sys
from PIL import Image, ImageDraw

SS = 4  # 拡大描画の倍率（縮小時のアンチエイリアス用）


def gradient(n, c1, c2):
    """左上 c1 → 右下 c2 の斜めグラデーション"""
    g = Image.new("RGBA", (n, n))
    px = g.load()
    for y in range(n):
        for x in range(n):
            t = (x + y) / (2 * (n - 1))
            px[x, y] = tuple(round(a + (b - a) * t) for a, b in zip(c1, c2)) + (255,)
    return g


def draw(size, detailed):
    n = size * SS
    u = n / 256  # 256 を基準にした座標系
    def r(*v):
        return [round(a * u) for a in v]

    # 背景（角丸＋グラデーション）
    mask = Image.new("L", (n, n), 0)
    pad = 6 if detailed else 0
    ImageDraw.Draw(mask).rounded_rectangle(r(pad, pad, 256 - pad, 256 - pad), radius=round(56 * u), fill=255)
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    img.paste(gradient(128, (79, 70, 229), (6, 182, 212)).resize((n, n), Image.BILINEAR), (0, 0), mask)
    d = ImageDraw.Draw(img, "RGBA")

    yellow = (250, 204, 21, 255)
    if detailed:
        # 枠の外の「切り捨てるコマ」（半透明の暗いフィルム）
        # （半透明は ImageDraw では下地と合成されないので、別レイヤーに描いて重ねる）
        layer = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        for x0, x1 in ((18, 50), (206, 238)):
            ld.rounded_rectangle(r(x0, 80, x1, 176), radius=round(8 * u), fill=(15, 23, 42, 110))
            for y in (90, 112, 134, 156):
                ld.rectangle(r(x0 + 5, y, x0 + 11, y + 8), fill=(255, 255, 255, 90))
        img.alpha_composite(layer)
        d = ImageDraw.Draw(img, "RGBA")
        # 切り出し枠: 上下の細い辺と、左右の太いハンドル
        d.rectangle(r(62, 64, 194, 74), fill=yellow)
        d.rectangle(r(62, 182, 194, 192), fill=yellow)
        d.rounded_rectangle(r(52, 64, 80, 192), radius=round(10 * u), fill=yellow)
        d.rounded_rectangle(r(176, 64, 204, 192), radius=round(10 * u), fill=yellow)
        # ハンドルのつまみ線
        for x in (66, 190):
            d.rounded_rectangle(r(x - 3, 108, x + 3, 148), radius=round(3 * u), fill=(161, 98, 7, 255))
        # 再生マーク
        d.polygon([tuple(r(108, 98)), tuple(r(108, 158)), tuple(r(158, 128))], fill=(255, 255, 255, 255))
    else:
        # 小さいサイズ用: 太い枠と大きな再生マーク
        d.rectangle(r(40, 48, 216, 74), fill=yellow)
        d.rectangle(r(40, 182, 216, 208), fill=yellow)
        d.rectangle(r(28, 48, 74, 208), fill=yellow)
        d.rectangle(r(182, 48, 228, 208), fill=yellow)
        d.polygon([tuple(r(104, 92)), tuple(r(104, 164)), tuple(r(164, 128))], fill=(255, 255, 255, 255))
    return img.resize((size, size), Image.LANCZOS)


def main():
    out = sys.argv[1]
    sizes = [16, 24, 32, 48, 64, 128, 256]
    imgs = [draw(s, s >= 48) for s in sizes]
    # 各サイズを個別に描いた画像をそのまま格納する
    imgs[-1].save(out, format="ICO", sizes=[(s, s) for s in sizes], append_images=imgs[:-1])
    if len(sys.argv) > 2:  # プレビュー: 全サイズを横に並べる
        w = sum(sizes) + 10 * (len(sizes) + 1)
        sheet = Image.new("RGBA", (w, 276), (240, 240, 240, 255))
        x = 10
        for s, im in zip(sizes, imgs):
            sheet.paste(im, (x, 266 - s), im)
            x += s + 10
        sheet.save(sys.argv[2])


if __name__ == "__main__":
    main()
