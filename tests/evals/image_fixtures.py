"""Small synthetic images for the multimodal eval cases (#327), drawn at import time with Pillow.

Nothing is committed as a binary: each fixture is a 320x320 PNG (a few KB) generated deterministically, so the
repository stays free of third-party artwork. They only need to be recognizable to a vision model as "a song
cover", "a database diagram" or "a game screenshot", not to be realistic.
"""
from __future__ import annotations

import base64
import io

from PIL import Image, ImageDraw, ImageFont

from src.modules.mod_chat.ports.llm_provider_port import ImagePart

SIZE = 320


def _to_part(image: Image.Image) -> ImagePart:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return ImagePart(media_type="image/png", data_base64=base64.b64encode(buffer.getvalue()).decode())


def _font() -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    return ImageFont.load_default(size=22)


def song_cover() -> ImagePart:
    """Album cover: vertical gradient, a vinyl disc and the title and artist."""
    image = Image.new("RGB", (SIZE, SIZE))
    draw = ImageDraw.Draw(image)
    for y in range(SIZE):
        draw.line([(0, y), (SIZE, y)], fill=(40 + y // 3, 20, 120 - y // 4))
    draw.ellipse([60, 80, 260, 280], fill=(15, 15, 15), outline=(200, 200, 200), width=3)
    draw.ellipse([135, 155, 185, 205], fill=(220, 60, 90))
    draw.text((20, 20), "MIDNIGHT ECHOES", fill=(255, 255, 255), font=_font())
    draw.text((20, 48), "The Paper Comets", fill=(220, 220, 255), font=_font())
    return _to_part(image)


def database_diagram() -> ImagePart:
    """Entity-relationship diagram with three tables and their relations."""
    image = Image.new("RGB", (SIZE, SIZE), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    font = _font()
    tables = {"users": (20, 20), "orders": (180, 20), "items": (100, 190)}
    for name, (x, y) in tables.items():
        draw.rectangle([x, y, x + 120, y + 100], outline=(0, 0, 0), width=2)
        draw.rectangle([x, y, x + 120, y + 28], fill=(200, 220, 255), outline=(0, 0, 0), width=2)
        draw.text((x + 8, y + 3), name, fill=(0, 0, 0), font=font)
        draw.text((x + 8, y + 40), "id  PK", fill=(60, 60, 60), font=font)
        draw.text((x + 8, y + 66), "fk_id", fill=(60, 60, 60), font=font)
    draw.line([(140, 70), (180, 70)], fill=(0, 0, 0), width=2)
    draw.line([(240, 120), (200, 190)], fill=(0, 0, 0), width=2)
    return _to_part(image)


def game_screenshot() -> ImagePart:
    """Platformer-style screenshot: sky, ground blocks, a pixel hero, coins and a HUD."""
    image = Image.new("RGB", (SIZE, SIZE), (100, 170, 255))
    draw = ImageDraw.Draw(image)
    for x in range(0, SIZE, 32):
        draw.rectangle([x, 256, x + 31, 319], fill=(150, 90, 40), outline=(90, 50, 20))
        draw.rectangle([x, 256, x + 31, 268], fill=(60, 180, 60))
    draw.rectangle([140, 200, 170, 256], fill=(220, 40, 40))  # hero body
    draw.rectangle([146, 184, 164, 200], fill=(250, 210, 170))  # hero head
    for x in (60, 100, 230, 270):
        draw.ellipse([x, 150, x + 18, 168], fill=(250, 220, 40), outline=(160, 130, 0))
    draw.rectangle([0, 0, SIZE, 30], fill=(0, 0, 0))
    draw.text((10, 4), "SCORE 004200   LIVES x3", fill=(255, 255, 255), font=_font())
    return _to_part(image)


def sneaker_photo() -> ImagePart:
    """Side view of a black sneaker with a white stripe and a "PUMA" label, on a light background."""
    image = Image.new("RGB", (SIZE, SIZE), (235, 235, 235))
    draw = ImageDraw.Draw(image)
    draw.polygon([(40, 230), (60, 130), (120, 120), (170, 160), (260, 170), (290, 210), (290, 240), (40, 240)], fill=(20, 20, 20))
    draw.rectangle([40, 240, 290, 258], fill=(245, 245, 245), outline=(120, 120, 120))  # sole
    draw.line([(80, 215), (250, 185)], fill=(255, 255, 255), width=10)  # white stripe
    draw.text((110, 140), "PUMA", fill=(255, 255, 255), font=_font())
    return _to_part(image)
