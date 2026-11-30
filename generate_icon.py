"""Regenerate the executable icon from the supplied product image."""

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent
SOURCE_PATH = ROOT / "X媒体下载器图标.png"
ICON_PATH = ROOT / "icon.ico"
ICON_SIZES = [(256, 256), (64, 64), (48, 48), (32, 32), (16, 16)]


def load_product_icon(size: int = 512) -> Image.Image:
    with Image.open(SOURCE_PATH) as source:
        image = source.convert("RGBA")
    alpha_bounds = image.getchannel("A").getbbox()
    if alpha_bounds:
        image = image.crop(alpha_bounds)
    side = max(image.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.alpha_composite(image, ((side - image.width) // 2, (side - image.height) // 2))
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    image = load_product_icon()
    image.save(ICON_PATH, sizes=ICON_SIZES)
    print(f"已生成 {ICON_PATH.name}")


if __name__ == "__main__":
    main()
