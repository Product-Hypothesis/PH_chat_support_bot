"""Claude の最終応答から返答（Reply）を組み立てる。出典の照合・切り詰め・障害の表示（仕様 09 §15.8・§15.10）。

Discord に依存しない。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from app.ai import prompts
from app.ai.runner import FinalAnswer
from app.ai.tools import Delivered
from app.core import guide, manual_reply, texts
from app.core.guide import MESSAGE_LIMIT, Button, Reply, escape_text, panel_custom_id
from app.knowledge.chunker import HEADING_SEP
from app.knowledge.search import Hit, chunk_digest
from app.settings import Settings
from app.settings.models import Activity

log = logging.getLogger(__name__)

TEXT_MAX = 1500
CHOICES_MAX = 5
CHOICE_LEN = 80
CITATIONS_MAX = 5
HEADING_SHOWN = 100
QUOTE_MAX = 100
FALLBACK_BODY_MAX = 1500

# custom_id（§15.9・§15.10）
KW_ID = guide.KW_ID
KW_TEMPLATE = guide.KW_TEMPLATE
CV_ACTIONS = (
    "c0", "c1", "c2", "c3", "c4", "more", "solved", "input", "reply", "reset", "support",
    "done", "stuck", "next", "dsp", "dpc", "dip", "dan",
)  # fmt: skip
CV_TEMPLATE = (
    r"sb1:cv:(?P<conv>[0-9]{1,18}):(?P<turn>[0-9]{1,6}):"
    r"(?P<act>c[0-4]|more|solved|input|reply|reset|support|done|stuck|next|dsp|dpc|dip|dan)"
)
# 端末のボタン（09 §16.7）：操作 → 端末の値
DEVICE_ACTS = {"dsp": "smartphone", "dpc": "pc", "dip": "iphone", "dan": "android"}
DEVICE_LABELS = {"dsp": texts.BTN_SMARTPHONE, "dpc": texts.BTN_PC, "dip": texts.BTN_IPHONE, "dan": texts.BTN_ANDROID}


def cv_custom_id(conv_id: int, turn: int, act: str) -> str:
    cid = f"sb1:cv:{conv_id}:{turn}:{act}"
    if not re.fullmatch(CV_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない値：{cid!r}")
    return cid


def _cut(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "…"


def clean_choices(choices: Sequence[str]) -> list[str]:
    """前後の空白を除いて空を捨て、先頭 5 件・各 80 字まで（§15.8）。保存する選択肢もこれ（§15.6）。"""
    out: list[str] = []
    for c in choices:
        c = c.strip()
        if not c:
            continue
        out.append(c[:CHOICE_LEN])
        if len(out) == CHOICES_MAX:
            break
    return out


# 一般的な案内の本文から除くもの（09 §43.2）。URL は空白を除く ASCII の文字（! 〜 ~）が続く範囲
_URL_HEAD = r"(?:https?://|discord\.gg/|discord(?:app)?\.com/)"
_MD_LINK = re.compile(
    rf"\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(\s*<?{_URL_HEAD}(?:[^()\n]|\([^()\n]*\))*\)", re.IGNORECASE
)
_STRIPPED = re.compile(
    rf"<{_URL_HEAD}[!-;=?-~]*>"  # < > で囲んだ URL（< と > を含まない）
    rf"|{_URL_HEAD}[!-~]*"
    r"|<(?:#|@[!&]?)[0-9]+>",  # Discord の表記（チャンネル・利用者・ロール）
    re.IGNORECASE,
)


STRIP_INPUT_MAX = TEXT_MAX * 2  # 除く前に切る長さ（除いた跡を繰り返し見るので、長い入力で遅くしない）
_URL_TAIL = ")*`_~.,;:!?"  # URL の直後の記号は、文の側のものとして残す（括弧や飾りが片側だけになるのを防ぐ）


def _strip_one(m: re.Match[str]) -> str:
    found = m.group(0)
    return "" if found.startswith("<") else found[len(found.rstrip(_URL_TAIL)) :]


def strip_links(text: str) -> str:
    """URL・Markdown のリンク（文だけ残す）・Discord の表記を除く。除いた跡に新しくできたものも除く。"""
    text = text[:STRIP_INPUT_MAX]
    while True:
        cut = _STRIPPED.sub(_strip_one, _MD_LINK.sub(r"\1", text))
        if cut == text:
            return cut
        text = cut


def _verify_pairs(
    citations: Sequence[tuple[str, int]],
    this_request: Mapping[int, Delivered],
    conversation: Mapping[int, Delivered],
) -> list[tuple[int, Delivered]]:
    out: list[tuple[int, Delivered]] = []
    seen: set[int] = set()
    for doc_id, chunk_id in citations:
        if chunk_id in seen:
            continue
        d = this_request.get(chunk_id) or conversation.get(chunk_id)
        if d is None or d.doc_id != doc_id:
            continue
        seen.add(chunk_id)
        out.append((chunk_id, d))
        if len(out) == CITATIONS_MAX:
            break
    return out


def verify_citations(
    citations: Sequence[tuple[str, int]],
    this_request: Mapping[int, Delivered],
    conversation: Mapping[int, Delivered],
) -> list[Delivered]:
    """渡した節と照合し、照合できたものを重複なく先頭 5 件まで返す（この依頼の表を優先。§15.8）。"""
    return [d for _, d in _verify_pairs(citations, this_request, conversation)]


@dataclass(frozen=True)
class Judged:
    """判定の結果（正本。保存と表示の両方がこれを使う。§15.8・§16.6）。"""

    verified: list[Delivered]
    hidden: bool  # Claude の本文を隠したか（出典が残らない。hidden_last）
    choices: list[str]  # ボタンにする選択肢（保存する choices）
    # 2d（§16.6）。case は "over_limit"・"step_hidden"・"step"・"ask_device"・"general"・"other"
    case: str = "other"
    over_limit: bool = False  # over_limit_last
    step_text: str | None = None  # 数える手順の本文（steps に足す。数えないなら None）
    last_step: tuple[str, int, str] | None = None
    device_acts: tuple[str, ...] = ()  # 端末の問いで出すボタン
    pairs: tuple[
        tuple[int, Delivered], ...
    ] = ()  # verified と同じ並びの（chunk_id, 出典）。［全文を見る］に使う（§48）
    linkable: bool = False  # チャンネルのリンクを付けてよい返答か（表示する answer・general・step・info。§43.6）

    @property
    def suppressed(self) -> bool:
        """Claude の本文を出さなかったか（引き継ぎに使わない。§15.6・§16.6）。"""
        return self.hidden or self.over_limit


def judge(
    final: FinalAnswer,
    this_request: Mapping[int, Delivered],
    conversation: Mapping[int, Delivered],
    *,
    step_count: int = 0,
    device: str = "",
    max_steps: int = 0,
    searched: bool = False,
) -> Judged:
    """max_steps が 0 なら手順の上限を見ない。device はこの依頼で使う端末（§16.4）。

    searched は、この依頼か直前の話の続きでマニュアルを検索済みか（一般的な案内を出す条件。§43.2）。
    """
    pairs = _verify_pairs(final.citations, this_request, conversation)
    verified = [d for _, d in pairs]
    kind = final.kind
    if kind == "ask_device" and device in ("iphone", "android", "pc"):
        log.info("端末が決まっているのに端末を聞かれました", extra={"kind": "ai_device_already_known"})
        kind = "clarify"
    if kind == "step":
        if max_steps > 0 and step_count >= max_steps:
            return Judged(verified, False, [], case="over_limit", over_limit=True)
        if not verified:
            return Judged(verified, True, [], case="step_hidden")
        chunk_id, first = pairs[0]
        return Judged(
            verified,
            False,
            clean_choices(final.choices),
            case="step",
            step_text=final.text.strip()[: prompts.STEP_TEXT_MAX],
            last_step=(first.doc_id, chunk_id, first.heading_path),
            linkable=True,
        )
    if kind == "ask_device":
        acts = ("dip", "dan") if device == "smartphone" else ("dsp", "dpc")
        return Judged(verified, False, [], case="ask_device", device_acts=acts)
    if kind == "general":
        # 出典は見ない。検索していない・本文が空なら、出典の無い answer と同じ表示にする
        if not searched or not final.text.strip():
            log.info(f"一般的な案内を表示しませんでした（検索済み {searched}）", extra={"kind": "ai_general_hidden"})
            return Judged([], True, [])
        return Judged([], False, clean_choices(final.choices), case="general", linkable=True)
    hidden = kind == "answer" and not verified
    return Judged(
        verified,
        hidden,
        [] if hidden else clean_choices(final.choices),
        pairs=tuple(pairs),
        linkable=not hidden and kind in ("answer", "info"),
    )


def lacks_text(final: FinalAnswer, judged: Judged) -> bool:
    """Claude の本文を出すはずの返答で、本文が空か（09 §15.8、CH-091）。"""
    if judged.suppressed or judged.case == "ask_device":
        return False  # 固定の文を出す返答（端末の問いは answer_view が文を補う）
    return not final.text.strip()


def citation_line(d: Delivered) -> str:
    prefix = d.title + HEADING_SEP
    rest = d.heading_path[len(prefix) :] if d.heading_path.startswith(prefix) else ""
    line = f"・**{escape_text(_cut(d.title, HEADING_SHOWN))}**"
    if rest:
        line += f" › {escape_text(_cut(rest, HEADING_SHOWN))}"
    if d.discord_url:
        line += f"（掲示：{d.discord_url}）"
    return line


def merge_pairs(pairs: Sequence[tuple[int, Delivered]]) -> list[tuple[int, Delivered]]:
    """文書と見出しが同じ出典を、最初の 1 件にまとめる（長くて分かれた節。09 §48.1）。"""
    seen: dict[tuple[str, str], tuple[int, Delivered]] = {}
    for chunk_id, d in pairs:
        seen.setdefault((d.doc_id, d.heading_path), (chunk_id, d))
    return list(seen.values())


def _full_text_buttons(pairs: Sequence[tuple[int, Delivered]], shown: int) -> tuple[Button, ...]:
    """出典の節の全文を開くボタン。shown は表示に残った出典の行の数（09 §48.1・§48.2）。"""
    return tuple(
        Button(
            texts.BTN_FULL if len(pairs) == 1 else texts.BTN_FULL_N.format(n=n),
            manual_reply.mc_custom_id(chunk_id, chunk_digest(d.doc_id, d.heading_path), "f"),
        )
        for n, (chunk_id, d) in enumerate(pairs[:shown], start=1)
    )


def quote_line(user_id: str, utterance: str) -> str:
    return f"> <@{user_id}>：{escape_text(_cut(utterance, QUOTE_MAX))}"


def recruit_activity(settings: Settings, final: FinalAnswer) -> Activity | None:
    """募集先の行を出す活動（09 §44.2）。聞き返しで、ID が設定の活動と完全に一致するときだけ。"""
    if final.kind != "clarify":
        return None
    return guide.find_activity(settings, final.activity)


def recruit_line(activity: Activity, *, link: bool) -> str:
    """募集先の行。link は投稿先を本人に見せてよいか（09 §44.2）。"""
    template = texts.RECRUIT_TARGET_LINK if link else texts.RECRUIT_TARGET
    return template.format(activity=escape_text(activity.name), forum=activity.forum_channel_id)


QUESTION_MAX = 3500  # モーダルに置く質問の文の上限（Text Display は 4000 字。09 §44.3）
_FALLBACK_PREFIX = re.compile(re.escape(texts.MENTION_FALLBACK_PREFIX).replace(re.escape("{user}"), "[0-9]+"))
_CHANNEL_REF = re.compile(r"<#([0-9]+)>")
_SOURCES_HEAD = "\n\n出典：\n"
_SOURCE_LINE = re.compile(r"・|[1-5]\. \*\*")  # Bot が付ける出典の行の頭（番号は 09 §48.1）


def question_text(content: str, channel_name: Callable[[str], str | None]) -> str:
    """押されたメッセージの本文から、モーダルに置く質問の文を作る（09 §44.3）。空なら空文字。"""
    prefix = _FALLBACK_PREFIX.match(content)
    if prefix:
        content = content[prefix.end() :]
    lines = content.split("\n")
    while lines and (lines[0].startswith("> <@") or lines[0] == texts.AI_RESTARTED):
        lines.pop(0)
    while lines and lines[-1] in (texts.AI_PUBLIC_FOLLOW, texts.AI_PUBLIC_REPLY):
        lines.pop()
    text = "\n".join(lines)
    at = text.rfind(_SOURCES_HEAD)
    if at >= 0:
        # 後ろが出典の行だけのときに除く（本文の中の「出典：」は残す）
        rest = text[at + len(_SOURCES_HEAD) :].split("\n")
        if all(_SOURCE_LINE.match(r) or r == texts.CARD_TRUNCATED for r in rest if r):
            text = text[:at]
    text = _CHANNEL_REF.sub(lambda m: "#" + escape_text(channel_name(m.group(1)) or "チャンネル"), text).strip()
    if len(text) > QUESTION_MAX:
        text = "…" + text[-(QUESTION_MAX - 1) :]
    return text


@dataclass(frozen=True)
class AnswerView:
    reply: Reply
    hidden: bool  # Claude の本文を隠したか（§15.8）
    choices: list[str]  # ボタンにした選択肢


def _row_choices(conv_id: int, turn: int, choices: list[str]) -> tuple[Button, ...]:
    return tuple(Button(c, cv_custom_id(conv_id, turn, f"c{i}")) for i, c in enumerate(choices))


def _assemble(head: list[str], body: str, tail: list[str], citations: list[str]) -> str:
    return _assemble_counted(head, body, tail, citations)[0]


def _assemble_counted(head: list[str], body: str, tail: list[str], citations: list[str]) -> tuple[str, int]:
    """出典を後ろから落として 2000 字に収める。出典は最低 1 件残し、それでも超えれば本文を切る。

    残した出典の件数も返す（落とした出典のボタンを出さないため。09 §48.1）。
    """

    def build(body_text: str, cites: list[str], truncated: bool) -> str:
        parts = [*head, body_text]
        if cites:
            parts.append("\n出典：\n" + "\n".join(cites) + (f"\n{texts.CARD_TRUNCATED}" if truncated else ""))
        parts.extend(tail)
        return "\n".join(p for p in parts if p)

    cites = list(citations)
    text = build(body, cites, False)
    while len(text) > MESSAGE_LIMIT and len(cites) > 1:
        cites.pop()
        text = build(body, cites, True)
    truncated = len(cites) < len(citations)
    while len(text) > MESSAGE_LIMIT and body:
        over = len(text) - MESSAGE_LIMIT
        body = body[: max(0, len(body) - over - 1)] + "…"
        text = build(body, cites, truncated)
        if len(body) <= 1:
            break
    return text[:MESSAGE_LIMIT], len(cites)


def answer_view(
    settings: Settings,
    final: FinalAnswer,
    *,
    conv_id: int,
    turn: int,
    this_request: Mapping[int, Delivered],
    conversation: Mapping[int, Delivered],
    public: bool,
    restarted: bool = False,
    quote: str | None = None,
    judged: Judged | None = None,
    step_count: int = 0,
    links: Sequence[str] = (),
    recruit: str = "",
) -> AnswerView:
    """judged は保存に使った判定（§16.6 の正本）。None なら 2c の判定（手順の上限なし）を行う。

    step_count は、この返答を足す前の表示した手順の数（「手順 N」の N を決める）。
    links はリンクを付けるチャンネルの ID（リンクを付けない返答では使わない。§43.6）。
    recruit は募集先の行（recruit_line。§44.2）。
    """

    def b(act: str, label: str, style: str = "secondary") -> Button:
        return Button(label, cv_custom_id(conv_id, turn, act), style)  # type: ignore[arg-type]

    head: list[str] = []
    if quote:
        head.append(quote)
    if restarted:
        head.append(texts.AI_RESTARTED)
    if recruit:
        head.append(recruit)
    # 聞き返しと端末の問いでは［返事を書く］にする（09 §44.3）
    asking = final.kind in ("clarify", "ask_device")
    tail = [texts.AI_PUBLIC_REPLY if asking else texts.AI_PUBLIC_FOLLOW] if public else []
    kw = Button(texts.BTN_KEYWORD, KW_ID)
    input_b = b("reply", texts.BTN_REPLY, "primary") if asking else b("input", texts.BTN_INPUT, "primary")
    support = b("support", texts.BTN_SUPPORT)
    reset = b("reset", texts.BTN_RESET)
    if judged is None:
        judged = judge(final, this_request, conversation)
    verified, choices = judged.verified, judged.choices

    if judged.case == "over_limit":
        rows: tuple[tuple[Button, ...], ...] = ((support, input_b, kw, reset),)
        return AnswerView(Reply(_assemble(head, texts.STEP_LIMIT, tail, []), rows), hidden=False, choices=[])
    if judged.case == "step_hidden":
        body = f"{texts.STEP_NOT_FOUND}\n{settings.support.contact_text}"
        rows = ((input_b, kw, support, reset),)
        return AnswerView(Reply(_assemble(head, body, tail, []), rows), hidden=True, choices=[])
    if judged.hidden:
        body = f"{texts.SEARCH_NOT_FOUND}\n{settings.support.contact_text}"
        rows = ((input_b, kw, support, reset),)
        return AnswerView(Reply(_assemble(head, body, tail, []), rows), hidden=True, choices=[])

    body = _cut(final.text.strip(), TEXT_MAX)
    built: list[tuple[Button, ...]] = []
    link_tail = [texts.CHANNEL_LINKS.format(links=" ".join(f"<#{c}>" for c in links))] if links else []
    if judged.case == "ask_device":
        built.append(tuple(b(a, DEVICE_LABELS[a], "primary") for a in judged.device_acts))
        built.append((input_b, kw, support, reset))
        # 本文が空でも空のメッセージを送らない（コード監査① P3-3）
        return AnswerView(
            Reply(_assemble(head, body or texts.DEVICE_ASK, tail, []), tuple(built)), hidden=False, choices=[]
        )
    if judged.case == "step":
        n = step_count + 1
        head.append(texts.STEP_HEAD.format(n=n))
        if n == settings.support.max_steps:
            tail.insert(0, texts.STEP_LAST)
        tail = [*link_tail, *tail]
        if choices:
            built.append(_row_choices(conv_id, turn, choices))
        built.append((b("done", texts.BTN_DONE, "primary"), b("stuck", texts.BTN_STUCK), support))
        built.append((input_b, kw, reset))
        lines = [citation_line(d) for d in verified]
        return AnswerView(Reply(_assemble(head, body, tail, lines), tuple(built)), hidden=False, choices=choices)
    if judged.linkable:
        tail = [*link_tail, *tail]
    if judged.case == "general":
        head.append(texts.GENERAL_HEAD)
    if choices:
        built.append(_row_choices(conv_id, turn, choices))
    pairs = merge_pairs(judged.pairs)
    lines = [citation_line(d) for _, d in pairs]
    if len(lines) > 1:
        lines = [f"{n}. {line.removeprefix('・')}" for n, line in enumerate(lines, start=1)]
    text, shown = _assemble_counted(head, body, tail, lines)
    if shown:
        built.append(_full_text_buttons(pairs, shown))
    if verified or judged.case == "general":
        built.append((b("solved", texts.BTN_SOLVED), b("more", texts.BTN_MORE), input_b, kw, support))
        built.append((reset,))
    else:
        built.append((input_b, kw, support, reset))
    return AnswerView(Reply(text, tuple(built)), hidden=False, choices=choices)


# 2d の返答（09 §16.7・§16.8）


def done_reply(conv_id: int, turn: int) -> Reply:
    """［できた］の解決の確認。Claude を呼ばず、保存しない（D-22）。"""
    return Reply(
        texts.STEP_DONE_ASK,
        (
            (
                Button(texts.BTN_SOLVED, cv_custom_id(conv_id, turn, "solved"), "primary"),
                Button(texts.BTN_NEXT, cv_custom_id(conv_id, turn, "next")),
                Button(texts.BTN_SUPPORT, cv_custom_id(conv_id, turn, "support")),
            ),
        ),
    )


def step_limit_reply(conv_id: int, turn: int) -> Reply:
    """上限での［まだ分からない］［次の手順へ］（Claude を呼ばない。D-24）。ボタンは §16.6 の 1 と同じ。"""
    return Reply(
        texts.STEP_LIMIT,
        (
            (
                Button(texts.BTN_SUPPORT, cv_custom_id(conv_id, turn, "support")),
                Button(texts.BTN_INPUT, cv_custom_id(conv_id, turn, "input"), "primary"),
                Button(texts.BTN_KEYWORD, KW_ID),
                Button(texts.BTN_RESET, cv_custom_id(conv_id, turn, "reset")),
            ),
        ),
    )


def fallback_reply(base: Reply, hit: Hit) -> Reply:
    """AI が使えないとき、直前の手順の節の本文を元の表示に足す（§16.8、D-23）。"""
    label = citation_line(Delivered(hit.doc_id, hit.title, hit.heading_path, hit.discord_url))
    body = _cut(hit.body, FALLBACK_BODY_MAX)

    def build(text: str) -> str:
        return "\n".join([base.text, texts.STEP_FALLBACK, label, text])

    # 全体を 2000 字に収める（キーワード検索の全文と同じ関数。09 §16.8・§25.5。1500 字の先切りは上の _cut）
    body = manual_reply.fit_body(body, MESSAGE_LIMIT - len(build("")))
    text = build(body)
    return Reply(text[:MESSAGE_LIMIT], _kw_support())


# 障害などの表示（§15.8）


def _kw_support() -> tuple[tuple[Button, ...], ...]:
    return ((Button(texts.BTN_KEYWORD, KW_ID), Button(texts.BTN_SUPPORT, panel_custom_id("support"))),)


def down_reply(*, busy: bool = False) -> Reply:
    text = texts.AI_DOWN + ("\n" + texts.AI_BUSY if busy else "")
    return Reply(text, _kw_support())


def limit_reply(*, monthly: bool) -> Reply:
    return Reply(texts.AI_MONTHLY_LIMIT if monthly else texts.AI_DAILY_LIMIT, _kw_support())


def cooldown_reply() -> Reply:
    return Reply(texts.AI_COOLDOWN)


def busy_reply() -> Reply:
    return Reply(texts.AI_PROCESSING)


def empty_reply() -> Reply:
    return Reply(texts.AI_EMPTY)


def _continue_rows(conv: tuple[int, int] | None, *, keyword: bool) -> tuple[tuple[Button, ...], ...]:
    kw = Button(texts.BTN_KEYWORD, KW_ID)
    if conv is None:
        return ((kw,),)
    conv_id, turn = conv
    row = [Button(texts.BTN_INPUT, cv_custom_id(conv_id, turn, "input"), "primary")]
    row.append(kw if keyword else Button(texts.BTN_RESET, cv_custom_id(conv_id, turn, "reset")))
    return (tuple(row),)


def refusal_reply(conv: tuple[int, int] | None) -> Reply:
    return Reply(texts.AI_REFUSAL, _continue_rows(conv, keyword=False))


def failed_reply(conv: tuple[int, int] | None) -> Reply:
    return Reply(texts.AI_FAILED, _continue_rows(conv, keyword=True))


def internal_reply() -> Reply:
    return Reply(texts.AI_INTERNAL, ((Button(texts.BTN_KEYWORD, KW_ID),),))


def unavailable_reply() -> Reply:
    return Reply(texts.AI_UNAVAILABLE, ((Button(texts.BTN_KEYWORD, KW_ID),),))


def ended_reply() -> Reply:
    return Reply(texts.CONV_ENDED, ((Button(texts.BTN_ASK, panel_custom_id("ask"), "primary"),),))


def not_yours_reply(owner_id: str) -> Reply:
    return Reply(
        texts.CONV_NOT_YOURS.format(owner=owner_id), ((Button(texts.BTN_ASK, panel_custom_id("ask"), "primary"),),)
    )


def stale_reply() -> Reply:
    return Reply(texts.CONV_STALE)


def reply_stale_reply(utterance: str) -> Reply:
    """古い質問への返事。書いた文が消えないように添える（09 §44.3）。"""
    # 貼り直せるように、書いた文の改行は残す
    body = "\n".join(escape_text(line) for line in utterance.splitlines())
    return Reply(f"{texts.REPLY_STALE}\n{body}"[:MESSAGE_LIMIT])


def solved_reply() -> Reply:
    return Reply(texts.CONV_SOLVED)


# 3b：提案がある返答（09 §18.6）


def with_open_confirm(reply: Reply, proposal_id: int) -> Reply:
    """返答の先頭の行に［確認画面を開く］を置く（出典があるときも最大 5 行。09 §48.2）。"""
    button = Button(texts.BTN_OPEN_CONFIRM, f"sb1:pr:{proposal_id}:open", "success")
    return replace(reply, rows=((button,), *reply.rows))
