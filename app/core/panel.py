"""案内パネルの設置の判断（仕様 09 §13.3）。Discord 操作は窓口（PanelGateway）越し。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from app.core import texts
from app.store.db import Database, kv_get, kv_set

log = logging.getLogger(__name__)

KEY_MESSAGE = "guide_panel_message_id"
KEY_CHANNEL = "guide_panel_channel_id"


class Fetched(Enum):
    BOT = "bot"  # 取得できた（Bot の投稿）
    NOT_BOT = "not_bot"  # 取得できたが作成者が Bot でない
    MISSING = "missing"  # 存在しないメッセージ（404 かつコード 10008）だけ


class GatewayError(Exception):
    """窓口の操作の失敗。文言は運営ログにそのまま出す（型と内容）。"""


class PanelGateway(Protocol):
    async def fetch(self, channel_id: str, message_id: str) -> Fetched:
        """失敗（MISSING 以外）は GatewayError。"""

    async def find_existing(self, channel_id: str) -> str | None:
        """直近 50 件から Bot の案内パネルを探す（新しいものを優先）。失敗は GatewayError。"""

    async def post(self, channel_id: str) -> str:
        """パネルを投稿してメッセージ ID を返す。失敗は GatewayError。"""

    async def edit(self, channel_id: str, message_id: str) -> None:
        """パネルを今の版に書き換える。失敗は GatewayError。"""

    async def notify_admin(self, text: str) -> None:
        """運営ログに知らせる。送れなくても例外を出さない。"""


@dataclass(frozen=True)
class PanelResult:
    action: str  # posted / adopted / edited / skipped
    message_id: str | None = None


async def _save(db: Database, channel_id: str, message_id: str, now: float) -> None:
    def tx(conn):
        kv_set(conn, KEY_MESSAGE, message_id, now)
        kv_set(conn, KEY_CHANNEL, channel_id, now)

    await db.write(tx)


async def _read(db: Database) -> tuple[str | None, str | None]:
    return await db.read(lambda c: (kv_get(c, KEY_MESSAGE), kv_get(c, KEY_CHANNEL)))


async def ensure_guide_panel(gw: PanelGateway, db: Database, guide_channel_id: str, now: float) -> PanelResult:
    message_id, channel_id = await _read(db)

    if message_id and channel_id == guide_channel_id:
        try:
            fetched = await gw.fetch(guide_channel_id, message_id)
        except GatewayError as e:
            await gw.notify_admin(texts.ADMIN_PANEL_FETCH_FAILED.format(reason=e))
            return PanelResult("skipped")
        if fetched is Fetched.NOT_BOT:
            await gw.notify_admin(texts.ADMIN_PANEL_NOT_BOT.format(message=message_id))
            return PanelResult("skipped")
        if fetched is Fetched.BOT:
            return await _edit(gw, guide_channel_id, message_id)
        # MISSING：下で探してから投稿し直す

    old = (channel_id, message_id) if message_id and channel_id and channel_id != guide_channel_id else None

    try:
        existing = await gw.find_existing(guide_channel_id)
    except GatewayError as e:
        await gw.notify_admin(texts.ADMIN_PANEL_HISTORY_FAILED.format(reason=e))
        return PanelResult("skipped")

    if existing is not None:
        result = await _edit(gw, guide_channel_id, existing)
        await _save_or_notify(gw, db, guide_channel_id, existing, now)
        await _notify_old(gw, old)
        return PanelResult("adopted", existing) if result.action == "edited" else result

    try:
        posted = await gw.post(guide_channel_id)
    except GatewayError as e:
        await gw.notify_admin(texts.ADMIN_PANEL_POST_FAILED.format(reason=e))
        return PanelResult("skipped")
    await _save_or_notify(gw, db, guide_channel_id, posted, now)
    await _notify_old(gw, old)
    return PanelResult("posted", posted)


async def _edit(gw: PanelGateway, channel_id: str, message_id: str) -> PanelResult:
    try:
        await gw.edit(channel_id, message_id)
    except GatewayError as e:
        await gw.notify_admin(texts.ADMIN_PANEL_EDIT_FAILED.format(reason=e))
        return PanelResult("skipped", message_id)
    return PanelResult("edited", message_id)


async def _save_or_notify(gw: PanelGateway, db: Database, channel_id: str, message_id: str, now: float) -> None:
    try:
        await _save(db, channel_id, message_id, now)
    except Exception as e:
        log.exception("案内パネルの記録を保存できませんでした", extra={"kind": "guide_panel_save_failed"})
        await gw.notify_admin(texts.ADMIN_PANEL_SAVE_FAILED.format(reason=f"{type(e).__name__}: {e}"))


async def _notify_old(gw: PanelGateway, old: tuple[str, str] | None) -> None:
    if old is not None:
        await gw.notify_admin(texts.ADMIN_PANEL_OLD_LEFT.format(channel=old[0], message=old[1]))
