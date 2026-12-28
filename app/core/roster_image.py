"""パネルの、参加者のアイコンの画像（仕様 09 §39.2・§40.2）。

出欠のパネルは区分ごとに 1 枚、日程回答パネルは候補ごとに 1 枚（区分が混ざる）の PNG を作る。
元の画像のバイト列（無い人は None）と区分の並びだけを受け取り、Discord に依存しない。
時間がかかるので、呼ぶ側はイベントループの外（asyncio.to_thread）で呼ぶ。
"""

from __future__ import annotations

import io
import logging
from collections.abc import Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

log = logging.getLogger(__name__)

CELL = 104
PER_ROW = 12  # アプリは幅に合わせて縮めるので、増やすほど小さく見える（CH-088 で 10 から。15・20 は小さかった）
WIDTH = PER_ROW * CELL  # 固定（人数でアプリでの拡大率が変わらないように）
MAX_CELLS = 20  # 2 段（12＋8）。超える区分は先頭 19 人と「+N」
RING = 96  # 枠の外径
RING_WIDTH = 9
RING_GAP = 4  # 枠とアイコンの間
ICON = RING - 2 * (RING_WIDTH + RING_GAP)
SCALE = 4  # 大きく描いて縮める（枠の縁をなめらかにする）
MAX_SOURCE_BYTES = 256 * 1024
MAX_SOURCE_PIXELS = 1024 * 1024
FADED_ALPHA = 0.45  # 未回答のアイコンの不透明度

# 枠の色。best・avoid は日程回答だけの区分（09 §41.1）
COLORS = {
    "best": "#55ACEE",
    "attend": "#78B159",
    "avoid": "#F4900C",
    "undecided": "#FDCB58",
    "absent": "#DD2E44",
    "none": "#99AAB5",
}
_PLATE = "#747F8D"  # 仮のアイコン・「+N」の地
_FIGURE = "#E3E5E8"  # 仮のアイコンの図形・「+N」の字


def shown_count(total: int) -> int:
    """アイコンを出す人数（20 人を超える区分は、最後のマスを「+N」にするので 19 人）。"""
    return total if total <= MAX_CELLS else MAX_CELLS - 1


def compose(avatars: Sequence[bytes | None], category: str) -> bytes:
    """区分の全員の元の画像の並び（名前の順）から、PNG のバイト列を作る。"""
    return compose_sheet([(data, category) for data in avatars])


def compose_sheet(
    entries: Sequence[tuple[bytes | None, str]], opened: dict[bytes | None, Image.Image] | None = None
) -> bytes:
    """（元の画像, 区分）の並び（出す順）から 1 枚の PNG を作る。

    opened は開いて縮めた原本。複数の画像で同じ辞書を渡すと、同じ画像は 1 回しか開かない（§40.2）。
    20 人を超えるときの「+N」の枠は、隠れた人の区分がすべて同じならその色、混ざれば灰色（薄くしない）。
    """
    total = len(entries)
    if total == 0:
        raise ValueError("0 人の画像は作らない")
    if opened is None:
        opened = {}
    shown = shown_count(total)
    cells = []
    for data, category in entries[:shown]:
        icon = opened.get(data)
        if icon is None:
            icon = opened[data] = _icon(data)
        cells.append(_cell(icon, category, faded=category == "none"))
    if total > shown:
        hidden = {category for _data, category in entries[shown:]}
        ring = hidden.pop() if len(hidden) == 1 else "none"
        cells.append(_cell(_more_icon(total - shown), ring, faded=False))
    rows = (len(cells) + PER_ROW - 1) // PER_ROW
    sheet = Image.new("RGBA", (WIDTH, rows * CELL), (0, 0, 0, 0))
    for i, cell in enumerate(cells):
        sheet.paste(cell, ((i % PER_ROW) * CELL, (i // PER_ROW) * CELL))
    out = io.BytesIO()
    sheet.save(out, format="PNG")
    return out.getvalue()


def _cell(icon: Image.Image, category: str, *, faded: bool) -> Image.Image:
    """枠とアイコンの 1 マス（CELL 四方）。icon は ICON×SCALE 四方の RGBA（丸く切り抜く前）。"""
    size = CELL * SCALE
    cell = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    edge = (CELL - RING) // 2 * SCALE
    ImageDraw.Draw(cell).ellipse(
        (edge, edge, size - edge - 1, size - edge - 1), outline=COLORS[category], width=RING_WIDTH * SCALE
    )
    mask = Image.new("L", icon.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, icon.width - 1, icon.height - 1), fill=255)
    alpha = ImageChops.multiply(icon.getchannel("A"), mask)
    if faded:
        alpha = alpha.point(lambda v: round(v * FADED_ALPHA))
    icon = icon.copy()  # 原本は次の候補でも使うので書き換えない（09 §40.2）
    icon.putalpha(alpha)
    offset = (size - icon.width) // 2
    cell.alpha_composite(icon, (offset, offset))
    return cell.resize((CELL, CELL), Image.Resampling.LANCZOS)


def _icon(data: bytes | None) -> Image.Image:
    """元の画像を ICON×SCALE 四方にする。無い・読めない・大きすぎるときは仮のアイコン。"""
    side = ICON * SCALE
    if data is not None:
        try:
            if len(data) > MAX_SOURCE_BYTES:
                raise ValueError(f"アイコンが大きすぎます（{len(data)} バイト）")
            with Image.open(io.BytesIO(data), formats=["PNG"]) as src:  # ほかの形式の読み取りは通さない（§39.2）
                if src.width * src.height > MAX_SOURCE_PIXELS:
                    raise ValueError(f"アイコンが大きすぎます（{src.width}×{src.height}）")
                return ImageOps.fit(src.convert("RGBA"), (side, side), Image.Resampling.LANCZOS)
        except Exception as e:  # 1 人の失敗で全体を止めない
            log.warning(f"アイコンを読めませんでした：{type(e).__name__}: {e}", extra={"kind": "avatar_decode_failed"})
    return _placeholder(side)


def _placeholder(side: int) -> Image.Image:
    """人の形の仮のアイコン（灰色の地に、頭と肩）。"""
    img = Image.new("RGBA", (side, side), _PLATE)
    draw = ImageDraw.Draw(img)
    draw.ellipse((side * 0.32, side * 0.18, side * 0.68, side * 0.54), fill=_FIGURE)
    draw.ellipse((side * 0.18, side * 0.60, side * 0.82, side * 1.24), fill=_FIGURE)
    return img


def _more_icon(n: int) -> Image.Image:
    """「+N」のマスの中身（字は Pillow に同梱の書体）。"""
    side = ICON * SCALE
    img = Image.new("RGBA", (side, side), _PLATE)
    draw = ImageDraw.Draw(img)
    text = f"+{n}"
    size = side // 2
    font = ImageFont.load_default(size=size)
    while draw.textlength(text, font=font) > side * 0.8 and size > 8:
        size -= 4
        font = ImageFont.load_default(size=size)
    draw.text((side / 2, side / 2), text, font=font, fill=_FIGURE, anchor="mm")
    return img
