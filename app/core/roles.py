"""運営・募集担当の判定（仕様 07 §3）。ロール ID の集合とサーバー所有者かどうかから決める。"""

from __future__ import annotations

from collections.abc import Iterable

from app.settings import Settings
from app.settings.models import Activity

# 記録を消した人の行に残す利用者 ID（09 §47.1）。数字でないので Discord の ID と重ならない
ERASED_USER = "erased"


def is_admin(settings: Settings, role_ids: Iterable[str], *, is_owner: bool) -> bool:
    if is_owner:
        return True
    return not set(settings.admin_role_ids).isdisjoint(role_ids)


def is_organizer_of_any(settings: Settings, role_ids: Iterable[str]) -> bool:
    roles = set(role_ids)
    return any(not roles.isdisjoint(a.organizer_role_ids) for a in settings.activities)


def can_create_events(settings: Settings, role_ids: Iterable[str], *, is_owner: bool) -> bool:
    roles = set(role_ids)
    return is_admin(settings, roles, is_owner=is_owner) or is_organizer_of_any(settings, roles)


def can_organize(settings: Settings, activity: Activity, role_ids: Iterable[str], *, is_owner: bool) -> bool:
    """その活動の予定を作れるか：運営か、その活動の募集担当（07 §3、09 §17.2）。"""
    roles = set(role_ids)
    return is_admin(settings, roles, is_owner=is_owner) or not roles.isdisjoint(activity.organizer_role_ids)


def can_manage(
    settings: Settings,
    activity_id: str,
    creator_id: str,
    user_id: str,
    role_ids: Iterable[str],
    *,
    is_owner: bool,
) -> bool:
    """予定の確定・締切変更・中止などができるか（04 §9、09 §28.2）。

    運営か、予定の作成者で今もその活動の募集担当である人。活動が設定から消えていれば運営だけ。
    """
    roles = set(role_ids)
    if is_admin(settings, roles, is_owner=is_owner):
        return True
    if creator_id != user_id:
        return False
    activity = next((a for a in settings.activities if a.id == activity_id), None)
    return activity is not None and not roles.isdisjoint(activity.organizer_role_ids)


def organizable_activities(settings: Settings, role_ids: Iterable[str], *, is_owner: bool) -> list[Activity]:
    roles = set(role_ids)
    return [a for a in settings.activities if can_organize(settings, a, roles, is_owner=is_owner)]
