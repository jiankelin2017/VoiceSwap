# -*- coding: utf-8 -*-
"""生成「转写替换」图标：扁平、圆角方块、字幕块 + 双向交换箭头。

配色取 DaVinci Resolve 面板灰 #212126 + 高亮橙 #FF6B00。
每个尺寸单独重绘（小尺寸简化笔画），不是缩放缩略图。
"""
import io
import os
import struct

from PIL import Image, ImageDraw

ORANGE = (255, 107, 0, 255)
DARK = (33, 33, 38, 255)      # #212126
WHITE = (255, 255, 255, 255)

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
SS = 4                         # 超采样倍数


def _n(v, pad, S):
    """归一化坐标 -> 像素坐标（在 pad 内缩的方形区域内）"""
    return pad + v * (S - 2 * pad)


def render(size):
    """按目标尺寸绘制一张 RGBA 图"""
    S = size * SS
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    pad = S * 0.055
    box = (pad, pad, S - pad, S - pad)
    radius = (S - 2 * pad) * 0.225
    d.rounded_rectangle(box, radius=radius, fill=DARK)

    def px(x0, y0, x1, y1):
        return (_n(x0, pad, S), _n(y0, pad, S), _n(x1, pad, S), _n(y1, pad, S))

    if size <= 16:
        # 16px：只留两条等宽字幕条（任何箭头在这个尺寸都会糊成噪点）
        d.rounded_rectangle(px(0.12, 0.22, 0.88, 0.42), radius=_n(0.05, pad, S) / 2, fill=ORANGE)
        d.rounded_rectangle(px(0.12, 0.58, 0.88, 0.78), radius=_n(0.05, pad, S) / 2, fill=ORANGE)
    elif size <= 32:
        # 24/32px：两条字幕条 + 粗短双箭头（无细杆，纯三角对接）
        d.rounded_rectangle(px(0.10, 0.26, 0.60, 0.45), radius=_n(0.05, pad, S) / 2, fill=ORANGE)
        d.rounded_rectangle(px(0.10, 0.55, 0.42, 0.74), radius=_n(0.05, pad, S) / 2, fill=ORANGE)
        _arrow_v(d, pad, S, cx=0.79, top=0.22, bot=0.78, shaft=0.085, head=0.135, fill=WHITE)
    else:
        # 大字尺寸：两条字幕条 + 加粗的垂直双箭头
        d.rounded_rectangle(px(0.10, 0.24, 0.62, 0.41), radius=_n(0.05, pad, S) / 2, fill=ORANGE)
        d.rounded_rectangle(px(0.10, 0.49, 0.44, 0.66), radius=_n(0.05, pad, S) / 2, fill=ORANGE)
        _arrow_v(d, pad, S, cx=0.79, top=0.20, bot=0.80, shaft=0.058, head=0.115, fill=WHITE)

    return img.resize((size, size), Image.LANCZOS)


def _arrow_v(d, pad, S, cx, top, bot, shaft, head, fill):
    """垂直双向箭头：上下各一个三角 + 中间竖杆"""
    mid = (top + bot) / 2
    # 竖杆
    d.rectangle(
        (_n(cx - shaft / 2, pad, S), _n(top + (bot - top) * 0.10, pad, S),
         _n(cx + shaft / 2, pad, S), _n(bot - (bot - top) * 0.10, pad, S)),
        fill=fill,
    )
    # 上三角
    d.polygon([
        (_n(cx, pad, S), _n(top, pad, S)),
        (_n(cx - head, pad, S), _n(top + (bot - top) * 0.20, pad, S)),
        (_n(cx + head, pad, S), _n(top + (bot - top) * 0.20, pad, S)),
    ], fill=fill)
    # 下三角
    d.polygon([
        (_n(cx, pad, S), _n(bot, pad, S)),
        (_n(cx - head, pad, S), _n(bot - (bot - top) * 0.20, pad, S)),
        (_n(cx + head, pad, S), _n(bot - (bot - top) * 0.20, pad, S)),
    ], fill=fill)


def write_ico(path, sizes):
    """手写 ICO 容器：每个尺寸塞独立渲染的 PNG 条目（Vista+ 全支持）"""
    blobs = []
    for s in sizes:
        buf = io.BytesIO()
        render(s).save(buf, format="PNG", optimize=True)
        blobs.append((s, buf.getvalue()))

    count = len(blobs)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries, data = b"", b""
    for s, blob in blobs:
        w = 0 if s >= 256 else s
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(blob), offset)
        data += blob
        offset += len(blob)

    with open(path, "wb") as f:
        f.write(header + entries + data)


def main():
    sizes = [16, 24, 32, 48, 64, 128, 256]
    ico = os.path.join(OUT_DIR, "转写替换.ico")
    write_ico(ico, sizes)
    print("ico ->", ico, os.path.getsize(ico), "bytes")

    # 单独 PNG，方便肉眼比对
    for s in sizes:
        render(s).save(os.path.join(OUT_DIR, "preview_%d.png" % s))

    # 拼一张对比图：深底 / 浅底 两行，格子按最大图标留够
    pad, gap, cell = 20, 16, 200
    W = pad * 2 + len(sizes) * (cell + gap)
    rowH = cell + 40
    H = pad * 2 + 2 * rowH + gap
    sheet = Image.new("RGBA", (W, H), (245, 245, 245, 255))
    d = ImageDraw.Draw(sheet)
    d.rectangle((0, pad + rowH + gap // 2, W, H), fill=(32, 32, 36, 255))
    for row in range(2):
        y0 = pad + row * (rowH + gap)
        for i, s in enumerate(sizes):
            ic = render(s)
            x = pad + i * (cell + gap) + (cell - s) // 2
            y = y0 + (cell - s) // 2
            sheet.paste(ic, (x, y), ic)
    sheet.save(os.path.join(OUT_DIR, "preview_sheet.png"))
    print("sheet ->", os.path.join(OUT_DIR, "preview_sheet.png"))


if __name__ == "__main__":
    main()
