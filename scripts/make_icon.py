"""Generate a multi-resolution Windows .ico icon for BatchImageStudio.exe using Pillow."""

import os
import sys

from PIL import Image, ImageDraw


def draw_icon(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(1, size // 16)
    radius = max(3, size // 4)
    draw.rounded_rectangle(
        (pad, pad, size - pad - 1, size - pad - 1),
        radius=radius,
        fill=(37, 99, 235, 255),
    )

    m = int(size * 0.22)
    draw.rounded_rectangle(
        (m, m, size - m, size - m),
        radius=max(2, size // 12),
        outline=(255, 255, 255, 255),
        width=max(1, size // 18),
    )

    base_y = int(size * 0.72)
    draw.polygon(
        [
            (int(size * 0.28), base_y),
            (int(size * 0.45), int(size * 0.48)),
            (int(size * 0.58), base_y),
        ],
        fill=(255, 255, 255, 235),
    )
    draw.polygon(
        [
            (int(size * 0.48), base_y),
            (int(size * 0.62), int(size * 0.54)),
            (int(size * 0.74), base_y),
        ],
        fill=(191, 219, 254, 240),
    )
    sun_r = max(1, int(size * 0.065))
    sun_cx, sun_cy = int(size * 0.63), int(size * 0.36)
    draw.ellipse(
        (sun_cx - sun_r, sun_cy - sun_r, sun_cx + sun_r, sun_cy + sun_r),
        fill=(253, 224, 71, 255),
    )
    return img


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--mac-iconset":
        iconset_dir = sys.argv[2]
        os.makedirs(iconset_dir, exist_ok=True)
        entries = [
            ("icon_16x16.png", 16),
            ("icon_16x16@2x.png", 32),
            ("icon_32x32.png", 32),
            ("icon_32x32@2x.png", 64),
            ("icon_128x128.png", 128),
            ("icon_128x128@2x.png", 256),
            ("icon_256x256.png", 256),
            ("icon_256x256@2x.png", 512),
            ("icon_512x512.png", 512),
            ("icon_512x512@2x.png", 1024),
        ]
        for filename, px in entries:
            draw_icon(px).save(os.path.join(iconset_dir, filename), format="PNG")
        print(f"Generated macOS iconset: {iconset_dir}")
        return

    out_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join("build", "app_icon.ico")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    sizes = [16, 24, 32, 48, 64, 128, 256]
    base = draw_icon(256)
    base.save(out_path, format="ICO", sizes=[(s, s) for s in sizes])
    print(f"Generated icon: {out_path}")


if __name__ == "__main__":
    main()
