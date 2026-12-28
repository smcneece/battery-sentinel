"""All outbound notification logic -- HA persistent notifications, email, mobile, and script triggers.

Notification strategy:
  - Per-device low alert: fires once when a device transitions to low (alert_sent flag in storage).
    Resets when the device recovers above threshold.
  - Persistent bell notification: updated every scan to reflect current low devices.
  - Unavailable alert: fires once after a configurable delay (unavailable_sent flag in storage).
  - Daily report: fires once per day at the configured time (last_report_date in storage).
"""

import datetime
import html as _html
import logging
import re

from urllib.parse import quote

import aiohttp

from ha_config import HA_API_URL, _HA_WS_URL, _headers
from device_utils import device_is_low, level_str, report_sort_key, format_line, md_link
from email_html import build_unavailable_html, build_recovery_html, build_report_html
from i18n import tr, tr_count

_LOGGER = logging.getLogger(__name__)

# Stable notification ID so HA updates the same bell entry rather than stacking new ones
_LOW_NOTIFICATION_ID = "battery_sentinel_low"


def is_muted_now(device: dict, now: datetime.datetime) -> bool:
    mu = device.get("muted_until")
    if not mu:
        return False
    try:
        mu_dt = datetime.datetime.fromisoformat(mu)
        # Frontend saves UTC ISO strings (with Z offset); compare like-for-like
        if mu_dt.tzinfo is not None:
            return datetime.datetime.now(datetime.timezone.utc) < mu_dt
        return now < mu_dt
    except Exception:
        return False


# ── Links from bell notifications to the device in the panel ──────────

def device_link_builder(panel: str):
    """Return a function mapping a device dict to its panel link ('' when links are unavailable).

    Links are only for HA bell notifications; email and mobile messages stay plain text."""
    if not panel:
        return lambda device: ""
    return lambda device: f"{panel}?device={quote(device['entity_id'])}"


# ── Consolidated low-battery UI notification ───────────────────────────

async def update_low_battery_notification(devices: list, settings: dict, panel: str = ""):
    if not settings.get("notify_persistent", True):
        return

    include_type = settings.get("report_include_battery_type", False)
    now = datetime.datetime.now()
    low = sorted(
        [d for d in devices if device_is_low(d) and d.get("notify_bell", True) and not is_muted_now(d, now)],
        key=report_sort_key,
    )

    if not low:
        await _dismiss_persistent(_LOW_NOTIFICATION_ID)
        return

    _LOGGER.info("Low battery notification: %d device(s) below threshold", len(low))
    link = device_link_builder(panel)
    lines = [format_line(d, include_type, link(d)) for d in low]
    if link(low[0]):
        lines.append(f"\n*{tr('notify.low.footer_link')}*")
    else:
        lines.append(f"\n*{tr('notify.low.footer')}*")
    await _fire_persistent(
        f"Battery Sentinel Plus: {tr_count('notify.low.title', len(low))}",
        "\n".join(lines),
        notification_id=_LOW_NOTIFICATION_ID,
    )


# ── Per-device email/mobile alert ─────────────────────────────────────

async def fire_low_battery_email(title: str, message: str, settings: dict, device: dict):
    service = settings.get("notify_email_service", "").strip()
    if device.get("notify_email", True) and service:
        addr = device.get("notify_email_address", "") or settings.get("notify_email_to", "")
        targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
        cc = settings.get("notify_email_cc", "")
        if cc:
            targets.extend(a.strip() for a in cc.split(",") if a.strip())
        if targets or service.startswith("notify."):
            email_message = message + "\n\n" + tr("notify.low.mute_hint")
            await _fire_notify_service(service, title, email_message, targets, platform=settings.get("notify_email_service_platform", ""))

    if device.get("notify_mobile", False):
        mobile = (device.get("notify_mobile_service", "").strip()
                  or settings.get("notify_mobile_default_service", "").strip())
        if mobile:
            await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


# ── General notification (new device alerts, etc.) ─────────────────────

async def fire_notification(title: str, message: str, settings: dict, device: dict = None, use_bell: bool = True,
                            bell_message: str = None):
    """Send to the bell, email and mobile. bell_message, if given, replaces message for the bell only
    (e.g. a variant with markdown links that would not work in email or mobile notifications)."""
    use_bell  = use_bell and (device.get("notify_bell", True) if device else settings.get("notify_persistent", True))
    use_email = device.get("notify_email", True) if device else True

    if use_bell:
        await _fire_persistent(title, bell_message or message)

    service = settings.get("notify_email_service", "").strip()
    if use_email and service:
        addr = (device.get("notify_email_address", "") if device else "") \
               or settings.get("notify_email_to", "")
        targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
        cc = settings.get("notify_email_cc", "")
        if cc:
            targets.extend(a.strip() for a in cc.split(",") if a.strip())
        if targets or service.startswith("notify."):
            await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    if device:
        mobile = device.get("notify_mobile_service", "").strip()
        if mobile:
            await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


# ── Unavailable / recovery notifications ──────────────────────────────

async def fire_unavailable_notification(devices: list, settings: dict, panel: str = ""):
    title = f"Battery Sentinel Plus: {tr_count('notify.unavailable', len(devices))}"
    lines = [f"- {d['name']} ({d['entity_id']})" for d in devices]
    message = "\n".join(lines)

    if settings.get("notify_persistent", True):
        link = device_link_builder(panel)
        bell_lines = [f"- {md_link(d['name'], link(d))} ({d['entity_id']})" for d in devices]
        await _fire_persistent(title, "\n".join(bell_lines))

    service = settings.get("notify_email_service", "").strip()
    if service:
        addr = settings.get("notify_email_to", "")
        targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
        cc = settings.get("notify_email_cc", "")
        if cc:
            targets.extend(a.strip() for a in cc.split(",") if a.strip())
        if targets or service.startswith("notify."):
            html = build_unavailable_html(devices, datetime.datetime.now())
            await _fire_notify_service(service, title, message, targets, html=html, platform=settings.get("notify_email_service_platform", ""))


async def fire_recovery_notification(devices: list, settings: dict, panel: str = ""):
    title = f"Battery Sentinel Plus: {tr_count('notify.recovered', len(devices))}"
    lines = [f"- {d['name']} ({d['entity_id']})" for d in devices]
    message = "\n".join(lines)

    if settings.get("notify_persistent", True):
        link = device_link_builder(panel)
        bell_lines = [f"- {md_link(d['name'], link(d))} ({d['entity_id']})" for d in devices]
        await _fire_persistent(title, "\n".join(bell_lines))

    service = settings.get("notify_email_service", "").strip()
    if service:
        addr = settings.get("notify_email_to", "")
        targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
        cc = settings.get("notify_email_cc", "")
        if cc:
            targets.extend(a.strip() for a in cc.split(",") if a.strip())
        if targets or service.startswith("notify."):
            html = build_recovery_html(devices, datetime.datetime.now())
            await _fire_notify_service(service, title, message, targets, html=html, platform=settings.get("notify_email_service_platform", ""))


# ── Daily report ───────────────────────────────────────────────────────

async def send_daily_report(devices: list, settings: dict, force: bool = False) -> bool:
    """Returns True if the report was sent."""
    include_all = settings.get("daily_report_include_all", False)
    now = datetime.datetime.now()

    if include_all:
        low = sorted([d for d in devices if device_is_low(d)], key=report_sort_key)
        ok  = sorted([d for d in devices if not device_is_low(d) and d.get("alert_threshold", 15) != -1], key=report_sort_key)
        all_devices = low + ok
    else:
        low = sorted([d for d in devices if device_is_low(d)], key=report_sort_key)
        ok  = []
        all_devices = low

    if not all_devices:
        if force or settings.get("daily_report_send_if_ok"):
            _LOGGER.info("Daily report: all batteries OK, sending all-clear")
        else:
            _LOGGER.info("Daily report: nothing to report, skipping send")
            return False

    service = settings.get("notify_email_service", "").strip()
    if not service:
        return False

    addr = settings.get("notify_email_to", "")
    targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
    cc = settings.get("notify_email_cc", "")
    if cc:
        targets.extend(a.strip() for a in cc.split(",") if a.strip())
    if not targets and not service.startswith("notify."):
        return False

    html = build_report_html(low, ok, settings, now, include_all)
    sent = await _fire_notify_service(service, f"Battery Sentinel Plus: {tr('email.report.heading')}", html, targets, html=html, platform=settings.get("notify_email_service_platform", ""))
    if sent:
        _LOGGER.info("Daily report sent (%d device(s))", len(all_devices))
    return sent


# ── Script trigger ────────────────────────────────────────────────────

async def fire_script(script_entity_id: str, variables: dict):
    try:
        async with aiohttp.ClientSession() as session:
            await session.post(
                f"{HA_API_URL}/services/script/turn_on",
                headers={**_headers(), "Content-Type": "application/json"},
                json={"entity_id": script_entity_id, "variables": variables},
                timeout=aiohttp.ClientTimeout(total=10),
            )
        _LOGGER.info("Script '%s' fired (entity: %s)", script_entity_id, variables.get("entity_id", "?"))
    except Exception:
        _LOGGER.exception("Failed to fire script '%s'", script_entity_id)


# ── Z-Wave node alerts (per-node, respects per-node channel settings) ──

async def fire_zwave_node_dead(node: dict, settings: dict):
    title = "Battery Sentinel Plus"
    message = tr("notify.zwave.dead", name=node["name"])

    if node.get("notify_bell", True):
        await _fire_persistent(title, message)

    if node.get("notify_email", True):
        service = settings.get("notify_email_service", "").strip()
        if service:
            addr = node.get("notify_email_address", "") or settings.get("notify_email_to", "")
            targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
            cc = settings.get("notify_email_cc", "")
            if cc:
                targets.extend(a.strip() for a in cc.split(",") if a.strip())
            if targets or service.startswith("notify."):
                await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    if node.get("notify_mobile", False):
        mobile = settings.get("notify_mobile_default_service", "").strip()
        if mobile:
            await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


async def fire_zwave_node_recovered(node: dict, settings: dict):
    title = "Battery Sentinel Plus"
    message = tr("notify.zwave.alive", name=node["name"])

    if node.get("notify_bell", True):
        await _fire_persistent(title, message)

    if node.get("notify_email", True):
        service = settings.get("notify_email_service", "").strip()
        if service:
            addr = node.get("notify_email_address", "") or settings.get("notify_email_to", "")
            targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
            cc = settings.get("notify_email_cc", "")
            if cc:
                targets.extend(a.strip() for a in cc.split(",") if a.strip())
            if targets or service.startswith("notify."):
                await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    if node.get("notify_mobile", False):
        mobile = settings.get("notify_mobile_default_service", "").strip()
        if mobile:
            await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


# ── Z-Wave controller / bulk dead alerts ─────────────────────────────

async def fire_zwave_controller_alert(dead_count: int, total: int, settings: dict):
    title = "Battery Sentinel Plus"
    message = tr("notify.zwave.disruption", dead=dead_count, total=total)

    if settings.get("notify_persistent", True):
        await _fire_persistent(title, message)

    service = settings.get("notify_email_service", "").strip()
    if service:
        addr = settings.get("notify_email_to", "")
        targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
        cc = settings.get("notify_email_cc", "")
        if cc:
            targets.extend(a.strip() for a in cc.split(",") if a.strip())
        if targets or service.startswith("notify."):
            await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    mobile = settings.get("notify_mobile_default_service", "").strip()
    if mobile:
        await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


async def fire_zwave_controller_recovered(alive_count: int, total: int, settings: dict):
    title = "Battery Sentinel Plus"
    message = tr("notify.zwave.recovered", alive=alive_count, total=total)

    if settings.get("notify_persistent", True):
        await _fire_persistent(title, message)

    service = settings.get("notify_email_service", "").strip()
    if service:
        addr = settings.get("notify_email_to", "")
        targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
        cc = settings.get("notify_email_cc", "")
        if cc:
            targets.extend(a.strip() for a in cc.split(",") if a.strip())
        if targets or service.startswith("notify."):
            await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    mobile = settings.get("notify_mobile_default_service", "").strip()
    if mobile:
        await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


# ── Zigbee node alerts ────────────────────────────────────────────────

async def fire_zigbee_node_offline(node: dict, settings: dict):
    title = "Battery Sentinel Plus"
    message = tr("notify.zigbee.offline", name=node["name"])

    if node.get("notify_bell", True):
        await _fire_persistent(title, message)

    if node.get("notify_email", True):
        service = settings.get("notify_email_service", "").strip()
        if service:
            addr = node.get("notify_email_address", "") or settings.get("notify_email_to", "")
            targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
            cc = settings.get("notify_email_cc", "")
            if cc:
                targets.extend(a.strip() for a in cc.split(",") if a.strip())
            if targets or service.startswith("notify."):
                await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    if node.get("notify_mobile", False):
        mobile = settings.get("notify_mobile_default_service", "").strip()
        if mobile:
            await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


async def fire_zigbee_node_recovered(node: dict, settings: dict):
    title = "Battery Sentinel Plus"
    message = tr("notify.zigbee.online", name=node["name"])

    if node.get("notify_bell", True):
        await _fire_persistent(title, message)

    if node.get("notify_email", True):
        service = settings.get("notify_email_service", "").strip()
        if service:
            addr = node.get("notify_email_address", "") or settings.get("notify_email_to", "")
            targets = [a.strip() for a in addr.split(",") if a.strip()] if addr else []
            cc = settings.get("notify_email_cc", "")
            if cc:
                targets.extend(a.strip() for a in cc.split(",") if a.strip())
            if targets or service.startswith("notify."):
                await _fire_notify_service(service, title, message, targets, platform=settings.get("notify_email_service_platform", ""))

    if node.get("notify_mobile", False):
        mobile = settings.get("notify_mobile_default_service", "").strip()
        if mobile:
            await _fire_notify_service(mobile.removeprefix("notify."), title, message, [])


# ── Primitives ─────────────────────────────────────────────────────────

async def _fire_persistent(title: str, message: str, notification_id: str = None):
    payload = {"title": title, "message": message}
    if notification_id:
        payload["notification_id"] = notification_id
    try:
        async with aiohttp.ClientSession() as session:
            await session.post(
                f"{HA_API_URL}/services/persistent_notification/create",
                headers={**_headers(), "Content-Type": "application/json"},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
            )
        _LOGGER.info("Persistent notification fired: %s", title)
    except Exception:
        _LOGGER.exception("Failed to fire persistent notification")


async def _dismiss_persistent(notification_id: str):
    try:
        async with aiohttp.ClientSession() as session:
            await session.post(
                f"{HA_API_URL}/services/persistent_notification/dismiss",
                headers={**_headers(), "Content-Type": "application/json"},
                json={"notification_id": notification_id},
                timeout=aiohttp.ClientTimeout(total=10),
            )
        _LOGGER.info("Persistent notification dismissed: %s", notification_id)
    except Exception:
        _LOGGER.exception("Failed to dismiss persistent notification %s", notification_id)


def _plain_text(message: str) -> str:
    """Strip HTML tags if message is an HTML document (e.g. daily report); otherwise return as-is."""
    if not message.strip().startswith("<!DOCTYPE"):
        return message
    plain = re.sub(r'</(?:tr|div|p|li|h[1-6]|span)\s*>', '\n', message, flags=re.IGNORECASE)
    plain = re.sub(r'</(?:th|td)\s*>', '  ', plain, flags=re.IGNORECASE)
    plain = re.sub(r'<br\s*/?>', '\n', plain, flags=re.IGNORECASE)
    plain = re.sub(r'<[^>]+>', ' ', plain)
    plain = _html.unescape(plain)
    plain = re.sub(r'[ \t]+', ' ', plain)
    plain = re.sub(r' \n', '\n', plain)
    plain = re.sub(r'\n ', '\n', plain)
    plain = re.sub(r'\n{3,}', '\n\n', plain)
    return plain.strip()


async def _fire_notify_service(service: str, title: str, message: str, targets: list, html: str = None, platform: str = "") -> bool:
    """Send one notification. Returns True if HA accepted it."""
    if service.startswith("notify."):
        # Entity-based notify: recipients are baked into the integration config; targets are ignored.
        if platform == "smtp":
            # smtp.send_message accepts an html field -- full HTML email is supported.
            payload = {"entity_id": service, "title": title, "message": _plain_text(message)}
            if html:
                payload["html"] = html
            url = f"{HA_API_URL}/services/smtp/send_message"
        else:
            # notify.send_message: plain text only (no data field in schema).
            plain = _plain_text(message)
            payload = {"entity_id": service, "message": plain, "title": title}
            url = f"{HA_API_URL}/services/notify/send_message"
    elif service.startswith("mobile_app_"):
        payload = {"title": title, "message": message}
        url = f"{HA_API_URL}/services/notify/{service}"
    else:
        html_message = "<br>".join(message.split("\n"))
        payload = {"title": title, "message": html_message}
        payload["data"] = {"html": html} if html else {"html": f"<html><body>{_html.escape(message).replace(chr(10), '<br>')}</body></html>"}
        if targets:
            payload["target"] = targets
        url = f"{HA_API_URL}/services/notify/{service}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                headers={**_headers(), "Content-Type": "application/json"},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    _LOGGER.error("Notify '%s' returned %d: %s | payload: %s", service, resp.status, body, payload)
                    return False
                _LOGGER.info("Notify service '%s' fired: %s", service, title)
                return True
    except Exception:
        _LOGGER.exception("Failed to fire notify service '%s'", service)
        return False
