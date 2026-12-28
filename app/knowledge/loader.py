"""マニュアルの走査・読込・front matter の解釈（仕様 09 §14.2）。

ファイルの解釈（Parsed）は設定に依存しない。既定値と注意は走査のたびに今の設定から導く（resolve）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

from app.knowledge.chunker import Chunk, split_document
from app.settings.models import ACTIVITY_ID_MAX

MAX_FILE_BYTES = 1024 * 1024
MAX_FRONT_MATTER_BYTES = 8 * 1024
MAX_ID = 64
MAX_TITLE = 100
MAX_URL = 512
SUFFIXES = (".md", ".txt")

_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SNOWFLAKE = re.compile(r"^[0-9]{17,20}$")  # \d は全角数字にも当たる
_KNOWN_KEYS = ("id", "title", "purpose", "updated", "visibility", "roles", "activities", "discord_url")
_VISIBILITIES = ("public", "roles", "admins")

Visibility = Literal["public", "roles", "admins"]


class ManualsDirError(Exception):
    """manuals/ が無い・フォルダでない・一覧を読めない（索引に手を触れない。09 §14.4 手順 1）。"""


# 走査


def list_files(root: Path) -> list[str]:
    """対象ファイルの相対パス（区切り /）。. と @ で始まる名前、シンボリックリンクは飛ばす。"""
    try:
        if root.is_symlink() or not root.is_dir():
            raise ManualsDirError(f"マニュアルのフォルダがありません：{root}")
    except OSError as e:
        raise ManualsDirError(f"マニュアルのフォルダを確かめられません：{type(e).__name__}: {e}") from e
    found: list[str] = []

    def walk(d: Path, rel: str, top: bool) -> None:
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError as e:
            if top:
                raise ManualsDirError(f"マニュアルのフォルダを読めません：{type(e).__name__}: {e}") from e
            raise
        for e in entries:
            if e.name.startswith((".", "@")):
                continue
            if e.is_symlink():
                continue
            sub = f"{rel}{e.name}"
            if e.is_dir(follow_symlinks=False):
                walk(Path(e.path), sub + "/", False)
            elif e.is_file(follow_symlinks=False) and e.name.lower().endswith(SUFFIXES):
                found.append(sub)

    try:
        walk(root, "", True)
    except ManualsDirError:
        raise
    except OSError as e:
        raise ManualsDirError(f"マニュアルのフォルダの一覧を読めません：{type(e).__name__}: {e}") from e
    return found


def read_bytes(root: Path, rel: str) -> bytes | None:
    """ファイルのバイト列。1 MiB を超えるなら None（不正な文書）。読めなければ OSError。"""
    path = root / rel
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        return None
    with open(path, "rb") as f:
        data = f.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        return None
    return data


# 解釈


@dataclass(frozen=True)
class Parsed:
    """1 ファイルの解釈。設定に依存しない。error があれば不正な文書。"""

    path: str
    sha256: str
    error: str | None = None
    explicit_id: str | None = None
    title: str | None = None
    visibility: Visibility | None = None  # 書かれていなければ None（既定は設定から）
    roles: tuple[str, ...] = ()
    activities: tuple[str, ...] = ()
    discord_url: str | None = None
    updated: str | None = None
    chunks: tuple[Chunk, ...] = field(default=())
    # 見え方（visibility・roles）に関わる誤り。前の版を残さない（狭める編集の失敗で広い版を残さないため）
    access_error: bool = False
    # roles の項目を書いたか（空の並び [] も含む）。並びの真偽値で判定すると roles: [] が public に倒れるため
    roles_given: bool = False


class _NoAliasLoader(yaml.SafeLoader):
    """別名（anchor・alias）を使わせない。安全な読込でも展開でメモリを使い切りうるため。"""

    def compose_node(self, parent, index):  # type: ignore[override]
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise yaml.composer.ComposerError(None, None, "別名（& と *）は使えません", event.start_mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):  # type: ignore[override]
        # 同じ項目を 2 回書くと YAML は後勝ちになり、visibility: admins が黙って上書きされうる（コード監査①）
        seen: set[object] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, (str, int, float, bool)) or key is None:
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"同じ項目が 2 回あります：{key}", key_node.start_mark
                    )
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


# 行頭・行末の空白と不可視の文字（ゼロ幅の空白・BOM など）。--- の行の判定で無視する
# 行の判定で無視する文字の分類：書式（ゼロ幅の空白・BOM・双方向の制御・ソフトハイフンなど）・制御・空白
# 列挙ではなく分類で除く（列挙に無い不可視の文字で --- の行を見落とさないため。コード監査① 第3巡）
# app/ai/tools.py の _IGNORABLE（検索結果の区切りの逃がし。09 §15.4）も同じ集合。一致は試験で確かめる
_IGNORABLE = frozenset({"Cf", "Cc", "Zs", "Zl", "Zp"})
# 見え方を決める項目（本文の先頭にあれば、front matter を書き損じたとみなして fail-closed にする）
# 行頭の記号（箇条書きの - * +、引用の >、見出しの #、太字の ** など）と、区切りの : =（TOML）を許す。
# 行頭に許すのは記号だけ（日本語の文の途中の visibility: は拾わない）（コード監査① 第4巡）
_ACCESS_KEY = re.compile(r"^[\W_]*(visibility|roles)[\W_]*?[:=]", re.IGNORECASE)
# ほかの項目（最初の行にあれば、--- で囲み損ねたとみなす）
_OTHER_KEY = re.compile(r"^[\"']?(id|title|purpose|updated|activities|discord_url)[\"']?:", re.IGNORECASE)
ACCESS_SCAN_LINES = 30


def _bare(line: str) -> str:
    """NFKC にして、空白・制御・書式の文字を除いた行（--- の行と項目らしい行の判定用）。"""
    return "".join(c for c in unicodedata.normalize("NFKC", line) if unicodedata.category(c) not in _IGNORABLE)


def access_key_error(lines: list[str]) -> str | None:
    """本文の先頭に見え方を決める項目らしい行があれば誤り（公開の範囲を指定したつもりの文書を公開しない）。"""
    seen = 0
    for line in lines:
        bare = _bare(line)
        if not bare:
            continue
        if _ACCESS_KEY.match(bare):
            return "visibility・roles らしい行が本文にあります。front matter（--- だけの行で囲む）に書いてください"
        seen += 1
        if seen >= ACCESS_SCAN_LINES:
            break
    return None


def _is_fence(line: str) -> bool:
    """空白・不可視の文字を除き、NFKC（全角の －－－ も）で - が 3 本以上だけの行。"""
    bare = _bare(line)
    return len(bare) >= 3 and set(bare) == {"-"}


def _has_bad_string(value: object) -> bool:
    """UTF-8 にできない文字（孤立したサロゲート）を含むか。DB に書けず、書き込みの失敗が続くため（コード監査①）。"""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return True
        return False
    if isinstance(value, dict):
        return any(_has_bad_string(k) or _has_bad_string(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_bad_string(v) for v in value)
    return False


def _split_front_matter(text: str) -> tuple[str | None, str, str | None, int]:
    """(front matter の文字列, 本文, 誤り, front matter の 1 行目の前にあるファイルの行の数)。

    front matter が無ければ None。行の数は先頭の空行と `---` の行の数（誤りの位置をファイルの行で出すため。CH-071）。
    """
    lines = text.split("\n")
    # 先頭の空行を飛ばし、最初の行が ---（前後の空白・不可視の文字は無視）なら front matter とみなす。
    # 書き損じで front matter が無視され、visibility の指定が黙って public になるのを防ぐ（コード監査①）
    start = 0
    while start < len(lines) and not _bare(lines[start]):
        start += 1
    if start >= len(lines) or not _is_fence(lines[start]):
        # front matter と認めなかった文書でも、書き損じた front matter を本文として公開しない（fail-closed）
        if start < len(lines) and _OTHER_KEY.match(_bare(lines[start])):
            return None, "", "front matter らしい行があります。--- だけの行で前後を囲んでください", 0
        err = access_key_error(lines[start:])
        if err:
            return None, "", err, 0
        return None, text, None, 0
    for i in range(start + 1, len(lines)):
        if _is_fence(lines[i]):
            fm = "\n".join(lines[start + 1 : i])
            if len(fm.encode("utf-8")) > MAX_FRONT_MATTER_BYTES:
                return None, "", "front matter が長すぎます（8 KiB まで）", 0
            rest = lines[i + 1 :]
            err = access_key_error(rest)
            if err:
                return None, "", err, 0
            return fm, "\n".join(rest), None, start + 1
    return None, "", "front matter を閉じる --- の行がありません", 0


def default_id(path: str) -> str | None:
    """manuals/ からの相対パスから作る既定の id。作れなければ None。"""
    stem = path.rsplit(".", 1)[0].lower()
    value = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
    if not value or len(value) > MAX_ID:
        return None
    return value


def _default_title(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0][:MAX_TITLE]


def _validate(meta: dict, errors: list[str]) -> dict:
    out: dict = {}
    for key in meta:
        if key not in _KNOWN_KEYS:
            errors.append(f"知らない項目があります：{key}")
    # 見え方を決める項目を書いたのに値が空なら誤り（既定の public に倒さない。コード監査① 第3巡）
    for key in ("visibility", "roles"):
        if key in meta and meta[key] is None:
            errors.append(f"{key} の値が空です")
    values = {k: v for k, v in meta.items() if v is not None}  # ほかの項目の null は書かなかったものとみなす

    def _str(key: str) -> str | None:
        v = values.get(key)
        if v is None:
            return None
        if not isinstance(v, str):
            errors.append(f"{key} は文字列で書いてください")
            return None
        return v

    v_id = values.get("id")
    if v_id is None:
        errors.append("id がありません")
    elif not isinstance(v_id, str) or not _ID.fullmatch(v_id) or len(v_id) > MAX_ID:
        errors.append("id は英小文字・数字・ハイフンで 64 字までにしてください")
    else:
        out["id"] = v_id

    title = _str("title")
    if "title" not in values:
        errors.append("title がありません")
    elif title is not None:
        if not title.strip():
            errors.append("title が空です")
        elif len(title) > MAX_TITLE:
            errors.append("title は 100 字までにしてください")
        else:
            out["title"] = title

    _str("purpose")

    upd = values.get("updated")
    if upd is not None:
        if isinstance(upd, dt.datetime):
            out["updated"] = upd.date().isoformat()
        elif isinstance(upd, dt.date):
            out["updated"] = upd.isoformat()
        elif isinstance(upd, str):
            out["updated"] = upd
        else:
            errors.append("updated は日付（YYYY-MM-DD）か文字列で書いてください")

    vis = values.get("visibility")
    if vis is not None:
        if vis in _VISIBILITIES:
            out["visibility"] = vis
        else:
            errors.append("visibility は public・roles・admins のどれかにしてください")

    roles = values.get("roles")
    if roles is not None:
        if not isinstance(roles, list):
            errors.append("roles は並び（[...]）で書いてください")
        else:
            ok = True
            for n, r in enumerate(roles, start=1):
                if not isinstance(r, str):
                    errors.append('roles の ID は引用符で囲んだ文字列で書いてください（例："123456789012345678"）')
                    ok = False
                    break
                if not _SNOWFLAKE.fullmatch(r):
                    # 値は出さない（誤って書いた秘密を運営ログに出さない。09 §14.2、CH-071）
                    errors.append(f"roles の ID は 17〜20 桁の数字です（{n} 番目）")
                    ok = False
                    break
            if ok:
                out["roles"] = tuple(roles)

    acts = values.get("activities")
    if acts is not None:
        if not isinstance(acts, list) or not all(isinstance(a, str) for a in acts):
            errors.append("activities は文字列の並びで書いてください")
        else:
            out["activities"] = tuple(acts)

    url = values.get("discord_url")
    if url is not None:
        if not isinstance(url, str) or not url.startswith("https://") or re.search(r"\s", url):
            errors.append("discord_url は空白を含まない https:// で始まる文字列にしてください")
        elif len(url) > MAX_URL:
            errors.append("discord_url は 512 字までにしてください")
        else:
            out["discord_url"] = url
    return out


def parse(path: str, data: bytes | None) -> Parsed:
    """1 ファイルを解釈する。data が None なら大きすぎる。"""
    if data is None:
        return Parsed(path, "", error="ファイルが大きすぎます（1 MiB まで）")
    sha = hashlib.sha256(data).hexdigest()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Parsed(path, sha, error="UTF-8 として読めません")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    markdown = path.lower().endswith(".md")

    if markdown:
        fm_text, body, err, fm_offset = _split_front_matter(text)
    else:
        # .txt は front matter を持たない。見え方を書いたつもりの .txt を公開しない（fail-closed）
        fm_text, body, err, fm_offset = None, text, access_key_error(text.split("\n")), 0
    if err:
        return Parsed(path, sha, error=err, access_error=err.startswith("visibility・roles らしい行"))
    meta: dict = {}
    explicit_id: str | None = None
    if fm_text is not None:
        try:
            loaded = yaml.load(fm_text, Loader=_NoAliasLoader)  # 安全な読込を広げたもの（別名を禁止）
        except yaml.YAMLError as e:
            text_ = _yaml_error_text(e, fm_text, fm_offset)
            return Parsed(path, sha, error=f"front matter を YAML として読めません：{text_}")
        except MemoryError:
            raise
        except Exception as e:
            # 存在しない日付（2024-02-30）・深すぎる入れ子・`!!bool foo` など、YAML の値の組み立ての失敗。
            # 英語の原文は値を形を変えて含みうる（小文字・`_` を除く）ので、例外の種類だけを出す（09 §14.2、CH-071）
            return Parsed(path, sha, error=f"front matter の値を読めません：{type(e).__name__}")
        if not isinstance(loaded, dict):
            return Parsed(
                path,
                sha,
                error=(
                    "front matter が「項目: 値」の形になっていません"
                    "（先頭の --- を front matter の始まりとみなしました）"
                ),
            )
        if _has_bad_string(loaded):
            return Parsed(path, sha, error="front matter に使えない文字（UTF-8 にできない文字）があります")
        errors: list[str] = []
        meta = _validate(loaded, errors)
        if errors:
            access = any(e.startswith(("visibility", "roles")) for e in errors)
            return Parsed(path, sha, error="；".join(errors), access_error=access)
        explicit_id = meta["id"]
        title = meta["title"]
    else:
        title = _default_title(path)
        if not title.strip():
            return Parsed(path, sha, error="ファイル名から題名を作れません。front matter に title を書いてください")

    chunks = split_document(title, body, markdown=markdown)
    return Parsed(
        path=path,
        sha256=sha,
        explicit_id=explicit_id,
        title=title,
        visibility=meta.get("visibility"),
        roles=meta.get("roles", ()),
        roles_given="roles" in meta,
        activities=meta.get("activities", ()),
        discord_url=meta.get("discord_url"),
        updated=meta.get("updated"),
        chunks=tuple(chunks),
    )


_YAML_TEXT_MAX = 120  # 英語の文 1 つの上限（位置は切らない。09 §14.2、CH-071）


def _position(line: int, column: int) -> str:
    """0 から数えた行・列を `line N, column M` にする（行・列は 1 から）。"""
    return f"line {line + 1}, column {column + 1}"


def _yaml_error_text(e: yaml.YAMLError, fm_text: str, offset: int) -> str:
    """YAML の誤りを、その行の写しを付けずに 1 行にする。行はファイルの行で数える（09 §14.2、CH-071）。

    PyYAML の文字列化は写し（約 75 字で切った行）を含み、書いた値の一部が出るので使わない。
    誤りの位置（mark）は書き換えない（context_mark と problem_mark が同じ物を指すことがある）。
    """

    def words(s: str) -> str:
        return " ".join(s.split())[:_YAML_TEXT_MAX]

    parts: list[str] = []
    if isinstance(e, yaml.MarkedYAMLError):
        ctx, prob = e.context_mark, e.problem_mark
        if e.context is not None:
            parts.append(words(e.context))
        # 前置きの位置が問題の位置と同じなら出さない（PyYAML の __str__ と同じ）
        if ctx is not None and (
            e.problem is None or prob is None or (ctx.line, ctx.column) != (prob.line, prob.column)
        ):
            parts.append(_position(ctx.line + offset, ctx.column))
        if e.problem is not None:
            parts.append(words(e.problem))
        if prob is not None:
            parts.append(_position(prob.line + offset, prob.column))
        if e.note is not None:
            parts.append(words(e.note))
    elif isinstance(e, yaml.reader.ReaderError) and isinstance(e.character, int):
        # 制御文字など。PyYAML は front matter の中の文字の位置だけを持つので、行・列に直す
        before = fm_text[: e.position]
        line = before.count("\n")
        column = e.position - (before.rfind("\n") + 1)
        parts.append(words(f"unacceptable character #x{e.character:04x}: {e.reason}"))
        parts.append(_position(line + offset, column))
    else:
        parts.append(type(e).__name__)
    return " ".join(p for p in parts if p)


# 既定値・重複の判定（走査のたびに今の設定から導く）


@dataclass(frozen=True)
class Doc:
    doc_id: str
    path: str
    title: str
    visibility: Visibility
    roles_json: str
    activities_json: str
    discord_url: str | None
    updated: str | None
    sha256: str
    chunks: tuple[Chunk, ...]

    def row_key(self) -> tuple:
        """DB の行と比べる値（09 §14.4 手順 5）。"""
        return (
            self.path,
            self.title,
            self.visibility,
            self.roles_json,
            self.activities_json,
            self.discord_url,
            self.updated,
            self.sha256,
        )


ProblemKind = Literal["invalid", "unreadable", "duplicate", "warning"]


@dataclass(frozen=True)
class Problem:
    path: str
    kind: ProblemKind
    message: str

    def describe(self) -> str:
        return f"{self.path}：{self.message}"


@dataclass
class Resolution:
    docs: list[Doc]
    problems: list[Problem]  # 注意（warning）も含む
    blocked_paths: set[str]  # 索引に入れなかったファイル（前の版を残す対象。09 §14.4）


def resolve(
    parsed: list[Parsed],
    unreadable: Collection[str],
    *,
    default_visibility: Visibility,
    known_activities: Collection[str],
    indexed_paths: Mapping[str, str],
) -> Resolution:
    """既定値・注意・id の重複を判定し、索引に入れる文書を決める。

    indexed_paths は DB の索引の doc_id → path（重複のとき前から使われている方を残すため）。
    """
    problems: list[Problem] = [
        Problem(p, "unreadable", "読めませんでした（次の走査で読み直します）") for p in unreadable
    ]
    blocked: set[str] = set(unreadable)
    candidates: dict[str, list[tuple[Parsed, str]]] = {}
    for p in parsed:
        if p.error is not None:
            if p.access_error:
                problems.append(Problem(p.path, "invalid", p.error + "（見え方の誤りのため、前の版も使いません）"))
            else:
                problems.append(Problem(p.path, "invalid", p.error))
                blocked.add(p.path)
            continue
        doc_id = p.explicit_id or default_id(p.path)
        if doc_id is None:
            problems.append(
                Problem(p.path, "invalid", "ファイル名から id を作れません。front matter に id を書いてください")
            )
            blocked.add(p.path)
            continue
        candidates.setdefault(doc_id, []).append((p, doc_id))

    docs: list[Doc] = []
    known = set(known_activities)
    for doc_id, group in sorted(candidates.items()):
        chosen: Parsed | None
        if len(group) == 1:
            chosen = group[0][0]
        else:
            paths = sorted(p.path for p, _ in group)
            keep = indexed_paths.get(doc_id)
            chosen = next((p for p, _ in group if p.path == keep), None)
            for p, _ in group:
                if chosen is not None and p.path == chosen.path:
                    continue
                problems.append(Problem(p.path, "duplicate", f"id「{doc_id}」が重なっています（{'、'.join(paths)}）"))
                blocked.add(p.path)
            if chosen is None:
                continue
        if chosen.visibility is None and chosen.roles_given:
            visibility: Visibility = "roles"  # roles だけを書いた文書を既定の public に倒さない（コード監査① 第4巡）
        else:
            visibility = chosen.visibility or default_visibility
        if visibility != "roles" and chosen.roles:
            problems.append(
                Problem(chosen.path, "warning", f"roles は visibility が roles のときだけ効きます（今は {visibility}）")
            )
        if visibility == "roles" and not chosen.roles:
            problems.append(
                Problem(chosen.path, "warning", "visibility が roles なのに roles が空です。運営だけが見られます")
            )
        for n, a in enumerate(chosen.activities, start=1):
            if a not in known:
                if _ID.fullmatch(a) and len(a) <= ACTIVITY_ID_MAX:
                    text = f"設定に無い活動です：{a}"
                else:  # 活動の id の形でない値は出さない（誤って書いた秘密を運営ログに出さない。09 §14.2、CH-071）
                    text = f"設定に無い活動です（活動の id の形でない値。{n} 番目）"
                problems.append(Problem(chosen.path, "warning", text))
        docs.append(
            Doc(
                doc_id=doc_id,
                path=chosen.path,
                title=chosen.title or "",
                visibility=visibility,
                roles_json=json.dumps(list(chosen.roles), ensure_ascii=False),
                activities_json=json.dumps(list(chosen.activities), ensure_ascii=False),
                discord_url=chosen.discord_url,
                updated=chosen.updated,
                sha256=chosen.sha256,
                chunks=chosen.chunks,
            )
        )
    problems.sort(key=lambda p: (p.path, p.kind, p.message))
    return Resolution(docs, problems, blocked)
