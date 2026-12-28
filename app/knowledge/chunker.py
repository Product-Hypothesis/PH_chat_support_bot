"""本文の分割・見出しの階層・端末の印（仕様 09 §14.3）。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# 分割の規則の版。規則を変えたら上げる（起動時に全件を作り直す。09 §14.4）
CHUNKER_VERSION = "1"

CHUNK_MAX = 1500
HEADING_SEP = " › "

_FENCE = re.compile(r"^(`{3,}|~{3,})")

# 端末の印（上から順に採る）。照合は NFKC・casefold した見出しで行う
_ALPHA_WORD = r"(?<![a-z])(?:{})(?![a-z])"
_DEVICE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iphone", re.compile(_ALPHA_WORD.format("iphone|ipad|ios"))),
    ("android", re.compile(_ALPHA_WORD.format("android") + "|アンドロイド")),
    ("smartphone", re.compile("スマホ|スマートフォン|携帯")),
    ("pc", re.compile("パソコン|" + _ALPHA_WORD.format("windows|macos|mac|pc"))),
)


def normalize(text: str) -> str:
    """検索用の写し（NFKC）。索引と検索語の両方に同じものをかける。"""
    return unicodedata.normalize("NFKC", text)


@dataclass(frozen=True)
class Chunk:
    position: int
    heading_path: str  # 原文
    device_tag: str | None
    body: str  # 原文
    search_heading: str  # NFKC
    search_body: str  # NFKC


def device_tag(headings: list[str]) -> str | None:
    """題名を除く見出しを深い方から見て、最初に当てはまった印。"""
    for h in reversed(headings):
        folded = normalize(h).casefold()
        for tag, pattern in _DEVICE_RULES:
            if pattern.search(folded):
                return tag
    return None


def _split_long(body: str) -> list[str]:
    """1500 字を超える本文を、段落 → 行 → 字の順の切れ目で分ける。"""
    if len(body) <= CHUNK_MAX:
        return [body]
    # (断片, 前の断片とのつなぎ)。段落の間は空行、段落の中の行は改行、1 行を字で切った間はつなぎなし
    pieces: list[tuple[str, str]] = []
    for para in re.split(r"\n[ \t]*\n", body):
        para = para.strip("\n")
        if not para.strip():
            continue
        if len(para) <= CHUNK_MAX:
            pieces.append((para, "\n\n"))
            continue
        sep = "\n\n"
        for line in para.split("\n"):
            while len(line) > CHUNK_MAX:
                pieces.append((line[:CHUNK_MAX], sep))
                line = line[CHUNK_MAX:]
                sep = ""
            pieces.append((line, sep))
            sep = "\n"
    # 先頭から 1500 字以内に詰める
    out: list[str] = []
    current = ""
    for p, sep in pieces:
        candidate = p if not current else current + sep + p
        if len(candidate) <= CHUNK_MAX:
            current = candidate
        else:
            if current.strip():
                out.append(current)
            current = p
    if current.strip():
        out.append(current)
    return out


@dataclass
class _Section:
    headings: list[str]
    lines: list[str]


def _sections_md(text: str) -> list[_Section]:
    sections: list[_Section] = [_Section([], [])]
    h2: str | None = None
    fence: str | None = None
    for line in text.split("\n"):
        if fence is not None:
            sections[-1].lines.append(line)
            m = _FENCE.match(line)
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= len(fence)
                and not line[len(m.group(1)) :].strip()
            ):
                fence = None
            continue
        m = _FENCE.match(line)
        if m:
            fence = m.group(1)
            sections[-1].lines.append(line)
            continue
        if line.startswith("## "):
            h2 = line[3:].strip()
            sections.append(_Section([h2], []))
        elif line.startswith("### "):
            h3 = line[4:].strip()
            sections.append(_Section([h2, h3] if h2 is not None else [h3], []))
        else:
            sections[-1].lines.append(line)
    return sections


def split_document(title: str, text: str, *, markdown: bool) -> list[Chunk]:
    sections = _sections_md(text) if markdown else [_Section([], text.split("\n"))]
    chunks: list[Chunk] = []
    for sec in sections:
        body = "\n".join(sec.lines).strip("\n")
        if not body.strip():
            continue
        heading_path = HEADING_SEP.join([title, *sec.headings])
        tag = device_tag(sec.headings)
        for piece in _split_long(body):
            chunks.append(
                Chunk(
                    position=len(chunks),
                    heading_path=heading_path,
                    device_tag=tag,
                    body=piece,
                    search_heading=normalize(heading_path),
                    search_body=normalize(piece),
                )
            )
    return chunks
