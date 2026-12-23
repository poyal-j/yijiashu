#!/usr/bin/env python3
"""生成「一架书」PWA 图标：白底 + 两本黑色竖立书 + 一本松绿色微倾斜书。

用法（在 app/frontend 下）：
    python scripts/generate-icons.py

输出：
    public/icons/icon-192.png
    public/icons/icon-512.png
    public/icons/icon-maskable-512.png
    public/icons/apple-touch-icon.png
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "public" / "icons"

INK = (23, 27, 25, 255)  # #171B19
GREEN = (9, 115, 79, 255)  # #09734F
WHITE = (255, 255, 255, 255)

SS = 4  # 超采样倍数，绘制后 LANCZOS 缩小以获得平滑边缘


def _rounded_bar(layer: Image.Image, x0: float, y0: float, w: float, h: float, radius: float, color) -> None:
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=radius, fill=color)


def render_icon(size: int, scale: float = 1.0) -> Image.Image:
    """绘制正方形白底图标；scale 控制三本书标记占画布的比例（maskable 用 0.8）。"""
    canvas_px = size * SS
    image = Image.new("RGBA", (canvas_px, canvas_px), WHITE)
    c = canvas_px

    # 以 512 逻辑尺寸设计，再按画布归一化到 c。
    def u(v: float) -> float:
        return v / 512.0 * c

    # 标记在 512 逻辑尺寸下的几何参数（基准：底边 y=371）。
    bar_w = u(54)
    gap = u(14)
    base_y = u(371)
    h1, h2, h3 = u(225), u(189), u(215)
    tilt_deg = 9.5
    tilt_shift = math.tan(math.radians(tilt_deg)) * h3 * 0.5

    total_w = bar_w * 3 + gap * 2 + tilt_shift
    x0 = (c - total_w) / 2.0

    def cx(x: float) -> float:
        """围绕画布中心做整体缩放（用于 maskable 安全区）。"""
        return c / 2.0 + (x - c / 2.0) * scale

    def cy(y: float) -> float:
        return c / 2.0 + (y - c / 2.0) * scale

    def sx(v: float) -> float:
        return v * scale

    # 两本墨黑竖立书。
    bw = sx(bar_w)
    radius = sx(u(8))
    _rounded_bar(image, cx(x0), cy(base_y - h1), bw, sx(h1), radius, INK)
    _rounded_bar(image, cx(x0 + bar_w + gap), cy(base_y - h2), bw, sx(h2), radius, INK)

    # 第三本松绿色书：绕底部中心顺时针微倾（顶部向右）。
    layer = Image.new("RGBA", (canvas_px, canvas_px), (0, 0, 0, 0))
    gx = x0 + (bar_w + gap) * 2
    gh = sx(h3)
    gbw = bw
    gy = cy(base_y - h3)
    gx_c = cx(gx)
    base_center = (gx_c + gbw / 2.0, cy(base_y))
    _rounded_bar(layer, gx_c, gy, gbw, gh, radius, GREEN)
    layer = layer.rotate(-tilt_deg, resample=Image.BICUBIC, center=base_center)
    image.alpha_composite(layer)

    return image.resize((size, size), Image.LANCZOS).convert("RGB")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    targets = [
        ("icon-192.png", 192, 1.08),
        ("icon-512.png", 512, 1.08),
        ("icon-maskable-512.png", 512, 0.88),
        ("apple-touch-icon.png", 180, 1.08),
    ]
    for name, size, scale in targets:
        icon = render_icon(size, scale=scale)
        path = OUT_DIR / name
        icon.save(path, format="PNG", optimize=True)
        print(f"generated {path.relative_to(ROOT)} ({size}x{size}, mark scale {scale})")


if __name__ == "__main__":
    main()
