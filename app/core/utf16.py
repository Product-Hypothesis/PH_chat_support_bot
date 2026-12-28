"""UTF-16 の単位で数えて切る（仕様 09 §38.6、CH-064）。

Discord の Windows 版のアプリはモーダルの入力欄の上限を UTF-16 の単位で数える（09 §38.4 の UL-02）。
入力欄に入れる既定の値が欄の上限を超えないよう、ここで数えて切る。依存は持たない。

数え方：コードポイントごとに U+10000 以上（補助面の文字）を 2、それ以外を 1 と数える。孤立した
サロゲートも 1 と数え、例外を出さない（str.encode("utf-16") は孤立したサロゲートで例外になるので使わない）。
"""

from __future__ import annotations

_BMP_END = 0xFFFF


def _units(ch: str) -> int:
    return 2 if ord(ch) > _BMP_END else 1


def utf16_len(text: str) -> int:
    """text を UTF-16 の単位で数えた長さ。"""
    return sum(_units(ch) for ch in text)


def cut_utf16(text: str, limit: int) -> str:
    """text を前から UTF-16 の単位で limit まで切る。補助面の文字は割らず、入りきらないものは丸ごと落とす。"""
    if limit <= 0:
        return ""
    used = 0
    for i, ch in enumerate(text):
        used += _units(ch)
        if used > limit:
            return text[:i]
    return text
