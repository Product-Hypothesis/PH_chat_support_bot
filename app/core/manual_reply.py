"""マニュアルの検索結果の返答（仕様 09 §14.7・§25）。Discord に依存しない。

キーワード検索の結果は、候補の話題をボタンで選ばせ、端末で分かれる話題は端末を聞き、
選んだ節を全文で出す対話の形（09 §25、D-51、CH-022）。
"""

from __future__ import annotations

from collections.abc import Sequence

from app.core import texts
from app.core.guide import KW_ID, MESSAGE_LIMIT, Button, Reply, escape_text, panel_custom_id
from app.knowledge.chunker import HEADING_SEP
from app.knowledge.search import Hit, Topic, TopicChunk, chunk_digest, device_key, topic_base
from app.settings import Settings

HEADING_SHOWN = 100
LABEL_MAX = 80  # Discord のボタンのラベルの上限
TOPICS_MAX = 4  # 一覧に並べる話題の数（09 §25.2）
DEVICES_MAX = 5  # 端末の質問のボタンの数（1 行。09 §25.4）
SECTION_MESSAGES_MAX = 3  # 全文の通数の上限（09 §25.5）

MC_TEMPLATE = r"sb1:mc:(?P<chunk>[0-9]{1,18}):(?P<digest>[0-9a-f]{8}):(?P<op>g|s|f)"  # f は AI の回答の出典（09 §48）


def mc_custom_id(chunk_id: int, digest: str, op: str) -> str:
    return f"sb1:mc:{chunk_id}:{digest}:{op}"


def _buttons(*, again: bool, again_style: str = "primary") -> tuple[tuple[Button, ...], ...]:
    row: list[Button] = []
    if again:
        # 2c から sb1:kw（sb1:panel:ask は AI が使えると質問のモーダルを開くため。09 §15.9）
        row.append(Button(texts.BTN_SEARCH_AGAIN, KW_ID, again_style))  # type: ignore[arg-type]
    row.append(Button(texts.BTN_SUPPORT, panel_custom_id("support")))
    return (tuple(row),)


def _cited_buttons() -> tuple[tuple[Button, ...], ...]:
    """出典から開いた画面のボタン。まだ検索していないので［もう一度探す］とは書かない（09 §48.3）。"""
    return ((Button(texts.BTN_KEYWORD, KW_ID), Button(texts.BTN_SUPPORT, panel_custom_id("support"))),)


def _cut(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "…"


def fit_body(body: str, room: int) -> str:
    """本文を room 字に収める。超えれば末尾を削って「…」を付ける（09 §25.5。§16.8 と共有）。"""
    if len(body) <= room:
        return body
    return body[: max(0, room - 1)] + "…"


def _rest(title: str, heading_path: str) -> str:
    """heading_path から題名を除いた見出し（無ければ空）。"""
    prefix = title + HEADING_SEP
    return heading_path[len(prefix) :] if heading_path.startswith(prefix) else ""


def heading_label(title: str, heading_path: str) -> str:
    """「**題名** › 見出し」。見出しは題名を除いた heading_path（無ければ題名だけ）。"""
    rest = _rest(title, heading_path)
    shown = f"**{escape_text(_cut(title, HEADING_SHOWN))}**"
    if not rest:
        return shown
    return f"{shown} › {escape_text(_cut(rest, HEADING_SHOWN))}"


def _button_label(text: str) -> str:
    return text if len(text) <= LABEL_MAX else text[: LABEL_MAX - 1] + "…"


# 候補の一覧（09 §25.2）


def search_reply(settings: Settings, groups: Sequence[Sequence[Hit]], *, visible_docs: int) -> Reply:
    contact = settings.support.contact_text
    if visible_docs == 0:
        return Reply(f"{texts.SEARCH_NO_MANUALS}\n{contact}", _buttons(again=False))
    if not groups:
        return Reply(f"{texts.SEARCH_NOT_FOUND}\n{contact}", _buttons(again=True))
    entries: list[tuple[str, Button]] = []
    for n, group in enumerate(groups[:TOPICS_MAX], start=1):
        rep = group[0]
        base = topic_base(rep.heading_path)[0]
        line = f"{n}. {heading_label(rep.title, base)}"
        button = Button(
            _button_label(f"{n}. {_rest(rep.title, base) or rep.title}"),
            mc_custom_id(rep.chunk_id, chunk_digest(rep.doc_id, rep.heading_path), "g"),
            "primary",
        )
        entries.append((line, button))
    controls = _buttons(again=True, again_style="secondary")

    def build(items: list[tuple[str, Button]], truncated: bool) -> Reply:
        parts = [texts.SEARCH_PICK, *(line for line, _ in items)]
        if truncated:
            parts.append(texts.CARD_TRUNCATED)
        return Reply("\n".join(parts), (*((b,) for _, b in items), *controls))

    reply = build(entries, False)
    truncated = False
    # 防御：題名・見出しは 100 字までなので、4 件で 1000 字ほどに収まり、正常には起きない（09 §25.2）
    while len(reply.text) > MESSAGE_LIMIT and len(entries) > 1:
        entries.pop()
        truncated = True
        reply = build(entries, truncated)
    if len(reply.text) > MESSAGE_LIMIT:
        text = reply.text[: MESSAGE_LIMIT - len(texts.CARD_TRUNCATED) - 1] + "\n" + texts.CARD_TRUNCATED
        reply = Reply(text, reply.rows)
    return reply


# 話題を開く・全文（09 §25.4・§25.5）


def _full_buttons() -> tuple[tuple[Button, ...], ...]:
    return _buttons(again=True)


def _devices(topic: Topic) -> list[TopicChunk]:
    """端末の段ごとの最初の節（position の順）。同一判定は NFKC・casefold（09 §25.1）。"""
    seen: set[str] = set()
    out: list[TopicChunk] = []
    for c in topic.chunks:
        if c.device is None:
            continue
        key = device_key(c.device)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def topic_reply(topic: Topic, *, cited: bool = False) -> list[Reply]:
    """［候補］を押したとき：端末の段が 2〜5 つなら端末の質問、そうでなければ話題の全文。

    cited は AI の回答の出典から開いたか（ボタンだけが違う。09 §48.3）。
    """
    devices = _devices(topic)
    if 2 <= len(devices) <= DEVICES_MAX:
        text = f"{heading_label(topic.title, topic.base)}\n{texts.TOPIC_DEVICE_ASK}"
        row = tuple(
            Button(
                _button_label(c.device or ""),
                mc_custom_id(c.chunk_id, chunk_digest(topic.doc_id, c.heading_path), "s"),
                "primary",
            )
            for c in devices
        )
        controls = _cited_buttons() if cited else _buttons(again=True, again_style="secondary")
        return [Reply(text, (row, *controls))]
    return _full_text(topic, topic.chunks, cited=cited)


def section_reply(topic: Topic, *, cited: bool = False) -> list[Reply]:
    """［端末］を押したとき：前置きの節と、押した節と同じ端末の段の節（09 §25.5）。"""
    pressed = topic.pressed.device
    key = device_key(pressed) if pressed is not None else None
    chunks = [c for c in topic.chunks if c.device is None or (key is not None and device_key(c.device) == key)]
    return _full_text(topic, chunks, cited=cited)


def cited_reply(topic: Topic) -> list[Reply]:
    """［全文を見る］を押したとき：端末の節ならその端末の全文、そうでなければ話題を開く（09 §48.3）。"""
    if topic.pressed.device is not None:
        return section_reply(topic, cited=True)
    return topic_reply(topic, cited=True)


def _full_text(topic: Topic, chunks: Sequence[TopicChunk], *, cited: bool = False) -> list[Reply]:
    """節の本文を原文のまま（改行を残す）、節の切れ目で 2000 字ごとの通に分ける。最大 3 通（09 §25.5）。"""
    last_path = chunks[-1].heading_path if chunks else topic.base
    head = heading_label(topic.title, last_path)
    msgs: list[str] = []
    cur = head
    started = False  # 今の通に本文を足したか（見出しの行の直後は改行 1 つ、節の間は空行）
    for c in chunks:
        body = fit_body(c.body, MESSAGE_LIMIT)  # 防御：1 節は 1500 字以内（09 §14.3）
        cand = cur + ("\n\n" if started else "\n") + body
        if len(cand) <= MESSAGE_LIMIT:
            cur = cand
        else:
            msgs.append(cur)
            cur = body
        started = True
    msgs.append(cur)

    truncated = False
    if len(msgs) > SECTION_MESSAGES_MAX:
        rest = "\n\n".join(msgs[SECTION_MESSAGES_MAX - 1 :])
        msgs = [*msgs[: SECTION_MESSAGES_MAX - 1], rest]
        truncated = True
    tail_lines = [texts.SEARCH_POSTED.format(url=topic.discord_url)] if topic.discord_url else []
    last = msgs[-1]
    tail = "\n".join([*tail_lines, *([texts.CARD_TRUNCATED] if truncated else [])])
    if not truncated and (not tail or len(last) + 1 + len(tail) <= MESSAGE_LIMIT):
        msgs[-1] = f"{last}\n{tail}" if tail else last
    elif not truncated and len(msgs) < SECTION_MESSAGES_MAX:
        msgs.append(tail)  # 掲示の行だけの 1 通
    else:
        if not truncated:
            tail = "\n".join([*tail_lines, texts.CARD_TRUNCATED])
        msgs[-1] = fit_body(last, MESSAGE_LIMIT - 1 - len(tail)) + "\n" + tail
    replies = [Reply(t) for t in msgs[:-1]]
    replies.append(Reply(msgs[-1], _cited_buttons() if cited else _full_buttons()))
    return replies


def stale_topic_reply() -> Reply:
    """古い候補（09 §25.6）。見られない・消えた・照合が合わないを区別しない。"""
    return Reply(texts.TOPIC_STALE, _buttons(again=True))


def cited_stale_reply() -> Reply:
    """出典の節を開けないとき（09 §48.3）。変わった・消えた・見られないを区別しない。"""
    return Reply(texts.FULL_STALE, _cited_buttons())


def reindex_reply(
    *,
    dir_ok: bool,
    documents: int,
    chunks: int,
    excluded: Sequence[str],
    failed: bool = False,
    failed_docs: int = 0,
) -> str:
    """/admin reindex の結果の文（09 §14.8）。"""
    if failed:
        return texts.REINDEX_FAILED
    if not dir_ok:
        return texts.REINDEX_DIR_FAILED
    head = texts.REINDEX_DONE.format(documents=documents, chunks=chunks, excluded=len(excluded))
    partial = [texts.REINDEX_PARTIAL.format(failed=failed_docs)] if failed_docs else []
    lines = [head, *partial, *(f"- {escape_text(e)}" for e in excluded)]
    text = "\n".join(lines)
    while len(text) > MESSAGE_LIMIT and len(lines) > 1:
        lines.pop()
        text = "\n".join([*lines, texts.CARD_TRUNCATED])
    return text
