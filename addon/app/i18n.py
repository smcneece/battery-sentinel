"""Translations for text the add-on sends itself (notifications, emails, daily report).
Reads the same locales/*.json files as the web UI. Missing keys fall back to English.
No internal imports; safe to import anywhere."""

import datetime
import json
import logging
import os
import re

_LOGGER = logging.getLogger(__name__)

_LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locales")


def _load(lang: str) -> dict:
    if not re.fullmatch(r"[a-z]{2,8}", lang):
        return {}
    path = os.path.join(_LOCALE_DIR, f"{lang}.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        _LOGGER.exception("Failed to load locale '%s'", lang)
        return {}


_english = _load("en")
_strings = _english
_lang = "en"


def set_language(lang: str):
    """Select the language by code; region suffixes ('pt-BR') are ignored."""
    global _strings, _lang
    lang = re.split(r"[-_]", lang or "en")[0].lower()
    if lang == _lang:
        return
    _lang = lang
    _strings = _load(lang)
    _LOGGER.info("Notification language: %s", lang if _strings else f"en (no translation for '{lang}')")


def tr(key: str, **variables) -> str:
    text = _strings.get(key) or _english.get(key, key)
    # Single pass, so a device name containing braces is never treated as a placeholder
    return re.sub(r"\{(\w+)\}", lambda m: str(variables.get(m[1], m[0])), text)


def tr_count(key: str, count: int) -> str:
    """Translate a string that has separate .one and .other forms."""
    return tr(f"{key}.{'one' if count == 1 else 'other'}", count=count)


def format_datetime(when: datetime.datetime) -> str:
    # strftime month names depend on the container's system locale, so take them from the translation
    source = _strings if _strings.get("date.format") and _strings.get("date.months") else _english
    months = [m.strip() for m in source["date.months"].split(",")]
    text = when.strftime(source["date.format"])
    return text.replace("{month}", months[when.month - 1]).replace("{day}", str(when.day))
