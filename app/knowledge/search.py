"""マニュアルの検索と見せてよい範囲（仕様 09 §14.5・§14.6、D-11）。

見せてよいかは検索の時点で SQL の段階で絞る（Claude へ渡す前・返答の組み立ての前）。
"""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import math
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass

from app.knowledge.chunker import HEADING_SEP, normalize

log = logging.getLogger(__name__)

QUERY_MAX = 100
TERMS_MAX = 10
KANA_MIN = 5  # 英数字に接するひらがなの断片を残す字数の下限（09 §14.5、CH-102）
CANDIDATE_LIMIT = 500
DEVICES = ("iphone", "android", "smartphone", "pc")
# 2 文字以下の語の点（BM25）の定数（09 §14.5 の 6、CH-037）。設定にしない
BM25_K1 = 1.2
BM25_B = 0.75

_DELIMS = re.compile(r"[\s、。，．,.!?！？・／/「」『』（）()［］\[\]【】]+")


@dataclass(frozen=True)
class Audience:
    """見え方。public が真なら他の人にも見える場所への回答。"""

    public: bool
    role_ids: frozenset[str] = frozenset()
    is_admin: bool = False

    @classmethod
    def everyone(cls) -> Audience:
        return cls(public=True)

    @classmethod
    def private(cls, role_ids: Collection[str], *, is_admin: bool) -> Audience:
        return cls(public=False, role_ids=frozenset(role_ids), is_admin=is_admin)


def can_use(visibility: str, roles: Collection[str], audience: Audience) -> bool:
    """09 §14.6 の表。"""
    if visibility == "public":
        return True
    if audience.public:
        return False
    if audience.is_admin:
        return visibility in ("roles", "admins")
    if visibility == "roles":
        return bool(roles) and not audience.role_ids.isdisjoint(roles)
    return False


def visible_doc_ids(conn: sqlite3.Connection, audience: Audience) -> list[str]:
    out: list[str] = []
    for doc_id, visibility, roles_json in conn.execute(
        "SELECT doc_id, visibility, roles_json FROM manual_documents WHERE status = 'ok'"
    ):
        try:
            roles = json.loads(roles_json)
        except (TypeError, ValueError):
            roles = []
        if not isinstance(roles, list):
            roles = []
        if can_use(visibility, [str(r) for r in roles], audience):
            out.append(doc_id)
    return out


# 語の分解


def _script(ch: str) -> str:
    o = ord(ch)
    if 0x3041 <= o <= 0x309F:
        return "hiragana"
    if 0x30A0 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF:  # 長音符 ー（U+30FC）を含む
        return "katakana"
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0xF900 <= o <= 0xFAFF or ch in "々〆":
        return "kanji"
    if ch.isalnum():  # ASCII 以外の英字・数字（ハングル・キリル文字など）も語として残す（コード監査①② 第3巡）
        return "alnum"
    return "other"


def _runs(term: str) -> list[tuple[str, str]]:
    """文字の種類の境目で分ける。(種類, 文字列) の並び。"""
    runs: list[tuple[str, str]] = []
    for ch in term:
        k = _script(ch)
        if runs and runs[-1][0] == k:
            runs[-1] = (k, runs[-1][1] + ch)
        else:
            runs.append((k, ch))
    return runs


def _fragments(term: str) -> list[str]:
    """文字の種類の境目で分け、ひらがなだけの断片を捨てる。"""
    # ひらがな（助詞など）と記号（- や :）の断片は捨てる。記号が短い語になると、ほぼ全部の節に当たるため（コード監査①）
    return [text for kind, text in _runs(term) if kind not in ("hiragana", "other")]


def _kana_beside_alnum(term: str) -> list[str]:
    """英数字のすぐ前か後ろにある、KANA_MIN 字以上のひらがなの断片。

    「Botでできること」を、空白のある見出し「Bot でできること」に当てるため（09 §14.5、CH-102）。
    """
    runs = _runs(term)
    out: list[str] = []
    for i, (kind, text) in enumerate(runs):
        neighbors = [k for k, _ in runs[max(i - 1, 0) : i] + runs[i + 1 : i + 2]]
        if kind == "hiragana" and len(text) >= KANA_MIN and "alnum" in neighbors:
            out.append(text)
    return out


def split_terms(query: str) -> list[str]:
    """検索語を語に分ける（09 §14.5）。元の語、断片、英数字に接するひらがなの順に 10 語まで。"""
    text = normalize(query)[:QUERY_MAX]
    # 記号だけの語（*** や ---）は捨てる。短い語として LIKE でほぼ全部の節に当たるため（コード監査①）
    originals = [t for t in _DELIMS.split(text) if t and any(_script(c) != "other" for c in t)]
    frags: list[str] = []
    kana: list[str] = []  # 最後に置き、ほかの語を 10 語の外へ押し出さない
    for t in originals:
        if len(t) >= 4 and len({_script(c) for c in t}) > 1:
            frags.extend(_fragments(t))
            kana.extend(_kana_beside_alnum(t))
    terms: list[str] = []
    for t in originals + frags + kana:
        if t and t not in terms:
            terms.append(t)
    return terms[:TERMS_MAX]


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


_LIKE_COND = "search_heading LIKE ? ESCAPE '\\' OR search_body LIKE ? ESCAPE '\\'"


def _like_pattern(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _strip_title(search_heading: str, head: str) -> str:
    """検索用の見出しの階層から題名の段（head＝normalize(題名)）を除く（09 §14.5 の 4）。題名だけなら空。"""
    if search_heading == head:
        return ""
    prefix = head + HEADING_SEP
    if search_heading.startswith(prefix):
        return search_heading[len(prefix) :]
    return ""  # 今の分割では起きない（防御）


def _short_term_score(
    haystack: str, length: int, short_terms: Sequence[str], df: dict[str, int], n: int, avgdl: float
) -> float:
    """2 文字以下の語の BM25 の点の和（09 §14.5 の 6）。haystack は casefold 済み、length は casefold の前の字数。"""
    score = 0.0
    norm = BM25_K1 * (1 - BM25_B + BM25_B * length / avgdl)
    for t in short_terms:
        tf = haystack.count(t)
        if not tf:
            continue
        idf = math.log((n - df[t] + 0.5) / (df[t] + 0.5) + 1)
        score += idf * tf * (BM25_K1 + 1) / (tf + norm)
    return score


@dataclass(frozen=True)
class Hit:
    chunk_id: int
    doc_id: str
    title: str
    heading_path: str
    body: str
    discord_url: str | None
    matched_terms: tuple[str, ...]  # 一致した語（並べ方の試験で使う。抜粋は CH-022 で廃止）


def search(
    conn: sqlite3.Connection,
    query: str,
    audience: Audience,
    top_k: int,
    *,
    activity_id: str | None = None,
    device: str | None = None,
) -> list[Hit]:
    terms = split_terms(query)
    if not terms:
        return []
    docs = json.dumps(visible_doc_ids(conn, audience), ensure_ascii=False)
    long_terms = [t for t in terms if len(t) >= 3]
    # 2 文字以下の語は casefold で束ねる（6 の点の語。LIKE は元の語のどれかで当てる。09 §14.5）
    short_groups: dict[str, list[str]] = {}
    for t in terms:
        if len(t) < 3:
            short_groups.setdefault(t.casefold(), []).append(t)
    folded_short = list(short_groups)
    bm25 = _long_term_bm25(conn, long_terms, docs) if long_terms else {}

    n_chunks, avgdl = 0, 1.0
    df: dict[str, int] = {}
    ids = set(bm25)
    if short_groups:
        # 見せてよい全チャンクを 1 回だけ走査し、N・avgdl・df と 2 文字以下の語の候補（上限なし）をとる
        # （09 §14.5 の「検索」と 6、CH-038。コード監査②P2-1）
        conds = []
        like_params: list[str] = []
        for originals in short_groups.values():
            conds.append(" OR ".join(_LIKE_COND for _ in originals))
            like_params += [p for t in originals for p in (_like_pattern(t), _like_pattern(t))]
        cols = ", ".join(f"({c})" for c in conds)
        total_len = 0
        counts = [0] * len(conds)
        for cid, length, *hits in conn.execute(
            f"SELECT id, length(search_heading) + 1 + length(search_body), {cols} "
            "FROM manual_chunks WHERE doc_id IN (SELECT value FROM json_each(?))",
            (*like_params, docs),
        ):
            n_chunks += 1
            total_len += length
            if any(hits):
                ids.add(int(cid))
                for i, h in enumerate(hits):
                    counts[i] += bool(h)
        avgdl = total_len / n_chunks if n_chunks else 1.0
        df = dict(zip(folded_short, counts, strict=True))
    if not ids:
        return []

    # 並べ方に要る列だけを 1 行ずつ読み、上位 top_k 件だけを残す（原文は後で読み直す。09 §14.5、CH-038）
    cur = conn.execute(
        "SELECT c.id, c.doc_id, d.title, c.search_heading, c.search_body, c.device_tag, d.activities_json, c.position "
        "FROM manual_chunks c JOIN manual_documents d ON d.doc_id = c.doc_id "
        "WHERE c.id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(ids)),),
    )
    folded_terms = [t.casefold() for t in terms]
    # 4 の見出しの語の数は 2 文字以上の語だけで数える（1 字の断片で bm25 の差を覆さない。09 §14.5 の 4、CH-039）
    heading_terms = [f for t, f in zip(terms, folded_terms, strict=True) if len(t) >= 2]
    devices = {device} if device else set()
    if device in ("iphone", "android"):
        devices.add("smartphone")
    per_doc: dict[str, tuple[str, bool]] = {}  # doc_id → (normalize(題名), 活動の一致)

    def keyed() -> Iterator[tuple[tuple, int, tuple[str, ...]]]:
        for cid, doc_id, title, s_head, s_body, tag, acts_json, position in cur:
            doc = per_doc.get(doc_id)
            if doc is None:
                try:
                    acts = json.loads(acts_json)
                except (TypeError, ValueError):
                    acts = []
                act_hit = activity_id is not None and isinstance(acts, list) and activity_id in acts
                doc = per_doc[doc_id] = (normalize(title), act_hit)
            head, act_hit = doc
            haystack = (s_head + "\n" + s_body).casefold()
            matched = tuple(t for t, f in zip(terms, folded_terms, strict=True) if f in haystack)
            dev_hit = bool(devices) and tag in devices
            section_heading = _strip_title(s_head, head).casefold()
            head_n = sum(1 for f in heading_terms if f in section_heading)
            short_score = (
                _short_term_score(haystack, len(s_head) + 1 + len(s_body), folded_short, df, n_chunks, avgdl)
                if folded_short
                else 0.0
            )
            key = (
                -len(matched),
                0 if act_hit else 1,
                0 if dev_hit else 1,
                -head_n,  # 4 は bm25 の前（bm25 は索引全体の統計で動くため。09 §14.5、CH-039）
                bm25.get(cid, float("inf")),
                -short_score,
                doc_id,
                position,
            )
            yield key, int(cid), matched

    # キーは (doc_id, position) で終わり一意なので、全件を並べた先頭 top_k 件と同じ
    top = heapq.nsmallest(top_k, keyed(), key=lambda x: x[0])
    if not top:
        return []
    full = {
        int(r[0]): r[1:]
        for r in conn.execute(
            "SELECT c.id, c.doc_id, d.title, c.heading_path, c.body, d.discord_url "
            "FROM manual_chunks c JOIN manual_documents d ON d.doc_id = c.doc_id "
            "WHERE c.id IN (SELECT value FROM json_each(?))",
            (json.dumps([cid for _, cid, _ in top]),),
        )
    }
    # 読み取りトランザクションの中（search_and_count・search_topics）なら欠けない。外で呼ばれ、間に消えた節は飛ばす
    return [Hit(cid, *full[cid], matched) for _, cid, matched in top if cid in full]


def _long_term_bm25(conn: sqlite3.Connection, long_terms: Sequence[str], docs: str) -> dict[int, float]:
    """3 文字以上の語の FTS5 の候補（bm25 の小さい順に 500 件。切り目の同点はすべて残す。09 §14.5、CH-038）。

    上限のログは、切り目（500 件目の bm25）より悪い行が外れたときだけ出す（CH-040）。
    """
    sql = (
        "SELECT manual_chunks_fts.rowid, bm25(manual_chunks_fts) AS s FROM manual_chunks_fts "
        "JOIN manual_chunks c ON c.id = manual_chunks_fts.rowid "
        "WHERE manual_chunks_fts MATCH ? AND c.doc_id IN (SELECT value FROM json_each(?))"
    )
    match = " OR ".join(_fts_phrase(t) for t in long_terms)
    limit = CANDIDATE_LIMIT  # 上限＋1 を定数にせず呼ぶたびに計算する（試験の monkeypatch を効かせるため）
    rows = conn.execute(sql + " ORDER BY s LIMIT ?", (match, docs, limit + 1)).fetchall()
    if len(rows) > limit:
        cut = rows[limit - 1][1]
        if rows[limit][1] > cut:
            # 切り目以下はちょうど先頭の limit 件。その後ろは外れる
            rows = rows[:limit]
            truncated = True
        else:
            # 切り目の同点を、索引に入れた順（作り直しの直後は doc_id の字の順）で選ばない
            rows = conn.execute(f"SELECT * FROM ({sql}) WHERE s <= ?", (match, docs, cut)).fetchall()
            truncated = bool(
                conn.execute(f"SELECT EXISTS (SELECT 1 FROM ({sql}) WHERE s > ?)", (match, docs, cut)).fetchone()[0]
            )
        if truncated:
            log.info("検索の候補を上限で切りました", extra={"kind": "manual_search_truncated"})
    return {int(r[0]): float(r[1]) for r in rows}


def get_chunk(
    conn: sqlite3.Connection, chunk_id: int, doc_id: str, heading_path: str, audience: Audience
) -> Hit | None:
    """節を 1 つ読む（09 §16.8）。番号・文書 ID・見出しの階層が一致し、文書が ok で、見え方で見てよいものだけ。"""
    r = conn.execute(
        "SELECT c.id, c.doc_id, d.title, c.heading_path, c.body, d.discord_url, d.visibility, d.roles_json "
        "FROM manual_chunks c JOIN manual_documents d ON d.doc_id = c.doc_id "
        "WHERE c.id = ? AND c.doc_id = ? AND c.heading_path = ? AND d.status = 'ok'",
        (chunk_id, doc_id, heading_path),
    ).fetchone()
    if r is None:
        return None
    cid, did, title, heading, body, url, visibility, roles_json = r
    try:
        roles = json.loads(roles_json)
    except (TypeError, ValueError):
        roles = []
    if not isinstance(roles, list):
        roles = []
    if not can_use(visibility, [str(x) for x in roles], audience):
        return None
    return Hit(int(cid), did, title, heading, body, url, ())


def vocabulary(conn: sqlite3.Connection) -> str:
    """取り込んだ文書の題名・見出し・本文を 1 つの文にする（09 §49.2。名前と普通の言葉を見分けるためだけに使う）。

    見え方では絞らない。本人にも Claude にも見せないこと。
    """
    titles = conn.execute("SELECT title FROM manual_documents WHERE status = 'ok'").fetchall()
    chunks = conn.execute(
        "SELECT c.heading_path, c.body FROM manual_chunks c "
        "JOIN manual_documents d ON d.doc_id = c.doc_id WHERE d.status = 'ok'"
    ).fetchall()
    return "\n".join(text for row in (*titles, *chunks) for text in row)


def count_visible(conn: sqlite3.Connection, audience: Audience) -> int:
    return len(visible_doc_ids(conn, audience))


def _in_read_transaction[T](conn: sqlite3.Connection, fn: Callable[[], T]) -> T:
    """fn を 1 つの読み取りトランザクション（同じ時点の索引）で行う（09 §14.7・§25.1）。"""
    conn.execute("BEGIN")
    try:
        result = fn()
    except BaseException:
        # 元の例外（索引の破損など）を COMMIT の失敗で覆わない。SQLite が既に巻き戻していることもある（コード監査①）
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                log.exception("読み取りの巻き戻しに失敗しました", extra={"kind": "manual_search_rollback_failed"})
        raise
    conn.execute("COMMIT")
    return result


def search_and_count(
    conn: sqlite3.Connection, query: str, audience: Audience, top_k: int, **kw: str | None
) -> tuple[list[Hit], int]:
    """検索と見てよい文書の数を、1 つの読み取りトランザクション（同じ時点の索引）で行う。

    見てよい文書の判定と節の取り出しの間に走査が見え方を書き換えても、古い判定で節を返さないため（コード監査①）。
    """
    return _in_read_transaction(
        conn, lambda: (search(conn, query, audience, top_k, **kw), count_visible(conn, audience))
    )


# 話題（キーワード検索の対話。09 §25、CH-022）

_DEVICE_HEADINGS = frozenset(
    {
        "スマホ",
        "スマートフォン",
        "携帯",
        "携帯電話",
        "パソコン",
        "pc",
        "mac",
        "macos",
        "windows",
        "iphone",
        "ipad",
        "ios",
        "android",
        "アンドロイド",
    }
)


def device_key(segment: str) -> str:
    """見出しの 1 段の比べ方（NFKC・casefold・前後の空白の除去。09 §25.1）。"""
    return normalize(segment).casefold().strip()


def is_device_heading(segment: str) -> bool:
    """見出しの 1 段が端末名そのものか（全体一致。「スマホで音が出ない」は偽。09 §25.1）。"""
    return device_key(segment) in _DEVICE_HEADINGS


def topic_base(heading_path: str) -> tuple[str, str | None]:
    """(基の見出し, 端末の段)。最後の段が端末の見出しでなければ (heading_path, None)（09 §25.1）。"""
    head, sep, last = heading_path.rpartition(HEADING_SEP)
    if sep and is_device_heading(last):
        return head, last
    return heading_path, None


def chunk_digest(doc_id: str, heading_path: str) -> str:
    """ボタンの照合の値（09 §25.1）。番号の使い回しで別の節を指さないため。"""
    return hashlib.sha256(f"{doc_id}\n{heading_path}".encode()).hexdigest()[:8]


def group_hits(hits: Sequence[Hit]) -> list[list[Hit]]:
    """出てきた順に (doc_id, 基の見出し) で話題へまとめる（09 §25.2）。各話題の先頭が代表の節。"""
    groups: dict[tuple[str, str], list[Hit]] = {}
    for h in hits:
        groups.setdefault((h.doc_id, topic_base(h.heading_path)[0]), []).append(h)
    return list(groups.values())


@dataclass(frozen=True)
class TopicChunk:
    chunk_id: int
    heading_path: str
    device: str | None  # 端末の段（原文）。無ければ None
    body: str


@dataclass(frozen=True)
class Topic:
    doc_id: str
    title: str
    discord_url: str | None
    base: str  # 基の見出し
    pressed: TopicChunk  # 押した（読み出しの起点の）節
    chunks: tuple[TopicChunk, ...]  # position の順


@dataclass(frozen=True)
class TopicSearch:
    groups: list[list[Hit]]
    visible_docs: int
    opened: Topic | None  # 話題が 1 件で読めたときだけ


def _read_topic(conn: sqlite3.Connection, chunk_id: int, digest: str, audience: Audience) -> Topic | None:
    """トランザクションを持たない話題の読み出し（09 §25.4）。"""
    r = conn.execute(
        "SELECT c.doc_id, d.title, c.heading_path, d.discord_url, d.visibility, d.roles_json "
        "FROM manual_chunks c JOIN manual_documents d ON d.doc_id = c.doc_id "
        "WHERE c.id = ? AND d.status = 'ok'",
        (chunk_id,),
    ).fetchone()
    if r is None:
        return None
    doc_id, title, heading, url, visibility, roles_json = r
    if chunk_digest(doc_id, heading) != digest:
        return None
    try:
        roles = json.loads(roles_json)
    except (TypeError, ValueError):
        roles = []
    if not isinstance(roles, list):
        roles = []
    if not can_use(visibility, [str(x) for x in roles], audience):
        return None
    base = topic_base(heading)[0]
    chunks: list[TopicChunk] = []
    pressed: TopicChunk | None = None
    for cid, path, body in conn.execute(
        "SELECT id, heading_path, body FROM manual_chunks WHERE doc_id = ? ORDER BY position", (doc_id,)
    ):
        b, device = topic_base(path)
        if b != base:
            continue
        tc = TopicChunk(int(cid), path, device, body)
        chunks.append(tc)
        if tc.chunk_id == chunk_id:
            pressed = tc
    if pressed is None:  # 同じトランザクションなので起きない（防御）
        return None
    return Topic(doc_id, title, url, base, pressed, tuple(chunks))


def read_topic(conn: sqlite3.Connection, chunk_id: int, digest: str, audience: Audience) -> Topic | None:
    return _in_read_transaction(conn, lambda: _read_topic(conn, chunk_id, digest, audience))


def _find_by_digest(conn: sqlite3.Connection, digest: str, audience: Audience) -> int | None:
    """見てよい文書の節から、照合の値が一致する最初の節の番号（09 §48.3）。"""
    visible = set(visible_doc_ids(conn, audience))
    for cid, doc_id, heading in conn.execute(
        "SELECT id, doc_id, heading_path FROM manual_chunks ORDER BY doc_id, position"
    ):
        if doc_id in visible and chunk_digest(doc_id, heading) == digest:
            return int(cid)
    return None


def read_cited(conn: sqlite3.Connection, chunk_id: int, digest: str, audience: Audience) -> Topic | None:
    """出典の節の読み出し（09 §48.3）。番号で読めなければ、同じ文書・見出しの今の節を探す。

    節の番号は文書を直すたびに変わるが、公開の返答のボタンは長く残るため。
    """

    def run() -> Topic | None:
        topic = _read_topic(conn, chunk_id, digest, audience)
        if topic is not None:
            return topic
        found = _find_by_digest(conn, digest, audience)
        return None if found is None else _read_topic(conn, found, digest, audience)

    return _in_read_transaction(conn, run)


def search_topics(conn: sqlite3.Connection, query: str, audience: Audience, top_k: int, topics_max: int) -> TopicSearch:
    """検索・見てよい文書の数・話題へのまとめ・（1 件なら）話題の読み出しを 1 つのトランザクションで（09 §25.2）。"""

    def run() -> TopicSearch:
        groups = group_hits(search(conn, query, audience, top_k))[:topics_max]
        visible = count_visible(conn, audience)
        opened = None
        if len(groups) == 1:
            rep = groups[0][0]
            opened = _read_topic(conn, rep.chunk_id, chunk_digest(rep.doc_id, rep.heading_path), audience)
        return TopicSearch(groups, visible, opened)

    return _in_read_transaction(conn, run)
