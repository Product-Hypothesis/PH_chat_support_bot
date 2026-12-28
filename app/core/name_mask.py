"""Claude へ送る文の、名前と連絡先の置き換え（仕様 09 §49.2、CH-104）。Discord と DB に依存しない。

見つけられたものだけを〔メンバーA〕のような仮の名に替え、Claude の返事では元に戻す。すべては見つけられない保険。
ここではログを書かない（文の中身・名前・対応表をログに残さないため）。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any

MEMBER = "メンバー"
EMAIL = "メールアドレス"
PHONE = "電話番号"
POSTAL = "郵便番号"
KINDS = (MEMBER, EMAIL, PHONE, POSTAL)

_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
# 種類ごとの番号：A〜Z、AA〜ZZ（702 個）
_CODES = (*_LETTERS, *(a + b for a in _LETTERS for b in _LETTERS))

_SPACE = " " + chr(0x3000)  # 半角と全角の空白
_WIDE_UPPER = f"{chr(0xFF21)}-{chr(0xFF3A)}"  # 全角の英大文字
_WIDE_LOWER = f"{chr(0xFF41)}-{chr(0xFF5A)}"
_DIGIT = f"0-9{chr(0xFF10)}-{chr(0xFF19)}"
_ZERO = f"0{chr(0xFF10)}"
_ALPHA = f"A-Za-z{_WIDE_UPPER}{_WIDE_LOWER}"

_KIND_RE = "|".join(KINDS)
_KEY = re.compile(rf"(?:{_KIND_RE})[A-Z]{{1,2}}")
_TOKEN_RE = rf"〔(?:{_KIND_RE})[{_SPACE}]?[A-Z{_WIDE_UPPER}]{{1,2}}〕"
_TOKEN = re.compile(_TOKEN_RE)
# 戻すときの読み方：括弧つきか、括弧が落ちていて後ろに英字が続かないもの
_READ = re.compile(
    rf"〔(?P<k1>{_KIND_RE})[{_SPACE}]?(?P<c1>[A-Z{_WIDE_UPPER}]{{1,2}})〕"
    rf"|(?P<k2>{_KIND_RE})[{_SPACE}]?(?P<c2>[A-Z{_WIDE_UPPER}]{{1,2}})(?![{_ALPHA}])"
)
_RESERVED = re.compile(rf"(?P<kind>{_KIND_RE})[{_SPACE}]?(?P<code>[A-Z{_WIDE_UPPER}]{{1,2}})")

_EMAIL_RE = r"[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}"
# 電話番号の区切り：- ‐ － – ー 半角の空白 半角と全角の丸括弧
_DASHES = rf"\-{chr(0x2010)}{chr(0xFF0D)}{chr(0x2013)}ー"
_SEP = rf"[{_DASHES} (){chr(0xFF08)}{chr(0xFF09)}]"
_D = f"[{_DIGIT}]"
_SPLIT_RE = rf"{_D}{{1,4}}{_SEP}{{1,2}}{_D}{{1,4}}{_SEP}{{1,2}}{_D}{{3,4}}"
_PHONE_RE = (
    # 「数字と / か -」の後は、日付や長い番号の途中とみなす（「2/05 1000-2000」）
    rf"(?<![{_DIGIT}{_ALPHA}])(?<!{_D}[/{chr(0xFF0F)}{_DASHES}])(?:"
    rf"[+{chr(0xFF0B)}][8{chr(0xFF18)}][1{chr(0xFF11)}]{_SEP}{{0,2}}(?:[{_ZERO}][){chr(0xFF09)}]{_SEP}?)?(?P<intl>{_SPLIT_RE}|{_D}{{9,10}})"
    rf"|(?P<home>(?=[{_ZERO}])(?:{_SPLIT_RE}|{_D}{{10,11}}))"
    rf")(?![{_DIGIT}{_ALPHA}])"
)
# 目印の後の空白・コロン・「は」は 1 つずつまで（数は _postal で確かめる）
_POSTAL_RE = (
    rf"(?P<mark>(?:〒|{POSTAL})(?P<gap>[{_SPACE}：:は]{{0,4}}))(?P<code>{_D}{{3}}[{_DASHES} ]?{_D}{{4}})(?!{_D})"
)

_HONORIFIC = re.compile(rf"[{_SPACE}]?(?:さん|さま|様(?!子)|ちゃん|くん|君|氏|殿|先輩)")
# 一度伏せた名前が語の途中でも伏せる長さ（§49.2 の境界）
KNOWN_ASCII_MIN = 5
KNOWN_KATAKANA_MIN = 3
_COMMON = frozenset({"www", "http", "https", "com"})

Find = Callable[[str, str], str | None]  # 種類と元の字面 → 仮の名（括弧なし）


def _with_token(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """文の中の仮の名を先に読み飛ばすための形。"""
    return re.compile(rf"(?P<token>{_TOKEN_RE})|(?:{pattern})", flags)


_EMAIL = _with_token(_EMAIL_RE)
_PHONE = _with_token(_PHONE_RE)
_POSTAL = _with_token(_POSTAL_RE)
_DIGITS = re.compile(_D)


def _replace(pattern: re.Pattern[str], text: str, fn: Callable[[re.Match[str]], str | None]) -> str:
    """当たった所を fn の返す文に替える。None なら替えず、1 字先から探し直す（re.sub は当たりの終わりまで飛ぶ）。"""
    out: list[str] = []
    done = at = 0
    while (m := pattern.search(text, at)) is not None:
        if m.group("token") is not None:
            at = m.end()
            continue
        new = fn(m)
        if new is None:
            at = m.start() + 1
            continue
        out += (text[done : m.start()], new)
        done = at = m.end()
    out.append(text[done:])
    return "".join(out)


def _ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _digit(ch: str) -> bool:
    return _DIGITS.fullmatch(ch) is not None


def _katakana(ch: str) -> bool:
    """片仮名（ー・踊り字・小書きの拡張・半角を含む。中黒は含めない）。"""
    o = ord(ch)
    return 0x30A1 <= o <= 0x30FA or 0x30FC <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF or 0xFF66 <= o <= 0xFF9F


def _hiragana_only(text: str) -> bool:
    """平仮名だけか（長音の ー は、平仮名が 1 つ以上あるときだけ平仮名とみなす）。"""
    return all(0x3041 <= ord(c) <= 0x309F or c == "ー" for c in text) and text.strip("ー") != ""


def _kanji(ch: str) -> bool:
    o = ord(ch)
    return ch == "々" or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0x20000 <= o


def _joined(text: str, start: int, end: int, same: Callable[[str], bool]) -> bool:
    """端の字と隣の字がどちらも same か（語の途中に当たっているか）。"""
    if start > 0 and same(text[start]) and same(text[start - 1]):
        return True
    return end < len(text) and same(text[end - 1]) and same(text[end])


def texts_in(value: object) -> Iterator[str]:
    """辞書・並びの中の文字列をたどる（鍵は読まない）。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from texts_in(v)
    elif isinstance(value, list | tuple):
        for v in value:
            yield from texts_in(v)


def clean_aliases(value: object) -> dict[str, str]:
    """保存した対応表を読む。仮の名の形の鍵と、空でない文字列の値だけを採る（§49.3）。"""
    if not isinstance(value, dict):
        return {}
    return {
        k: v for k, v in value.items() if isinstance(k, str) and _KEY.fullmatch(k) and isinstance(v, str) and v != ""
    }


def cut(text: str, limit: int) -> str:
    """limit 字までに切る。仮の名の途中になるなら、その手前で切る。"""
    if len(text) <= limit:
        return text
    for m in _TOKEN.finditer(text):
        if m.start() < limit < m.end():
            return text[: m.start()]
    return text[:limit]


class Masker:
    """1 つの相談の置き換え。aliases（仮の名 → 元の字面）は、渡した辞書に足していく。"""

    def __init__(
        self,
        names: Iterable[str],
        vocabulary: str = "",
        aliases: dict[str, str] | None = None,
        reserved: Iterable[str] = (),
    ) -> None:
        self.aliases: dict[str, str] = {} if aliases is None else aliases
        self._vocabulary = vocabulary.casefold()
        self._names = self._usable(names)
        self._back: dict[tuple[str, str], str] = {}
        for key, original in self.aliases.items():
            self._back.setdefault((self._kind_of(key), original.casefold()), key)
        self._taken = set(self.aliases)
        for text in (vocabulary, *reserved):
            for m in _RESERVED.finditer(text):
                code = unicodedata.normalize("NFKC", m["code"])
                # 「メンバーAB」は、メンバーA と読まれることもあるので両方を避ける
                self._taken |= {m["kind"] + code, m["kind"] + code[0]}

    # 置き換える

    def mask(self, text: str) -> str:
        return self._settle(text, assign=True)

    def mask_known(self, text: str) -> str:
        """割り当て済みのものだけを置き換える（新しい仮の名は作らない）。"""
        return self._settle(text, assign=False)

    def learn(self, texts: Sequence[str]) -> None:
        """一緒に送る文をまとめて読み、仮の名を先に割り当てる。

        弱い名前は敬称のある所で初めて見つかるので、別の文にある敬称の無い同じ名前を漏らさないようにする。
        """
        size = -1
        while size != len(self.aliases):
            size = len(self.aliases)
            for text in texts:
                self.mask(text)

    def _settle(self, text: str, *, assign: bool) -> str:
        """変わらなくなるまで繰り返す（同じ文の中で後から見つかった名前にも効かせ、2 回かけても変わらないように）。"""
        while (new := self._once(text, assign)) != text:
            text = new
        return text

    def _once(self, text: str, assign: bool) -> str:
        find = self._assign if assign else self._known
        text = _replace(_EMAIL, text, lambda m: self._token(find(EMAIL, m.group())))
        text = _replace(_POSTAL, text, lambda m: self._postal(m, find))
        text = _replace(_PHONE, text, lambda m: self._phone(m, find))
        for kind in (EMAIL, POSTAL, PHONE):
            for original in self._originals(kind):
                text = self._known_contact(text, kind, original)
        names = self._originals(MEMBER)
        if assign:
            names += self._names
        lowered = text.lower()
        for name in sorted(dict.fromkeys(names), key=len, reverse=True):
            if name.lower() in lowered:
                text = self._name(text, name, find)
        return text

    def _postal(self, m: re.Match[str], find: Find) -> str | None:
        gap = m["gap"].replace(chr(0x3000), " ")
        if len(set(gap)) != len(gap):  # 同じものが 2 つ以上
            return None
        token = self._token(find(POSTAL, m["code"]))
        return None if token is None else m["mark"] + token

    def _phone(self, m: re.Match[str], find: Find) -> str | None:
        digits = len(_DIGITS.findall(m["intl"] or m["home"]))
        if digits not in ((9, 10) if m["intl"] else (10, 11)):
            return None
        return self._token(find(PHONE, m.group()))

    def _known_contact(self, text: str, kind: str, original: str) -> str:
        """一度伏せた連絡先は、目印や区切りが無くても置き換える（返事に戻した後の送り直しで漏らさないため）。"""
        if original.lower() not in text.lower():
            return text
        same = _ascii_alnum if kind == EMAIL else _digit

        def fn(m: re.Match[str]) -> str | None:
            return None if _joined(text, m.start(), m.end(), same) else self._token(self._known(kind, original))

        return _replace(_with_token(re.escape(original), re.IGNORECASE), text, fn)

    def _name(self, text: str, name: str, find: Find) -> str:
        weak = self._weak(name)

        def fn(m: re.Match[str]) -> str | None:
            start, end = m.span()
            # 一度伏せた名前は、戻した後に別の語とつながっても伏せる（「ケンジカップ」「新入田中歓迎会」）。
            # 短い英数字・片仮名と、数字だけの名前（ID や URL の途中に当たる）は境界を守る
            known = len(name) if self._known(MEMBER, name) is not None else 0
            if (known < KNOWN_ASCII_MIN or name.isdigit()) and _joined(text, start, end, _ascii_alnum):
                return None
            if known < KNOWN_KATAKANA_MIN and _joined(text, start, end, _katakana):
                return None
            if weak and known < 2:
                if start > 0 and _kanji(text[start]) and _kanji(text[start - 1]):
                    return None
                if text[max(0, start - 1) : start] not in ("@", "＠") and not _HONORIFIC.match(text, end):
                    return None
            return self._token(find(MEMBER, m.group()))

        return _replace(_with_token(re.escape(name), re.IGNORECASE), text, fn)

    def _weak(self, name: str) -> bool:
        """普通の言葉と区別しにくい名前か（§49.2 の弱い名前）。"""
        folded = name.casefold()
        return (
            len(name) <= 2 or _hiragana_only(name) or name.isdigit() or folded in _COMMON or folded in self._vocabulary
        )

    @staticmethod
    def _usable(names: Iterable[str]) -> list[str]:
        """前後の空白を除き、文字か数字を含むものだけを残す。

        〔〕は仮の名の括弧と紛れるので、名前に含めない（「〔幹部〕田中太郎」は「田中太郎」にする）。
        """
        out: list[str] = []
        for n in names:
            parts = re.split("[〔〕]", re.sub("〔[^〔〕]*〕", "〕", n))
            if not any(p.strip() for p in parts):
                parts = re.split("[〔〕]", n)
            out += (p.strip() for p in parts)
        return [n for n in out if any(unicodedata.category(c)[0] in "LN" for c in n)]

    # 対応表

    @staticmethod
    def _kind_of(key: str) -> str:
        return next(k for k in KINDS if key.startswith(k))

    @staticmethod
    def _token(key: str | None) -> str | None:
        return None if key is None else f"〔{key}〕"

    def _originals(self, kind: str) -> list[str]:
        return sorted((v for k, v in self.aliases.items() if self._kind_of(k) == kind), key=len, reverse=True)

    def _known(self, kind: str, original: str) -> str | None:
        return self._back.get((kind, original.casefold()))

    def _assign(self, kind: str, original: str) -> str | None:
        """元の字面の仮の名。無ければ次のものを割り当てる。尽きていれば None（置き換えない）。"""
        known = self._known(kind, original)
        if known is not None:
            return known
        key = next((kind + c for c in _CODES if kind + c not in self._taken), None)
        if key is None:
            return None
        self._taken.add(key)
        self.aliases[key] = original
        self._back[(kind, original.casefold())] = key
        return key

    # 元に戻す

    def unmask(self, text: str) -> str:
        """辞書にある仮の名だけを元の字面に戻す（戻した文字列はもう一度読まない）。"""
        return _READ.sub(lambda m: self.aliases.get(self._read(m)[1], m.group()), text)

    def unmask_names(self, text: str) -> str:
        """名前だけを戻し、連絡先の仮の名は種類の語（「電話番号」）にする（要約用。§49.4）。"""

        def fn(m: re.Match[str]) -> str:
            kind, key = self._read(m)
            if key not in self.aliases:
                return m.group()
            return self.aliases[key] if kind == MEMBER else kind

        return _READ.sub(fn, text)

    def unmask_value(self, value: Any) -> Any:
        """辞書・並びの中の文字列を戻した写しを返す（鍵は変えない）。"""
        if isinstance(value, str):
            return self.unmask(value)
        if isinstance(value, dict):
            return {k: self.unmask_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.unmask_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.unmask_value(v) for v in value)
        return value

    @staticmethod
    def _read(m: re.Match[str]) -> tuple[str, str]:
        kind = m["k1"] or m["k2"]
        return kind, kind + unicodedata.normalize("NFKC", m["c1"] or m["c2"])
