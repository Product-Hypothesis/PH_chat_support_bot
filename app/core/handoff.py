"""運営への引き継ぎの最小版（［運営に相談］。仕様 09 §27、CH-019）。

［運営に相談］→ モーダル → 本人のみの確認カード → ［この内容で送る］→ 引き継ぎ先チャンネルへ投稿。
Discord への投稿と照合は窓口 HandoffGateway を通す（本物は discord_adapter）。
段階 5c（09 §34、CH-029）：記録ありの下書きは保存の前に Claude の要約を作り、カードと投稿に出す（要約の関数は
AiService.summarize_handoff を外から受け取る）。要約がある下書きの［修正する］は 2 欄のモーダル（sb1:hoe）。
届け先が開いている（@everyone が見られる・確かめられない）ときは、入口・［修正する］・送信の画面・送信で止める
（09 §50.2。判定と運営への知らせの関数は外から受け取る）。
下書きは proposals の kind='support'、送った記録は support_requests（受付番号は support_requests.id）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from app.ai.prompts import DEVICE_NAMES
from app.clock import Clock
from app.core import action_log, cards, conversation, proposals, texts
from app.core.cards import Card, Divider, Row, Text
from app.core.guide import Button, Reply, with_menu
from app.core.handoff_summary import SUMMARY_MAX, SummaryResult, clean_summary
from app.core.proposals import Proposal
from app.core.recruit import DefiniteError, UncertainError, _parts
from app.core.utf16 import cut_utf16
from app.settings import Settings
from app.store.db import Database

log = logging.getLogger(__name__)

HANDOFF_INTERVAL = 600  # 同じ人が続けて送れない秒数（§27 の決めたこと 2）
TEXT_MAX = 1000  # 困っていることの上限（モーダルの入力欄。§27.2）
STEPS_MAX = 8  # 付ける手順の数（新しい方から。§27.3）
STEP_CHARS = 120  # 手順 1 件の字数
MESSAGE_LIMIT = 2000  # 投稿の本文・カードの文の上限（§27.4・§27.8）
FIND_BEFORE = 60  # 照合で読み始める時刻（送った時刻の何秒前から。§27.7）
FIND_LIMIT = 200  # 照合で読む件数の上限

# custom_id（§27.2・§27.4。正規表現の正本はここ）
HOM_PREFIX = "sb1:hom:"
HOM_TEMPLATE = r"sb1:hom:(?P<conv>[0-9]{1,18})"
HOM_TEXT_ID = "sb1:hom:text"
HO_TEMPLATE = r"sb1:ho:(?P<draft>[0-9]{1,18}):(?P<op>send|edit|cancel)"
# 要約の欄がある下書きの修正のモーダル（§34.6。中の部品は HOM_TEXT_ID と HOE_SUMMARY_ID）
HOE_PREFIX = "sb1:hoe:"
HOE_TEMPLATE = r"sb1:hoe:(?P<draft>[0-9]{1,18})"
HOE_SUMMARY_ID = "sb1:hoe:summary"
OPS = ("send", "edit", "cancel")

ACTION = "support_handoff"  # action_log の action


def modal_custom_id(conv_id: int) -> str:
    cid = f"{HOM_PREFIX}{conv_id}"
    if not re.fullmatch(HOM_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない相談 ID：{conv_id!r}")
    return cid


def hoe_custom_id(draft_id: int) -> str:
    cid = f"{HOE_PREFIX}{draft_id}"
    if not re.fullmatch(HOE_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない下書き ID：{draft_id!r}")
    return cid


def ho_custom_id(draft_id: int, op: str) -> str:
    cid = f"sb1:ho:{draft_id}:{op}"
    if not re.fullmatch(HO_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない下書きの操作：{draft_id!r} {op!r}")
    return cid


def marker_matches(content: str, n: int) -> bool:
    """本文の 1 行目に「受付番号 #N」があるか（N の後ろが数字でない。§27.7）。"""
    first = content.split("\n", 1)[0]
    return re.search(rf"受付番号 #{n}(?![0-9])", first) is not None


@dataclass(frozen=True)
class ModalSpec:
    """開くモーダル（§27.2）。summary が None でなければ要約の欄を足した 2 欄（§34.6。値はその既定値）。"""

    custom_id: str
    default: str
    summary: str | None = None
    ai_notice: bool = False  # 送信で要約のため Claude に送りうることを、入力欄の説明で知らせる（§50.4）


# summary_state（§34.4）：none＝作ろうとしなかった／failed＝作れなかった／ai＝Claude が作った／edited＝本人が直した
SUMMARY_STATES = ("none", "failed", "ai", "edited")


@dataclass(frozen=True)
class Draft:
    """下書きの中身（payload_json。書くのは版 2〔§34.4〕、読むのは版 1〔§27.3〕と版 2）。

    カードと投稿は同じ写しから作る。
    """

    text: str
    conversation_id: int | None
    place_channel_id: str
    device: str
    steps: tuple[str, ...]
    summary: str = ""
    summary_state: str = "none"

    @property
    def has_summary_field(self) -> bool:
        """要約の欄がある下書きか（［修正する］を 2 欄のモーダルにする。§34.4）。"""
        return self.summary_state in ("ai", "edited")

    def to_payload(self) -> dict[str, Any]:
        return {
            "v": 2,
            "text": self.text,
            "conversation_id": self.conversation_id,
            "place_channel_id": self.place_channel_id,
            "device": self.device,
            "steps": list(self.steps),
            "summary": self.summary,
            "summary_state": self.summary_state,
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> Draft | None:
        text = data.get("text")
        conv = data.get("conversation_id")
        place = data.get("place_channel_id")
        device = data.get("device")
        steps = data.get("steps")
        version = data.get("v")
        if type(version) is not int or version not in (1, 2):  # bool・浮動小数を通さない（コード監査①P3-1）
            return None
        if not isinstance(text, str) or not isinstance(place, str):
            return None
        if conv is not None and (not isinstance(conv, int) or isinstance(conv, bool)):
            return None
        if not isinstance(device, str) or not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
            return None
        if version == 1:
            # 版 1 は要約の欄があっても読まない（§34.4）
            return cls(text, conv, place, device, tuple(steps))
        summary = data.get("summary")
        state = data.get("summary_state")
        if not isinstance(summary, str) or len(summary) > SUMMARY_MAX or state not in SUMMARY_STATES:
            return None
        return cls(text, conv, place, device, tuple(steps), summary, str(state))


@dataclass(frozen=True)
class Result:
    """ボタンの返答。new_message なら押されたカードを書き換えず新しい本人のみのメッセージで出す。"""

    reply: Reply | Card
    new_message: bool = False


class HandoffGateway(Protocol):
    async def post(self, content: str, nonce: str, user_id: str, role_ids: Sequence[str]) -> str:
        """引き継ぎ先に投稿し、投稿の ID を返す。確かな失敗は DefiniteError、分からない失敗は UncertainError。"""
        ...

    async def find(self, n: int, after: int) -> str | None:
        """after（UNIX 秒）より後の Bot 自身の投稿から受付番号 N の投稿を探す（§27.7）。読めなければ例外。"""
        ...

    async def notify_admin(self, text: str) -> None: ...


# 部品の組み立て


def parse_submit(components: object) -> str | None:
    """モーダルの送信の文。壊れた送信（欄が無い・2 つある・型違い・上限超え）なら None（§27.3 の 1）。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    mine = [p for p in found if p.get("custom_id") == HOM_TEXT_ID]
    if len(mine) != 1:
        return None
    raw = mine[0].get("value")
    if raw is None:
        return ""
    if not isinstance(raw, str) or len(raw) > TEXT_MAX:
        return None
    return raw


def parse_edit_submit(components: object) -> tuple[str, str] | None:
    """修正のモーダル（§34.6）の送信の文と要約。壊れた送信なら None。要約の値が無いなら空として読む。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    text = parse_submit(components)
    mine = [p for p in found if p.get("custom_id") == HOE_SUMMARY_ID]
    if text is None or len(mine) != 1:
        return None
    raw = mine[0].get("value")
    if raw is None:
        return text, ""
    if not isinstance(raw, str) or len(raw) > SUMMARY_MAX:
        return None
    return text, raw


def clean_step(step: str) -> str:
    """手順を 1 行にし、STEP_CHARS で切る。"""
    one = " ".join(step.split())
    return one if len(one) <= STEP_CHARS else one[: STEP_CHARS - 1] + "…"


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.split("\n"))


def _summary_lines(draft: Draft, summary: str, *, card: bool) -> list[str]:
    """要約の欄（§34.5）。カードは作れなかったときの 1 行も出す。投稿の見出しは ai と edited で分ける。"""
    if summary:
        if card:
            label = texts.HO_LABEL_SUMMARY_CARD
        elif draft.summary_state == "edited":
            label = texts.HO_LABEL_SUMMARY_POST_EDITED
        else:
            label = texts.HO_LABEL_SUMMARY_POST
        return [label, _quote(summary)]
    if card and draft.summary_state == "failed":
        return [texts.HO_SUMMARY_FAILED]
    return []


def _details(
    draft: Draft, steps: tuple[str, ...], text: str, summary: str, *, steps_label: str, place: bool, card: bool
) -> list[str]:
    lines = _summary_lines(draft, summary, card=card)
    lines += [texts.HO_LABEL_TEXT, _quote(text)]
    if draft.device:
        lines.append(texts.HO_LABEL_DEVICE.format(name=DEVICE_NAMES.get(draft.device, draft.device)))
    if steps:
        lines.append(steps_label)
        lines += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    if place:
        lines.append(texts.HO_LABEL_PLACE.format(place=draft.place_channel_id))
    return lines


Make = Callable[[tuple[str, ...], str, str], str]
Parts = tuple[tuple[str, ...], str, str]  # 手順・困っていること・要約
FIT_N = 999_999_999  # 保存のときの切り詰めで使う受付番号（まだ決まっていないので桁の多い値で見積もる）


def _fit_parts(make: Make, steps: tuple[str, ...], text: str, summary: str, limit: int) -> Parts:
    """limit を超えたら古い手順から外し、次に要約の末尾を「…」で切り（1 字以下しか残らなければ外し）、
    それでも超えたら困っていることの末尾を「…」で切る（§27.8・§34.5）。字数は組み立てた文で測る。"""
    while len(make(steps, text, summary)) > limit and steps:
        steps = steps[1:]
    over = len(make(steps, text, summary)) - limit
    if over > 0 and summary:
        keep = len(summary) - over - 1
        summary = summary[:keep] + "…" if keep > 1 else ""
    over = len(make(steps, text, summary)) - limit
    if over > 0:
        text = text[: max(0, len(text) - over - 1)] + "…"
    return steps, text, summary


def _fit(make: Make, steps: tuple[str, ...], text: str, summary: str, limit: int) -> str:
    return make(*_fit_parts(make, steps, text, summary, limit))


def _post_make(draft: Draft, n: int, user_id: str, role_ids: Sequence[str]) -> Make:
    def make(steps: tuple[str, ...], text: str, summary: str) -> str:
        lines = [
            texts.HO_POST_HEAD.format(n=n),
            texts.HO_POST_FROM.format(user=user_id, place=draft.place_channel_id),
        ]
        if role_ids:
            lines.append(" ".join(f"<@&{r}>" for r in role_ids))
        lines += _details(draft, steps, text, summary, steps_label=texts.HO_LABEL_STEPS_POST, place=False, card=False)
        if draft.conversation_id is not None:
            lines.append(texts.HO_POST_CONV.format(id=draft.conversation_id))
        return "\n".join(lines)

    return make


def post_body(draft: Draft, n: int, user_id: str, role_ids: Sequence[str]) -> str:
    """引き継ぎ先に投稿する本文（§27.8・§34.5）。1 行目に受付番号。メンションの行・相談 ID の行は切らない。

    下書きは保存のときに fit_draft で切り詰めてあるので、通常はここでは外さない（設定が変わったときの守り）。
    """
    return _fit(_post_make(draft, n, user_id, role_ids), draft.steps, draft.text, draft.summary, MESSAGE_LIMIT)


def _card_make(draft: Draft) -> Make:
    def make(steps: tuple[str, ...], text: str, summary: str) -> str:
        lines = _details(draft, steps, text, summary, steps_label=texts.HO_LABEL_STEPS_CARD, place=True, card=True)
        return "\n".join(lines)

    return make


def _card_limit(expires_at: int) -> int:
    return MESSAGE_LIMIT - len(texts.HO_CONFIRM_HEAD) - len(texts.HO_EXPIRES.format(at=expires_at))


def fit_draft(draft: Draft, user_id: str, role_ids: Sequence[str], expires_at: int) -> Draft:
    """カードと投稿の両方に収まるよう、保存の前に 1 回だけ切り詰める（§27.4・§34.5。カードで見せた手順・要約・文
    だけを送る。カードと投稿が別々の枠で切り詰めて、見せていない手順を送りえた）。"""
    steps, text, summary = _fit_parts(
        _card_make(draft), draft.steps, draft.text, draft.summary, _card_limit(expires_at)
    )
    fitted = replace(draft, steps=steps, text=text, summary=summary)
    steps, text, summary = _fit_parts(_post_make(fitted, FIT_N, user_id, role_ids), steps, text, summary, MESSAGE_LIMIT)
    return replace(fitted, steps=steps, text=text, summary=summary)


def confirm_card(draft: Draft, draft_id: int, expires_at: int) -> Card:
    """確認カード（§27.4・§34.5）。文の合計は MESSAGE_LIMIT まで。"""
    head = texts.HO_CONFIRM_HEAD
    expires = texts.HO_EXPIRES.format(at=expires_at)
    details = _fit(_card_make(draft), draft.steps, draft.text, draft.summary, _card_limit(expires_at))
    buttons = (
        Button(texts.HO_BTN_SEND, ho_custom_id(draft_id, "send"), "success"),
        Button(texts.BTN_EDIT, ho_custom_id(draft_id, "edit")),
        Button(texts.BTN_CANCEL, ho_custom_id(draft_id, "cancel")),
    )
    return Card("green", (Text(head), Divider(), Text(details), Divider(), Text(expires), Row(buttons)))


def _card(text: str, accent: cards.Accent = "grey") -> Card:
    """カードを書き換える状態の文・結果。［案内に戻る］を付ける（§27.1）。"""
    return cards.of_reply(with_menu(Reply(text)), accent)


def _recent(conn: sqlite3.Connection, user_id: str, now: int) -> tuple[int, int] | None:
    """連投の歯止めに当たる送信（受付番号・送った時刻）。sending・sent で HANDOFF_INTERVAL 秒以内（§27.6 の 1）。"""
    r = conn.execute(
        "SELECT id, created_at FROM support_requests WHERE user_id = ? AND status IN ('sending', 'sent')"
        " AND created_at > ? ORDER BY created_at DESC, id DESC LIMIT 1",
        (user_id, now - HANDOFF_INTERVAL),
    ).fetchone()
    return (int(r[0]), int(r[1])) if r is not None else None


def _reason(e: DefiniteError) -> str:
    if e.status == 404:
        return texts.HO_REASON_NO_CHANNEL
    if e.status == 403:
        return texts.HO_REASON_FORBIDDEN
    return texts.HO_REASON_HTTP.format(status=e.status)


# 要約の関数（§34.2。本物は AiService.summarize_handoff）：利用者 ID・本人の相談の行・困っていること・手順
Summarize = Callable[[str, conversation.Conversation, str, tuple[str, ...]], Awaitable[SummaryResult]]


class HandoffService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        clock: Clock,
        *,
        summarize: Summarize | None = None,
        summarize_enabled: Callable[[], bool] | None = None,
        is_open: Callable[[], bool] | None = None,
        notify_blocked: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.summarize = summarize
        self.summarize_enabled = summarize_enabled  # 無ければ、要約の関数があれば呼びうるとする
        self.is_open = is_open  # 届け先が開いているか（§50.2）。無ければ開いていないとする
        self.notify_blocked = notify_blocked  # 止めたことの運営への知らせ。待たずに戻る関数
        self._blocked_noticed = False
        # 送っている途中の下書き（起動時の照合が同じプロセスの送信を失敗にしないため。コード監査①P2-1）
        self.inflight: set[int] = set()

    def _now(self) -> int:
        return int(self.clock.now())

    def _contact(self) -> str:
        return self.settings.support.contact_text

    def _interval_text(self, recent: tuple[int, int]) -> str:
        n, at = recent
        return texts.HO_INTERVAL.format(n=n, at=at + HANDOFF_INTERVAL, contact=self._contact())

    def _role_ids(self) -> list[str]:
        return list(self.settings.admin_role_ids) if self.settings.support.mention_admin_role else []

    # 届け先の確かめ（§50.2）

    def _blocked(self) -> Reply | None:
        """届け先が開いていれば本人に見せる返事。運営への知らせは、開いていないと確かめられるまで 1 回だけ。"""
        if self.is_open is None:
            return None
        try:
            opened = self.is_open()
        except Exception as e:  # 確かめられないときは止める側
            log.warning(
                f"引き継ぎ先を見られる人を確かめられません：{type(e).__name__}",
                extra={"kind": "handoff_visibility_failed"},
            )
            opened = True
        if not opened:
            self._blocked_noticed = False
            return None
        if not self._blocked_noticed:
            self._blocked_noticed = True  # 送る前に、await を挟まずに付ける
            if self.notify_blocked is not None:
                try:
                    self.notify_blocked()
                except Exception as e:
                    log.warning(
                        f"運営に知らせられませんでした：{type(e).__name__}: {e}", extra={"kind": "admin_notice_failed"}
                    )
        return with_menu(Reply(texts.HO_BLOCKED.format(contact=self._contact())))

    def _sends_to_ai(self) -> bool:
        """記録ありの下書きの送信で、Claude を呼びうるか（§50.4）。"""
        if self.summarize is None:
            return False
        return self.summarize_enabled is None or self.summarize_enabled()

    # 入口（§27.1）

    async def entry(self, user_id: str, conv_id: int | None) -> ModalSpec | Reply:
        """［運営に相談］。conv_id は相談のボタンから押されたときの相談 ID。"""
        blocked = self._blocked()
        if blocked is not None:
            return blocked
        now = self._now()
        recent = await self.db.read(lambda c: _recent(c, user_id, now))
        if recent is not None:
            return with_menu(Reply(self._interval_text(recent)))
        conv = await self._own_conversation(user_id, conv_id)
        if conv is None:
            return ModalSpec(modal_custom_id(0), "")
        return ModalSpec(modal_custom_id(conv.id), conv.context.last_typed[:TEXT_MAX], ai_notice=self._sends_to_ai())

    async def _own_conversation(self, user_id: str, conv_id: int | None) -> conversation.Conversation | None:
        """本人の相談の行（状態・期限は問わない。§27 の決めたこと 5）。他の人・無いなら None。"""
        if not conv_id:
            return None
        conv = await self.db.read(lambda c: conversation.get(c, conv_id))
        if conv is None or conv.user_id != user_id:
            return None
        return conv

    # モーダルの送信（§27.3）

    async def precheck(self, user_id: str, text: str | None) -> Reply | None:
        """一次応答の前の判定 1〜3 と届け先の確かめ（§50.2）。通れば None。"""
        if text is None:
            return with_menu(Reply(texts.HO_STALE))
        if not text.strip():
            return with_menu(Reply(texts.HO_EMPTY))
        blocked = self._blocked()
        if blocked is not None:
            return blocked
        now = self._now()
        recent = await self.db.read(lambda c: _recent(c, user_id, now))
        if recent is not None:
            return with_menu(Reply(self._interval_text(recent)))
        return None

    async def save(self, user_id: str, channel_id: str, conv_id: int | None, text: str) -> Card:
        """判定 4：下書きを保存して確認カードを返す。同じ人の古い下書きは取り消す。"""
        conv = await self._own_conversation(user_id, conv_id)
        if conv is None:
            draft = Draft(text.strip(), None, channel_id, "", ())
        else:
            steps = tuple(s for s in (clean_step(x) for x in conv.context.steps[-STEPS_MAX:]) if s)
            summary = await self._summary(user_id, conv, text.strip(), steps)
            state = "ai" if summary.text else ("failed" if summary.attempted else "none")
            draft = Draft(text.strip(), conv.id, conv.channel_id, conv.context.device, steps, summary.text, state)
        return await self._store(user_id, draft)

    async def _summary(
        self, user_id: str, conv: conversation.Conversation, text: str, steps: tuple[str, ...]
    ) -> SummaryResult:
        """要約を作る（§34.2）。関数が無ければ作ろうとしない。想定外の例外は作れなかったとして続ける（D-09）。"""
        if self.summarize is None:
            return SummaryResult("", attempted=False)
        try:
            return await self.summarize(user_id, conv, text, steps)
        except Exception as e:
            log.warning(
                f"引き継ぎの要約を作れませんでした：{type(e).__name__}: {e}", extra={"kind": "handoff_summary_failed"}
            )
            return SummaryResult("", attempted=True)

    async def _store(self, user_id: str, draft: Draft, *, source: int | None = None) -> Card:
        """切り詰めて保存し、確認カードを返す。同じ人の古い pending の下書きは取り消す（§27.3 の 4）。

        元の相談か下書き（source）が、読んだ後に本人のものでなくなっていれば、中身を書き戻さない（記録の消去。§47.5）。
        """
        now = self._now()
        ttl = int(self.settings.ai.proposal_ttl)
        draft = fit_draft(draft, user_id, self._role_ids(), now + ttl)

        def tx(c: sqlite3.Connection) -> int | None:
            for table, row_id in (("conversations", draft.conversation_id), ("proposals", source)):
                owner = c.execute(f"SELECT user_id FROM {table} WHERE id = ?", (row_id,)).fetchone()
                if owner is not None and owner[0] != user_id:
                    return None
            proposals.cancel_pending_of_user(c, user_id, proposals.SUPPORT)
            # 外部キーは同じトランザクションの中で引き直す。修正（§34.6）は元の下書きの写しを使うので、保存期間で
            # 相談の行が消えていると古い ID が残る。payload の写しはそのまま残す
            conv_ref = None
            if draft.conversation_id is not None:
                row = c.execute("SELECT id FROM conversations WHERE id = ?", (draft.conversation_id,)).fetchone()
                conv_ref = int(row[0]) if row is not None else None
            return proposals.insert(
                c, user_id, proposals.SUPPORT, draft.to_payload(), now, ttl, conversation_id=conv_ref
            )

        draft_id = await self.db.write(tx)
        if draft_id is None:
            return _card(texts.HO_GONE)
        return confirm_card(draft, draft_id, now + ttl)

    # 確認カードのボタン（§27.5）

    async def _load(self, user_id: str, draft_id: int) -> tuple[Proposal, Draft] | Result:
        p = await self.db.read(lambda c: proposals.get(c, draft_id))
        draft = Draft.from_payload(p.payload) if p is not None and p.kind == proposals.SUPPORT else None
        if p is None or draft is None:
            return Result(_card(texts.HO_GONE))
        if p.user_id != user_id:
            return Result(with_menu(Reply(texts.HO_NOT_YOURS.format(user=p.user_id))), new_message=True)
        return p, draft

    async def _state(self, p: Proposal) -> Result | None:
        """pending で期限内なら None。それ以外は状態の文。"""
        now = self._now()
        if p.status == "pending":
            if p.expires_at > now:
                return None
            await self.db.write(lambda c: proposals.expire(c, p.id, now))
            return Result(_card(texts.HO_EXPIRED))
        result = p.result or {}
        if p.status == "done":
            return Result(_card(texts.HO_DONE.format(n=result.get("request_id", "?")), "green"))
        if p.status == "executing":
            # カードは先の送信の結果で書き換わるので、ここでは書き換えない（コード監査①P3-1）
            return Result(with_menu(Reply(texts.HO_SENDING)), new_message=True)
        if p.status == "failed":
            text = result.get("text")
            return Result(_card(text if isinstance(text, str) and text else texts.HO_GONE))
        if p.status == "cancelled":
            return Result(_card(texts.HO_CANCELLED))
        return Result(_card(texts.HO_EXPIRED))

    async def _live(self, user_id: str, draft_id: int) -> tuple[Proposal, Draft] | Result:
        got = await self._load(user_id, draft_id)
        if isinstance(got, Result):
            return got
        state = await self._state(got[0])
        return state if state is not None else got

    async def edit_spec(self, user_id: str, draft_id: int) -> ModalSpec | Result:
        """［修正する］：下書きは取り消さず、値の入ったモーダルを開く。"""
        got = await self._live(user_id, draft_id)
        if isinstance(got, Result):
            return got
        _, draft = got
        blocked = self._blocked()
        if blocked is not None:
            # 書き直した後で止めないため、開く前に止める。カードは変えない（§50.2）
            return Result(blocked, new_message=True)
        if draft.has_summary_field:
            # 要約の欄がある下書きは 2 欄（§34.6）
            return ModalSpec(hoe_custom_id(draft_id), draft.text[:TEXT_MAX], draft.summary[:SUMMARY_MAX])
        # 送信すると要約を作り直しうる（§50.4）
        ai_notice = await self._own_conversation(user_id, draft.conversation_id) is not None and self._sends_to_ai()
        return ModalSpec(modal_custom_id(draft.conversation_id or 0), draft.text[:TEXT_MAX], ai_notice=ai_notice)

    async def save_edit(self, user_id: str, draft_id: int, text: str, summary: str) -> Card | Reply:
        """修正のモーダルの送信（§34.6 の 4〜6）。元の下書きの写しから新しい下書きを作る。Claude は呼ばない。

        元の下書きの状態は問わない（pending なら _store で取り消される。送った直後なら precheck の歯止めで止まる）。
        """
        p = await self.db.read(lambda c: proposals.get(c, draft_id))
        old = Draft.from_payload(p.payload) if p is not None and p.kind == proposals.SUPPORT else None
        if p is None or old is None or p.user_id != user_id:
            return with_menu(Reply(texts.HO_GONE))
        cleaned = clean_summary(summary)
        # 既定の値は UTF-16 の単位で切って出すので（09 §38.6）、触らずに送られた要約は元を同じく切った値になる
        shown = clean_summary(cut_utf16(old.summary, SUMMARY_MAX))
        state = old.summary_state if cleaned in (old.summary, shown) and old.has_summary_field else "edited"
        new = replace(old, text=text.strip(), summary=cleaned, summary_state=state)
        return await self._store(user_id, new, source=draft_id)

    async def cancel(self, user_id: str, draft_id: int) -> Result:
        got = await self._live(user_id, draft_id)
        if isinstance(got, Result):
            return got
        now = self._now()
        if await self.db.write(lambda c: proposals.cancel_own(c, draft_id, user_id, now, proposals.SUPPORT)):
            return Result(_card(texts.HO_STOPPED))
        return await self._state_again(user_id, draft_id)

    async def _state_again(self, user_id: str, draft_id: int) -> Result:
        got = await self._load(user_id, draft_id)
        if isinstance(got, Result):
            return got
        return await self._state(got[0]) or Result(_card(texts.HO_GONE))

    # 送る（§27.6）

    async def send(self, gw: HandoffGateway, user_id: str, draft_id: int) -> Result:
        got = await self._live(user_id, draft_id)
        if isinstance(got, Result):
            return got
        _, draft = got
        blocked = self._blocked()
        if blocked is not None:
            # 下書きとカードは残す（直した後に、同じカードから送れるように。§50.2）
            return Result(blocked, new_message=True)
        now = self._now()
        handoff = self.settings.support.handoff_channel_id
        role_ids = self._role_ids()

        def tx(c: sqlite3.Connection) -> tuple[str, Any]:
            if not proposals.start(c, draft_id, user_id, now):
                return "state", None
            recent = _recent(c, user_id, now)
            if recent is not None:
                text = self._interval_text(recent)
                proposals.finish(c, draft_id, "failed", {"reason": "interval", "request_id": recent[0], "text": text})
                action_log.write(
                    c,
                    at=now,
                    actor_id=user_id,
                    action=ACTION,
                    target_type="support_request",
                    target_id=None,
                    result="denied",
                    detail={"reason": "interval", "draft_id": draft_id},
                )
                return "interval", text
            # 相談の行が保存期間で消えていたら NULL（外部キーの違反にしない）
            cur = c.execute(
                "INSERT INTO support_requests (conversation_id, user_id, body, channel_id, message_id, status,"
                " created_at) VALUES ((SELECT id FROM conversations WHERE id = ?), ?, '', ?, NULL, 'sending', ?)",
                (draft.conversation_id, user_id, handoff, now),
            )
            n = cur.lastrowid
            assert n is not None
            body = post_body(draft, n, user_id, role_ids)
            c.execute("UPDATE support_requests SET body = ? WHERE id = ?", (body, n))
            proposals.set_result(c, draft_id, {"request_id": n})
            return "go", (n, body)

        if draft_id in self.inflight:
            # 同じカードの送信が同じプロセスで進んでいる。印は先の送信のもの（後の方が外さない）。
            # 確かめと足しの間に await を挟まない
            return Result(with_menu(Reply(texts.HO_SENDING)), new_message=True)
        self.inflight.add(draft_id)
        try:
            return await self._send_started(gw, user_id, draft_id, tx, now, role_ids)
        finally:
            self.inflight.discard(draft_id)

    async def _send_started(
        self,
        gw: HandoffGateway,
        user_id: str,
        draft_id: int,
        tx: Callable[[sqlite3.Connection], tuple[str, Any]],
        now: int,
        role_ids: list[str],
    ) -> Result:
        kind, value = await self.db.write(tx)
        if kind == "state":
            return await self._state_again(user_id, draft_id)
        if kind == "interval":
            return Result(_card(value))
        n, body = value
        try:
            message_id = await gw.post(body, f"sbho{n}", user_id, role_ids)
        except DefiniteError as e:
            log.warning(f"運営への相談 #{n} を送れませんでした：{e}", extra={"kind": "handoff_post_failed"})
            return await self._fail(gw, draft_id, n, user_id, _reason(e), unsure=False)
        except Exception as e:
            # 不確かな失敗（UncertainError）と、窓口の想定外の例外（コード監査①P2-2）は、照合してから決める。
            # 終了時の CancelledError は Exception でないので拾わない（executing のまま起動時の照合に任せる）
            kind_name = "handoff_post_uncertain" if isinstance(e, UncertainError) else "handoff_post_error"
            log.warning(f"運営への相談 #{n} の送信が不確かです：{type(e).__name__}: {e}", extra={"kind": kind_name})
            message_id = await self._find_quietly(gw, n, now)
            if message_id is None:
                return await self._fail(gw, draft_id, n, user_id, texts.HO_REASON_UNSURE, unsure=True)
        await self.db.write(lambda c: self._mark_sent(c, draft_id, n, message_id, user_id))
        body_text = texts.HO_SENT_HEAD + "\n" + texts.HO_SENT_BODY.format(n=n, contact=self._contact())
        return Result(_card(body_text, "green"))

    async def _find_quietly(self, gw: HandoffGateway, n: int, created_at: int) -> str | None:
        try:
            return await gw.find(n, created_at - FIND_BEFORE)
        except Exception as e:
            log.warning(
                f"運営への相談 #{n} の照合に失敗しました：{type(e).__name__}: {e}",
                extra={"kind": "handoff_find_failed"},
            )
            return None

    def _mark_sent(self, c: sqlite3.Connection, draft_id: int, n: int, message_id: str, user_id: str) -> bool:
        """executing → done と sending → sent。下書きが executing でなければ何もしない（取り合いに負けた）。"""
        if not proposals.finish(c, draft_id, "done", {"request_id": n, "message_id": message_id}):
            return False
        c.execute(
            "UPDATE support_requests SET status = 'sent', message_id = ? WHERE id = ? AND status = 'sending'",
            (message_id, n),
        )
        action_log.write(
            c,
            at=self._now(),
            actor_id=user_id,
            action=ACTION,
            target_type="support_request",
            target_id=str(n),
            result="ok",
            detail={"draft_id": draft_id, "message_id": message_id},
        )
        return True

    def _mark_failed(self, c: sqlite3.Connection, draft_id: int, n: int, user_id: str, result: dict[str, Any]) -> bool:
        """executing → failed と sending → failed。下書きが executing でなければ何もしない。"""
        if not proposals.finish(c, draft_id, "failed", result):
            return False
        c.execute("UPDATE support_requests SET status = 'failed' WHERE id = ? AND status = 'sending'", (n,))
        action_log.write(
            c,
            at=self._now(),
            actor_id=user_id,
            action=ACTION,
            target_type="support_request",
            target_id=str(n),
            result="failed",
            detail={"draft_id": draft_id, "reason": result.get("reason")},
        )
        return True

    async def _fail(
        self, gw: HandoffGateway, draft_id: int, n: int, user_id: str, reason: str, *, unsure: bool
    ) -> Result:
        contact = self._contact()
        text = (
            texts.HO_UNSURE.format(contact=contact)
            if unsure
            else texts.HO_FAILED.format(reason=reason, contact=contact)
        )
        result = {"request_id": n, "reason": reason, "text": text}
        await self.db.write(lambda c: self._mark_failed(c, draft_id, n, user_id, result))
        admin = texts.HO_ADMIN_UNSURE if unsure else texts.HO_ADMIN_FAILED
        await gw.notify_admin(admin.format(n=n, reason=reason))
        return Result(_card(text))

    # 起動時の照合（§27.7）

    async def resume_all(self, gw: HandoffGateway) -> None:
        """起動時に 1 回。同じプロセスで送っている途中の下書きは拾わない（コード監査①P2-1）。

        1 件の失敗で残りを止めない（CH-093）。
        """
        for p in await self.db.read(lambda c: proposals.list_executing(c, proposals.SUPPORT)):
            if p.id in self.inflight:
                continue
            try:
                await self._resume(gw, p)
            except Exception:
                log.exception(f"引き継ぎの下書き {p.id} の照合に失敗しました", extra={"kind": "handoff_resume_failed"})

    async def _resume(self, gw: HandoffGateway, p: Proposal) -> None:
        n = (p.result or {}).get("request_id")
        if not isinstance(n, int) or isinstance(n, bool):
            # 下書きを executing にしたトランザクションで request_id も書くので、通常は起きない
            log.warning(
                f"受付番号の無い引き継ぎの下書き {p.id} を失敗にします", extra={"kind": "handoff_resume_broken"}
            )
            if await self.db.write(lambda c: proposals.finish(c, p.id, "failed", {"reason": "no_request"})):
                await gw.notify_admin(texts.HO_ADMIN_NO_REQUEST.format(draft=p.id, user=p.user_id))
            return
        row = await self.db.read(
            lambda c: c.execute("SELECT created_at FROM support_requests WHERE id = ?", (n,)).fetchone()
        )
        created_at = int(row[0]) if row is not None else p.executed_at or p.created_at
        try:
            message_id = await gw.find(n, created_at - FIND_BEFORE)
        except Exception as e:
            # 次の起動でもう一度照合する
            log.warning(
                f"運営への相談 #{n} の照合に失敗しました：{type(e).__name__}: {e}",
                extra={"kind": "handoff_find_failed"},
            )
            return
        if message_id is not None:
            await self.db.write(lambda c: self._mark_sent(c, p.id, n, message_id, p.user_id))
            log.info(f"運営への相談 #{n} は送れていました", extra={"kind": "handoff_resumed"})
            return
        contact = self._contact()
        result = {"request_id": n, "reason": "resume_not_found", "text": texts.HO_UNSURE.format(contact=contact)}
        if await self.db.write(lambda c: self._mark_failed(c, p.id, n, p.user_id, result)):
            await gw.notify_admin(texts.HO_ADMIN_RESUME.format(n=n, user=p.user_id))
