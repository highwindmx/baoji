# -*- coding: utf-8 -*-
"""生成宝记默认图标：宝宝脸 + 呆毛（纯 Pillow 绘制，无新依赖）。

产出（均在 static/ 下）：
- icon-default.ico      16/32/48，圆角方+透明角，浏览器标签页 favicon
- icon-192.png          192，满幅方，apple-touch-icon 回退 / PWA any
- icon-512.png          512，满幅方，PWA any 回退
- icon-maskable-512.png 512，满幅方，主体缩到安全区（内切 80% 圆内）

用法：venv python tools/make_icons.py
"""
import os
import sys

from PIL import Image, ImageDraw

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(BASE, "static")

MASTER = 2048  # 超采样画布，最终缩到各目标尺寸（抗锯齿）

# 配色（贴合应用主题蓝 #4a90d9）
BG_TOP = (90, 163, 232)     # 渐变上端
BG_BOT = (62, 124, 198)     # 渐变下端
FACE = (255, 247, 234)      # 奶油色脸
INK = (47, 58, 70)          # 眼睛/嘴巴
BLUSH = (248, 197, 185)     # 腮红


def rounded_bg(size: int, radius_ratio: float = 0.0) -> Image.Image:
    """画满幅渐变方底；radius_ratio>0 时裁圆角（其余透明）。"""
    img = Image.new("RGB", (size, size))
    d = ImageDraw.Draw(img)
    for y in range(size):
        t = y / (size - 1)
        c = tuple(round(BG_TOP[i] + (BG_BOT[i] - BG_TOP[i]) * t) for i in range(3))
        d.line([(0, y), (size, y)], fill=c)
    if radius_ratio > 0:
        r = round(size * radius_ratio)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=r, fill=255)
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        out.paste(img, (0, 0), mask)
        return out
    return img.convert("RGBA")


def draw_baby(img: Image.Image, scale: float = 1.0, bold: bool = False) -> None:
    """在画布中央画宝宝脸；scale<1 用于 maskable 安全区，bold 用于 16px favicon。"""
    d = ImageDraw.Draw(img)
    cx = cy = MASTER / 2
    s = MASTER / 2048 * scale

    def P(x, y):  # 以脸心为原点的坐标
        return (cx + x * s, cy + y * s)

    # ---- 呆毛（从头顶长出、卷向右上的单撮呆毛）----
    hair_w = round(74 * s)
    ccx, ccy = P(175, -510)          # 卷心：头顶右上方
    curl_r = 175 * s
    # 圆弧 180°(左=根) → 270°(顶=尖)。PIL 角度顺时针、0°在 3 点钟方向。
    d.arc([ccx - curl_r, ccy - curl_r, ccx + curl_r, ccy + curl_r],
          start=180, end=270, fill=FACE, width=hair_w)
    tx, ty = P(175, -685)            # 90° 端点 = 卷尖
    d.ellipse([tx - 58 * s, ty - 58 * s, tx + 58 * s, ty + 58 * s], fill=FACE)
    rx, ry = P(0, -480)              # 根点（伸进头顶内，确保相连）
    d.ellipse([rx - 50 * s, ry - 50 * s, rx + 50 * s, ry + 50 * s], fill=FACE)

    # ---- 脸 ----
    face_r = 560 * s
    d.ellipse([cx - face_r, cy + 60 * s - face_r, cx + face_r, cy + 60 * s + face_r], fill=FACE)

    # ---- 眼睛（实心圆点；bold 加大保证 16px 可见）----
    eye_r = (95 if bold else 62) * s
    for ex in (-215, 215):
        x, y = P(ex, -80)
        d.ellipse([x - eye_r, y - eye_r, x + eye_r, y + eye_r], fill=INK)

    # ---- 微笑（圆弧嘴）----
    m_r = (230 if bold else 200) * s
    mx, my = P(0, 60)
    d.arc([mx - m_r, my - m_r, mx + m_r, my + m_r],
          start=25, end=155, fill=INK, width=round((66 if bold else 46) * s))

    # ---- 腮红 ----
    b_r = (80 if bold else 92) * s
    for bx in (-350, 350):
        x, y = P(bx, 140)
        d.ellipse([x - b_r, y - b_r, x + b_r, y + b_r], fill=BLUSH)


def save_png(img: Image.Image, path: str, size: int) -> None:
    img.resize((size, size), Image.LANCZOS).save(path, "PNG")
    print("ok", os.path.relpath(path, BASE))


def main() -> None:
    # 1) maskable：主体缩进内切 80% 安全区
    m = rounded_bg(MASTER)
    draw_baby(m, scale=0.74)
    save_png(m, os.path.join(STATIC, "icon-maskable-512.png"), 512)

    # 2) 满幅方（apple-touch / PWA any 回退）
    sq = rounded_bg(MASTER)
    draw_baby(sq)
    save_png(sq, os.path.join(STATIC, "icon-512.png"), 512)
    save_png(sq, os.path.join(STATIC, "icon-192.png"), 192)

    # 3) favicon：圆角方 + 透明角，16/32/48（16px 用 bold 专版保证表情可见）
    ico_path = os.path.join(STATIC, "icon-default.ico")
    i48 = rounded_bg(MASTER, radius_ratio=0.22)
    draw_baby(i48)
    i32 = rounded_bg(MASTER, radius_ratio=0.22)
    draw_baby(i32)
    i16 = rounded_bg(MASTER, radius_ratio=0.22)
    draw_baby(i16, bold=True)
    i48.resize((48, 48), Image.LANCZOS).save(
        ico_path, format="ICO",
        sizes=[(48, 48), (32, 32), (16, 16)],
        append_images=[i32.resize((32, 32), Image.LANCZOS),
                       i16.resize((16, 16), Image.LANCZOS)])
    print("ok", os.path.relpath(ico_path, BASE))

    # 预览大图（人工核验用，不入库）
    prev = os.path.join(STATIC, "icon-preview.png")
    sq.resize((256, 256), Image.LANCZOS).save(prev, "PNG")
    print("ok", os.path.relpath(prev, BASE), "(预览用，可删)")


if __name__ == "__main__":
    sys.exit(main())
