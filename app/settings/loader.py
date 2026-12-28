"""設定ファイルの読込と検証（仕様 10 §1）。誤りは 1 つ目で止めず全部を集める。"""

from __future__ import annotations

import math
import re
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from app.core.templates import read_template
from app.settings.models import TARGET_ROLES_MAX, TEMPLATE_NAME, Settings


class _ValueReadError(yaml.constructor.ConstructorError):
    """YAML の値に直せない（10 §1 の 1。CH-061）。"""


_TAG = "tag:yaml.org,2002:"
_TAG_WORDS = {
    _TAG + "int": "整数として読めません",
    _TAG + "float": "数として読めません",
    _TAG + "bool": "true か false として読めません",
    _TAG + "timestamp": "日付・時刻として読めません",
}


def _int_too_many_digits(value: object) -> bool:
    """10 進数の桁が Python の整数と文字列の変換の上限を超えるか（10 §1 の定義）。"""
    limit = sys.get_int_max_str_digits()
    if not isinstance(value, str) or limit == 0:
        return False
    text = value.replace("_", "")
    if text[:1] in ("+", "-"):
        text = text[1:]
    if not text or text.startswith("0"):
        return False  # 0 で始まる値は 8・16・2 進数（変換に上限が掛からない）
    # 60 進数（1:30）は部分ごとに変換する。int() と同じく前後の空白を除き、全角などの 10 進の数字も数える
    parts = [p.strip() for p in text.split(":")]
    if not all(p and p.isdecimal() for p in parts):
        return False
    return any(len(p) > limit for p in parts)


def _one_line(text: str) -> str:
    return " ".join(text.split())


class _SettingsYamlLoader(yaml.SafeLoader):
    """値に直すときの YAMLError でない例外を、位置付きの誤りに包む（10 §1、CH-061）。"""

    def construct_object(self, node, deep=False):  # type: ignore[no-untyped-def]
        try:
            return super().construct_object(node, deep)
        except (yaml.YAMLError, MemoryError):
            raise
        except Exception as e:
            if node.tag == _TAG + "int" and _int_too_many_digits(node.value):
                text = f"整数の桁が多すぎます（10 進数で {sys.get_int_max_str_digits()} 桁まで）"
            else:
                # 英語の原文は値を形を変えて含みうる（小文字・`_` を除く）ので、例外の種類だけを出す（10 §1、CH-070）
                word = _TAG_WORDS.get(node.tag, "値を読めません")
                text = f"{word}（詳細：{type(e).__name__}）"
            raise _ValueReadError(None, None, text, node.start_mark) from None


class SettingsError(Exception):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("設定に誤りがあります：" + " / ".join(errors))
        self.errors = errors


_INT_LIKE_FLOAT_MAX = 1e15
_NOW_MAX_CHARS = 20  # 範囲の文の「（今は X）」に添える値の字数の上限（CH-074）


def _num(value: object) -> str | None:
    """数の上下限・今の値の書き方。整数と等しい小数は小数点を付けない（0.0 → 0。10 §1）。
    文字にできないほど大きい整数（Python の桁数の上限を超える 16 進数など）は None。"""
    if isinstance(value, float) and value.is_integer() and abs(value) < _INT_LIKE_FLOAT_MAX:
        return str(int(value))
    try:
        return str(value)
    except ValueError:  # Exceeds the limit for integer string conversion（コード監査①P3-1）
        return None


def _short_num(value: object) -> str | None:
    """「（今は X）」に添える数。文字にできない値・_NOW_MAX_CHARS を超える長い値は None（10 §1、CH-074）。"""
    text = _num(value)
    return None if text is None or len(text) > _NOW_MAX_CHARS else text


def _bad_key_parts(err: dict) -> int:
    """項目の名前（鍵）が文字列でない誤りなら、場所の終わりから除く要素の数。それ以外の誤りは 0（10 §1、CH-089）。
    節の中は (…, 鍵) の invalid_key、辞書の項目（ai.prices）は (…, 鍵, "[key]") の string_type になる。"""
    if err["type"] == "invalid_key":
        return 1
    if err["type"] == "string_type" and tuple(err.get("loc", ()))[-1:] == ("[key]",):
        return 2
    return 0


def _bad_key_message(key: object) -> str:
    """文字列でない名前の文。null・真偽値・有限の短い数だけを添える（日付・!!binary などは添えない）。"""
    now: str | None = None
    if key is None:
        now = "null"
    elif isinstance(key, bool):
        now = "true" if key else "false"
    elif isinstance(key, int) or (isinstance(key, float) and math.isfinite(key)):
        now = _short_num(key)
    return (
        "項目の名前が文字列ではありません" + (f"（今は {now}）" if now is not None else "") + "。名前を確かめてください"
    )


def _literal_choices(expected: str) -> list[str] | None:
    """literal_error の expected（"'5m' or '1h'" の形）から選択肢を取り出す。組み立て直して一致しなければ None
    （引用符を含む値・数の選択肢で誤って取り出さないため。コード監査①P3-3）。"""
    choices = re.findall(r"'([^']*)'", expected)
    if not choices:
        return None
    quoted = [f"'{c}'" for c in choices]
    rebuilt = quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " or " + quoted[-1]
    return choices if rebuilt == expected else None


_FIXED_MESSAGES = {
    "extra_forbidden": "未知の項目です",
    "missing": "必須の項目がありません",
    "int_type": "整数で書いてください（引用符で囲まない。例：10）",
    "float_type": "数で書いてください（引用符で囲まない。例：1.5）",
    "finite_number": "普通の数で書いてください（.inf・.nan は使えません）",  # CH-059
    "bool_type": "true か false で書いてください（引用符で囲まない）",
    "string_type": "文字列で書いてください（数字・true・yes・日付に見える値は引用符で囲む）",
    "list_type": "並び（YAML のリスト）で書いてください",
    "dict_type": "項目の集まり（YAML のマッピング）で書いてください",
    "model_type": "項目の集まり（YAML のマッピング）で書いてください",
}

_RANGE_MESSAGES = {
    "greater_than_equal": ("ge", "{n} 以上にしてください"),
    "less_than_equal": ("le", "{n} 以下にしてください"),
    "greater_than": ("gt", "{n} より大きくしてください"),
    "less_than": ("lt", "{n} より小さくしてください"),
}

_VALUE_ERROR_PREFIX = "Value error, "

# 値が null のときに文の頭に _NULL_PREFIX を付ける種類（10 §1、CH-058）。null で起きる種類だけを挙げる。
# 未知の項目（extra_forbidden）・必須の項目が無い（missing）は、直すのが値でないので入れない
_NULL_KINDS = frozenset(
    {
        "int_type",
        "float_type",
        "bool_type",
        "string_type",
        "list_type",
        "dict_type",
        "model_type",
        "literal_error",
        "value_error",
    }
)
_NULL_PREFIX = "値が書かれていません。"


def _translate(err: dict) -> str:
    """pydantic の誤り 1 件を日本語の文にする（10 §1 の表）。訳さない種類は汎用の文＋英語の詳細。
    値が null の型・選択肢・自前の検証の誤りは、頭に _NULL_PREFIX を付ける（CH-058）。"""
    if _bad_key_parts(err):  # null なのは値でなく名前なので、_NULL_PREFIX より先に分ける（CH-089）
        return _bad_key_message(err.get("input"))
    text = _translate_kind(err)
    if err["type"] in _NULL_KINDS and "input" in err and err["input"] is None:
        return _NULL_PREFIX + text
    return text


def _translate_kind(err: dict) -> str:
    kind = err["type"]
    ctx = err.get("ctx") or {}
    fallback = f"値が正しくありません（詳細：{err['msg']}）"
    value = err.get("input")
    if kind == "float_type" and isinstance(value, int) and not isinstance(value, bool):
        # 厳密な型の検査でも整数は小数の項目を通るので、ここに来る整数は float にできない大きさだけ（CH-089）
        return "数が大きすぎます（桁を確かめてください）"
    if kind in _FIXED_MESSAGES:
        return _FIXED_MESSAGES[kind]
    # 字数の文に今の字数を添えない：前後の空白を削る項目では input が削る前の値で、判定とずれる（CH-053・CH-054）
    if kind == "string_too_long" and "max_length" in ctx:
        return f"{ctx['max_length']} 字までにしてください"
    if kind == "string_too_short" and "min_length" in ctx:
        n = ctx["min_length"]
        return "空にはできません" if n == 1 else f"{n} 字以上にしてください"
    if kind == "too_long" and "max_length" in ctx and "actual_length" in ctx:
        return f"{ctx['max_length']} 個までにしてください（今は {ctx['actual_length']} 個）"
    if kind == "too_short" and "min_length" in ctx and "actual_length" in ctx:
        return f"{ctx['min_length']} 個以上にしてください（今は {ctx['actual_length']} 個）"
    if kind in _RANGE_MESSAGES:
        key, template = _RANGE_MESSAGES[kind]
        bound = _num(ctx[key]) if key in ctx else None
        if bound is None:
            return fallback
        now = _short_num(value)
        return template.format(n=bound) + (f"（今は {now}）" if now is not None else "")
    if kind == "literal_error":
        choices = _literal_choices(str(ctx.get("expected", "")))
        return "次のどれかにしてください：" + "・".join(choices) if choices else fallback
    if kind == "value_error":
        text = str(ctx.get("error") or "")
        if not text:
            text = err["msg"].removeprefix(_VALUE_ERROR_PREFIX)
        return text or fallback
    return fallback


def _format_pydantic_errors(exc: ValidationError) -> list[str]:
    out: list[str] = []
    for err in exc.errors():
        parts = err["loc"][: len(err["loc"]) - _bad_key_parts(err)]  # 名前の誤りは 1 つ上の節を場所にする
        loc = ".".join(str(p) for p in parts) or "(全体)"
        out.append(f"{loc}: {_translate(err)}")
    return out


def _cross_check(data: dict, templates_dir: Path, templates: dict[str, str]) -> list[str]:
    """項目どうしの検査。型の誤りがあっても読める範囲で行う（誤りを全部一覧にするため）。
    読めたテンプレートの本文は templates に入れる（09 §17.8）。"""
    errors: list[str] = []
    activities = data.get("activities")
    if isinstance(activities, list):
        seen: set[str] = set()
        for i, act in enumerate(activities):
            if not isinstance(act, dict):
                continue
            act_id = act.get("id")
            if isinstance(act_id, str):
                if act_id in seen:
                    errors.append(f"activities.{i}.id: 活動の id が重複しています：{act_id!r}")
                seen.add(act_id)
            template = act.get("template")
            # 名前の検証（パスを弾く）を通るものだけを読む（監査 第1巡 ②P3-7）
            if isinstance(template, str) and template not in templates and TEMPLATE_NAME.fullmatch(template):
                text, errs = read_template(templates_dir, template)
                errors.extend(f"activities.{i}.template: {e}" for e in errs)
                if text is not None:
                    templates[template] = text
            # 対象のロール：既定と追加を合わせて 25 個まで（確認画面の選択メニューの上限。09 §17.12）
            target, extra = act.get("target_role_ids"), act.get("extra_target_role_ids")
            if isinstance(target, list) and isinstance(extra, list):
                # 文字列だけを数える（文字列でない要素は ID の型の誤りとして別に出る。巨大な整数を文字にして
                # 落ちることと、別名で膨らませた並びをたどり尽くすことを避ける。10 §1、CH-061）
                ids = {r for r in [*target, *extra] if isinstance(r, str)}
                if len(ids) > TARGET_ROLES_MAX:
                    errors.append(
                        f"activities.{i}: target_role_ids と extra_target_role_ids は合わせて "
                        f"{TARGET_ROLES_MAX} 個までにしてください（{len(ids)} 個）"
                    )
    ai = data.get("ai")
    if isinstance(ai, dict):
        model, prices = ai.get("model"), ai.get("prices")
        if isinstance(model, str) and isinstance(prices, dict) and model not in prices:
            errors.append(f"ai.model: ai.prices に単価がないモデルです：{model!r}")
    return errors


def parse_settings(data: object, templates_dir: Path) -> Settings:
    if data is None:
        raise SettingsError(["(全体): 設定ファイルに何も書かれていません（空・コメントだけ・null だけのどれかです）"])
    if not isinstance(data, dict):
        raise SettingsError(["(全体): 設定ファイルの中身が項目の集まり（YAML のマッピング）ではありません"])
    errors: list[str] = []
    settings: Settings | None = None
    try:
        settings = Settings.model_validate(data)
    except ValidationError as e:
        errors.extend(_format_pydantic_errors(e))
    templates: dict[str, str] = {}
    errors.extend(_cross_check(data, templates_dir, templates))
    if errors:
        raise SettingsError(errors)
    assert settings is not None
    settings._templates = templates
    return settings


def _without_snippets(e: yaml.YAMLError) -> yaml.YAMLError:
    """位置の行に、その行の写しと `^` を付けない（10 §1、CH-070）。

    PyYAML の写しは約 75 字で切れるので、誤って貼った秘密の一部が伏せ字をすり抜けて出る。
    `Mark` は `buffer` が無いと写しを作らず、`line N, column M` だけになる。
    Python 版の `SafeLoader` の `Mark` に限る（C 版の `Mark` は `buffer` を書けないが、写しも作らない）。
    """
    if isinstance(e, yaml.MarkedYAMLError):
        for mark in (e.context_mark, e.problem_mark):
            if mark is not None:
                mark.buffer = None
    return e


def load_settings(settings_file: Path, templates_dir: Path) -> Settings:
    if not settings_file.is_file():
        raise SettingsError([f"設定ファイルがありません：{settings_file}"])
    try:
        text = settings_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise SettingsError([f"設定ファイルを読めません：{settings_file}（{type(e).__name__}: {e}）"]) from None
    try:
        data = yaml.load(text, Loader=_SettingsYamlLoader)  # 安全な読込を広げたもの（10 §1、CH-061）
    except _ValueReadError as e:
        raise SettingsError([f"YAML の値を読めません：{_without_snippets(e)}"]) from None
    except yaml.YAMLError as e:
        raise SettingsError([f"YAML の書式が違います：{_without_snippets(e)}"]) from None
    except RecursionError:
        raise SettingsError(["YAML の書式が違います：入れ子が深すぎます"]) from None
    except MemoryError:
        raise
    except Exception as e:  # 字句を読む段階の例外など（"\U00110000"・%YAML の巨大な版）
        detail = f"{type(e).__name__}: {_one_line(str(e))}"
        raise SettingsError([f"YAML の書式が違います：読めない書き方があります（詳細：{detail}）"]) from None
    return parse_settings(data, templates_dir)
