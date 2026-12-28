"""Product image dictionary loader and Pillow fallback renderer + shop icon helper."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from config_loader import BASE_DIR

ASSETS_DIR = BASE_DIR / "assets"
PRODUCTS_IMG_DIR = ASSETS_DIR / "products"
ICONS_DIR = ASSETS_DIR / "icons"
DEFAULT_ICON_ICO = ICONS_DIR / "buffet_logo.ico"
DEFAULT_ICON_PNG = ICONS_DIR / "buffet_logo.png"

# Dictionary mapping product names to relative image paths under the project root.
PRODUCT_IMAGES: dict[str, str] = {
    "شاي عدني": "assets/products/adani_tea.png",
    "قهوة تركية": "assets/products/turkish_coffee.png",
    "عصير مانجو": "assets/products/mango_juice.png",
    "ساندويتش شاورما": "assets/products/shawarma.png",
    "ساندويتش فلافل": "assets/products/falafel.png",
    "كرواسون جبن": "assets/products/croissant.png",
    "برجر دجاج": "assets/products/chicken_burger.png",
}

_CATEGORY_PALETTE: dict[str, tuple[str, str]] = {
    "مشروبات": ("#1D4ED8", "#DBEAFE"),
    "ساندويتشات": ("#B45309", "#FEF3C7"),
    "مخبوزات": ("#9D174D", "#FCE7F3"),
    "أكل سريع": ("#0F766E", "#CCFBF1"),
    "العروض": ("#7C2D12", "#FFEDD5"),
}

_PIL_CACHE: dict[tuple[str, str, tuple[int, int]], Image.Image] = {}
_TK_CACHE: dict[tuple[str, str, tuple[int, int]], Any] = {}


def ensure_shop_logo_files() -> tuple[Path, Path]:
    """Generate crisp default shop logo (.png and .ico) if not already on disk."""
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    if DEFAULT_ICON_ICO.is_file() and DEFAULT_ICON_PNG.is_file():
        return DEFAULT_ICON_ICO, DEFAULT_ICON_PNG

    size = 128
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Navy rounded badge with gold inner ring and stylized coffee/buffet emblem
    draw.rounded_rectangle((4, 4, size - 4, size - 4), radius=26, fill="#1B365D")
    draw.rounded_rectangle(
        (12, 12, size - 12, size - 12), radius=20, outline="#F59E0B", width=4
    )
    # Cup body
    draw.rounded_rectangle((34, 48, 86, 94), radius=10, fill="#FFFFFF")
    # Cup handle
    draw.arc((78, 54, 102, 82), start=270, end=90, fill="#FFFFFF", width=5)
    # Saucer
    draw.rounded_rectangle((28, 96, 94, 104), radius=4, fill="#F59E0B")
    # Steam lines
    for x in (48, 60, 72):
        draw.line((x, 40, x + 3, 28), fill="#FDE68A", width=4)

    img.save(DEFAULT_ICON_PNG, format="PNG")
    img.save(DEFAULT_ICON_ICO, format="ICO", sizes=[(16, 16), (32, 32), (64, 64), (128, 128)])
    return DEFAULT_ICON_ICO, DEFAULT_ICON_PNG


def apply_window_icon(window: Any, icon_path: str | Path | None = None) -> None:
    """Replace the default Tkinter feather icon with the shop logo."""
    ico, png = ensure_shop_logo_files()
    chosen_ico = Path(icon_path) if icon_path else ico
    if not chosen_ico.is_absolute():
        chosen_ico = BASE_DIR / chosen_ico
    if not chosen_ico.is_file():
        chosen_ico = ico

    try:
        window.iconbitmap(str(chosen_ico))
    except Exception:
        pass
    try:
        from PIL import ImageTk

        photo = ImageTk.PhotoImage(Image.open(png))
        window._shop_icon_ref = photo  # prevent garbage collection
        window.iconphoto(True, photo)
    except Exception:
        pass


def _fallback_color(name: str, category: str) -> tuple[str, str]:
    if category in _CATEGORY_PALETTE:
        return _CATEGORY_PALETTE[category]
    digest = int(hashlib.md5(name.encode("utf-8")).hexdigest()[:6], 16)
    palette = [
        ("#1B365D", "#E2E8F0"),
        ("#0F766E", "#CCFBF1"),
        ("#7C3AED", "#EDE9FE"),
        ("#B45309", "#FEF3C7"),
    ]
    return palette[digest % len(palette)]


def draw_default_product_image(
    product_name: str,
    category: str = "",
    size: tuple[int, int] = (56, 56),
) -> Image.Image:
    """Draw a clean rounded placeholder thumbnail when no product image file exists."""
    fg, bg = _fallback_color(product_name, category)
    w, h = size
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((1, 1, w - 2, h - 2), radius=max(6, w // 6), fill=bg, outline=fg, width=2)

    # Draw simple inner emblem + tag dot
    cx, cy = w // 2, h // 2
    r = max(8, min(w, h) // 4)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fg)
    label = (category or product_name).strip()[:2]
    try:
        font = ImageFont.load_default()
        draw.text((cx, cy), label, fill="#FFFFFF", anchor="mm", font=font)
    except Exception:
        pass
    return img


def get_product_pil_image(
    product_name: str,
    category: str = "",
    size: tuple[int, int] = (56, 56),
    custom_map: dict[str, str] | None = None,
) -> Image.Image:
    """Load product image from PRODUCT_IMAGES (or draw default placeholder if missing)."""
    key = (product_name, category, size)
    if key in _PIL_CACHE:
        return _PIL_CACHE[key]

    mapping = custom_map if custom_map is not None else PRODUCT_IMAGES
    rel_path = mapping.get(product_name)
    img: Image.Image | None = None

    if rel_path:
        candidate = Path(rel_path)
        if not candidate.is_absolute():
            candidate = BASE_DIR / candidate
        if candidate.is_file():
            try:
                loaded = Image.open(candidate).convert("RGBA")
                loaded.thumbnail(size, Image.Resampling.LANCZOS)
                canvas = Image.new("RGBA", size, (255, 255, 255, 0))
                offset = ((size[0] - loaded.width) // 2, (size[1] - loaded.height) // 2)
                canvas.paste(loaded, offset, loaded)
                img = canvas
            except Exception:
                img = None

    if img is None:
        img = draw_default_product_image(product_name, category=category, size=size)

    _PIL_CACHE[key] = img
    return img


def get_product_tk_image(
    product_name: str,
    category: str = "",
    size: tuple[int, int] = (48, 48),
) -> Any:
    """Return a cached ImageTk.PhotoImage for Tkinter widgets."""
    key = (product_name, category, size)
    if key in _TK_CACHE:
        return _TK_CACHE[key]
    from PIL import ImageTk

    pil_img = get_product_pil_image(product_name, category=category, size=size)
    tk_img = ImageTk.PhotoImage(pil_img)
    _TK_CACHE[key] = tk_img
    return tk_img
