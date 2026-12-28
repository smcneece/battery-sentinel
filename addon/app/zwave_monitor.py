"""Z-Wave node health monitoring -- detects dead nodes and fires alerts.

Queries all sensor.*_node_status entities from HA. Tracks dead_since and
alert_sent per node in storage._zwave_nodes. Fires notifications after a
configurable delay, using the same pattern as the unavailable device monitor.

Per-node channel settings (notify_bell, notify_email, notify_mobile) and
muted_until are respected -- all unchecked = no alerts for that node.

Bulk dead detection: if 80%+ of nodes go dead simultaneously (e.g. during a
Z-Wave JS update or controller restart), individual per-node alerts are
suppressed. Instead a single "network disruption" alert fires after the
configured delay, followed by a single recovery alert. This prevents a flood
of notifications during routine Z-Wave service maintenance.

Only loaded when zwave_monitor_enabled is True in settings."""

import asyncio
import datetime
import logging
import re

import aiohttp

from ha_config import HA_API_URL, _headers
import storage
import notifications

_LOGGER = logging.getLogger(__name__)

_NAME_CLEANUP = re.compile(r'\s+node\s+status\s*$', re.IGNORECASE)

# If this fraction of nodes are simultaneously dead, treat as a controller/service event
_BULK_DEAD_THRESHOLD = 0.8

# Module-level state for controller health -- in-memory is fine; if Battery Sentinel
# restarts during a Z-Wave outage the add-on startup suppression handles first-scan noise
_controller_suspect_since: datetime.datetime | None = None
_controller_alert_sent: bool = False


async def get_node_statuses() -> list:
    """Fetch all Z-Wave node status sensors from HA.
    Filters for sensor.*_node_status entities -- the pattern used by Z-Wave JS.
    Returns list of {entity_id, name, state}."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{HA_API_URL}/states",
                headers=_headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    return []
                states = await resp.json()
        return [
            {
                "entity_id": s["entity_id"],
                "name": _NAME_CLEANUP.sub(
                    "", s["attributes"].get("friendly_name", s["entity_id"])
                ).strip(),
                "state": s["state"],
            }
            for s in states
            if s["entity_id"].startswith("sensor.") and s["entity_id"].endswith("_node_status")
        ]
    except Exception:
        _LOGGER.exception("Failed to fetch Z-Wave node statuses")
        return []


async def check_nodes(settings: dict, first_run: bool, metadata: dict = None, in_grace: bool = False):
    """Check all Z-Wave node statuses and fire alerts as needed.

    Called from do_refresh() in main.py when zwave_monitor_enabled is True.
    metadata (entity_id -> {area, ...}) is passed from main.py so area info
    is available without an extra API call.

    Bulk dead mode: if 80%+ of nodes are simultaneously dead, suppress
    individual alerts and fire one consolidated controller alert instead.
    Per-node alerts resume for any nodes still dead after the bulk event clears."""
    global _controller_suspect_since, _controller_alert_sent

    nodes = await get_node_statuses()
    if not nodes:
        return

    if metadata:
        for node in nodes:
            node["area"] = metadata.get(node["entity_id"], {}).get("area", "")

    delay_seconds = int(settings.get("notify_unavailable_delay", 5)) * 60
    now = datetime.datetime.now()

    merged = storage.merge_zwave_nodes(nodes)
    stored = {n["entity_id"]: n for n in merged}

    if all(n["state"] in ("unavailable", "unknown") for n in nodes):
        # Z-Wave JS itself is down, so nothing is known about any node yet
        return

    if in_grace:
        # Z-Wave JS may still be interviewing nodes after a restart; don't start dead
        # clocks yet. Nodes alerted before the restart keep their flags.
        if not _controller_alert_sent:
            _controller_suspect_since = None
        for node in nodes:
            eid = node["entity_id"]
            entry = stored.get(eid, {})
            if entry.get("dead_since") and not entry.get("alert_sent"):
                storage.update_zwave_node(eid, {"dead_since": None})
        return

    total = len(nodes)
    dead_count = sum(1 for n in nodes if n["state"] == "dead")
    bulk_dead = total >= 2 and dead_count / total >= _BULK_DEAD_THRESHOLD

    if bulk_dead:
        if _controller_suspect_since is None:
            _controller_suspect_since = now
            _LOGGER.info("Z-Wave bulk dead: %d/%d nodes offline, suspecting controller/service issue", dead_count, total)

        if not _controller_alert_sent and not first_run:
            if (now - _controller_suspect_since).total_seconds() >= delay_seconds:
                _controller_alert_sent = True
                _LOGGER.warning("Z-Wave controller alert: %d/%d nodes dead for >%d min", dead_count, total, delay_seconds // 60)
                await notifications.fire_zwave_controller_alert(dead_count, total, settings)

        # Still record dead_since per node so we know when each went down,
        # but don't fire individual alerts while in bulk dead mode
        for node in nodes:
            eid = node["entity_id"]
            if node["state"] == "dead" and not stored.get(eid, {}).get("dead_since"):
                storage.update_zwave_node(eid, {"dead_since": now.isoformat(), "alert_sent": False})
        return

    # ── Bulk dead condition has cleared ──────────────────────────────────
    if _controller_suspect_since is not None:
        was_alerted = _controller_alert_sent
        _controller_suspect_since = None
        _controller_alert_sent = False
        if was_alerted and not first_run:
            alive_count = sum(1 for n in nodes if n["state"] != "dead")
            _LOGGER.info("Z-Wave controller recovered: %d/%d nodes back online", alive_count, total)
            await notifications.fire_zwave_controller_recovered(alive_count, total, settings)
        # Clear dead_since for nodes that recovered during the bulk event so they
        # don't immediately re-fire as individuals on the next cycle.
        # Also update the stored snapshot so per-node processing below sees the
        # cleared state -- without this, stale alert_sent=True flags cause spurious
        # per-node recovery notifications even though no individual alert was sent.
        for node in nodes:
            eid = node["entity_id"]
            if node["state"] != "dead" and stored.get(eid, {}).get("dead_since"):
                storage.update_zwave_node(eid, {"dead_since": None, "alert_sent": False})
                if eid in stored:
                    stored[eid] = {**stored[eid], "dead_since": None, "alert_sent": False}
        # Nodes still dead after bulk clears fall through to normal per-node processing below

    # ── Normal per-node processing ────────────────────────────────────────
    for node in nodes:
        eid = node["entity_id"]
        is_dead = node["state"] == "dead"
        entry = stored.get(eid, {})

        is_muted = False
        muted_until = entry.get("muted_until")
        if muted_until:
            try:
                mu_dt = datetime.datetime.fromisoformat(muted_until)
                now_cmp = datetime.datetime.now(datetime.timezone.utc) if mu_dt.tzinfo else now
                if now_cmp < mu_dt:
                    is_muted = True
                else:
                    storage.update_zwave_node(eid, {"muted_until": None})
            except Exception:
                pass

        if is_dead:
            if not entry.get("dead_since"):
                storage.update_zwave_node(eid, {
                    "dead_since": now.isoformat(),
                    "alert_sent": False,
                })
                entry = storage.get_zwave_nodes().get(eid, entry)
                if settings.get("zwave_ping_enabled") and not first_run:
                    await ping_single_node(eid)

            if not entry.get("alert_sent") and not first_run and not is_muted:
                try:
                    since = datetime.datetime.fromisoformat(entry["dead_since"])
                    if (now - since).total_seconds() >= delay_seconds:
                        storage.update_zwave_node(eid, {"alert_sent": True})
                        node_with_settings = {**entry, "state": node["state"]}
                        _LOGGER.info("Z-Wave dead node alert: %s", eid)
                        await notifications.fire_zwave_node_dead(node_with_settings, settings)
                        script = (entry.get("notify_script") or "").strip() or settings.get("notify_script", "").strip()
                        if script and script != "__disabled__":
                            await notifications.fire_script(script, {
                                "device_name": node.get("name", ""),
                                "entity_id":   node["entity_id"],
                                "node_status": node.get("state", "dead"),
                                "device_type": "z-wave",
                            })
                except Exception:
                    _LOGGER.exception("Z-Wave dead alert failed for %s", eid)

        elif node["state"] in ("unavailable", "unknown"):
            # Z-Wave JS is temporarily offline (e.g. during an update or HA restart).
            # Leave dead_since/alert_sent intact so recovery fires correctly once JS is back.
            pass
        else:
            if entry.get("dead_since"):
                was_alerted = entry.get("alert_sent", False)
                storage.update_zwave_node(eid, {"dead_since": None, "alert_sent": False})
                if was_alerted and not is_muted:
                    node_with_settings = {**entry, "state": node["state"]}
                    _LOGGER.info("Z-Wave node recovery: %s", eid)
                    await notifications.fire_zwave_node_recovered(node_with_settings, settings)


async def ping_single_node(entity_id: str):
    """Immediately ping one Z-Wave node -- called when it is first detected dead.
    Gives Z-Wave JS a chance to update status before the alert delay expires."""
    ping_eid = "button." + entity_id.removeprefix("sensor.").removesuffix("_node_status") + "_ping"
    _LOGGER.info("Z-Wave immediate ping: %s (newly detected dead)", entity_id)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{HA_API_URL}/services/button/press",
                headers=_headers(),
                json={"entity_id": ping_eid},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Immediate ping failed for %s (HTTP %d)", ping_eid, resp.status)
    except Exception:
        _LOGGER.debug("Immediate ping error for %s", entity_id)


async def ping_nodes():
    """Ping Z-Wave nodes to help Z-Wave JS detect/recover dead nodes faster.

    Mains-powered nodes (no battery entity): ping if alive or dead.
    Battery-powered nodes (has a matching battery entity in storage): ping only if dead,
    to avoid unnecessary radio traffic that could affect battery life.
    Sleeping nodes are always skipped.
    Called from zwave_ping_loop() in main.py on a configurable interval."""
    nodes = await get_node_statuses()
    if not nodes:
        return

    battery_eids = storage.get_device_entity_ids()

    targets = []
    for node in nodes:
        state = node["state"]
        if state not in ("alive", "dead"):
            continue
        base = node["entity_id"].removeprefix("sensor.").removesuffix("_node_status")
        has_battery = any(
            eid.startswith(f"sensor.{base}_") or eid.startswith(f"binary_sensor.{base}_")
            for eid in battery_eids
        )
        if has_battery and state == "alive":
            _LOGGER.debug("Z-Wave ping: skipping battery-powered alive node %s", node["entity_id"])
            continue
        targets.append(node)

    if not targets:
        _LOGGER.debug("Z-Wave ping: no nodes to ping")
        return

    alive_count = sum(1 for n in targets if n["state"] == "alive")
    dead_count  = sum(1 for n in targets if n["state"] == "dead")
    _LOGGER.info("Z-Wave ping: pinging %d node(s) (%d alive, %d dead)", len(targets), alive_count, dead_count)
    async with aiohttp.ClientSession() as session:
        for node in targets:
            # Derive ping button entity from node_status entity:
            # sensor.X_node_status -> button.X_ping (Z-Wave JS naming convention)
            ping_eid = "button." + node["entity_id"].removeprefix("sensor.").removesuffix("_node_status") + "_ping"
            try:
                async with session.post(
                    f"{HA_API_URL}/services/button/press",
                    headers=_headers(),
                    json={"entity_id": ping_eid},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        _LOGGER.debug("Ping failed for %s (HTTP %d)", ping_eid, resp.status)
            except Exception:
                _LOGGER.debug("Ping error for %s", ping_eid)
            await asyncio.sleep(2)
    _LOGGER.info("Z-Wave ping: complete")
