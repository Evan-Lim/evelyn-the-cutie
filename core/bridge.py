"""Authenticated HTTP webhook bridge + peer outbox poller for direct bot-to-bot banter.

Supports BOTH modes simultaneously:
1. Inbound webhook server: POST /bridge/message (if port is open)
2. Outbound peer outbox polling + POST back: GET PEER_BOT_OUTBOX_URL every ~5s and
   POST Evelyn's replies to PEER_BOT_WEBHOOK_URL (requires zero open inbound ports!).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable

from aiohttp import web
import httpx

from core import config
from core.storage import load_groups

logger = logging.getLogger("evelyn.bridge")

InboundCallback = Callable[[dict[str, Any]], Awaitable[None]]


# ==============================================================================
# LIVE PEER BRIDGE CONFIG (SUPPORTS /bridge <url> UPDATES WITHOUT RESTARTING)
# ==============================================================================
def _normalize_peer_urls(raw_url: str) -> tuple[str, str]:
    """Given a base URL or /bridge/outbox or /bridge/message URL, returns (outbox_url, message_url)."""
    cleaned = raw_url.strip().rstrip("/")
    for suffix in ("/bridge/outbox", "/bridge/message", "/bridge"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        return "", ""
    return f"{cleaned}/bridge/outbox", f"{cleaned}/bridge/message"


def get_peer_bridge_config() -> dict[str, Any]:
    """Returns active peer bridge config (runtime override file takes precedence over .env)."""
    cfg: dict[str, Any] = {
        "outbox_url": config.PEER_BOT_OUTBOX_URL,
        "webhook_url": config.PEER_BOT_WEBHOOK_URL,
        "secret": config.PEER_BOT_WEBHOOK_SECRET,
        "chat_id": config.PEER_BOT_CHAT_ID,
    }
    if config.BRIDGE_OVERRIDE_FILE.exists():
        try:
            with open(config.BRIDGE_OVERRIDE_FILE, "r", encoding="utf-8") as f:
                override = json.load(f)
            if isinstance(override, dict):
                if override.get("outbox_url"):
                    cfg["outbox_url"] = str(override["outbox_url"]).strip()
                if override.get("webhook_url"):
                    cfg["webhook_url"] = str(override["webhook_url"]).strip()
                if override.get("secret"):
                    cfg["secret"] = str(override["secret"]).strip()
                if override.get("chat_id") is not None:
                    cfg["chat_id"] = int(override["chat_id"])
        except Exception as exc:
            logger.warning("Could not read bridge override file: %s", exc)
    return cfg


def set_peer_bridge_override(
    raw_url: str,
    *,
    secret: str | None = None,
    chat_id: int | None = None,
) -> dict[str, Any]:
    """Updates peer bridge URL (and optional secret/chat_id) live and persists to disk."""
    current = get_peer_bridge_config()
    outbox_url, webhook_url = _normalize_peer_urls(raw_url)
    updated = {
        "outbox_url": outbox_url,
        "webhook_url": webhook_url,
        "secret": secret.strip() if secret else current.get("secret", ""),
        "chat_id": chat_id if chat_id is not None else current.get("chat_id"),
    }
    config.BRIDGE_OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.BRIDGE_OVERRIDE_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(updated, f, indent=2)
    os.replace(tmp, config.BRIDGE_OVERRIDE_FILE)
    logger.info("Updated peer bridge URL -> %s", outbox_url)
    return updated


# ==============================================================================
# AUTH & CHAT VALIDATION
# ==============================================================================
def verify_bridge_secret(provided: str | None, expected: str | None = None) -> bool:
    exp = config.BRIDGE_SECRET if expected is None else expected
    if not exp or not provided:
        return False
    return hmac.compare_digest(provided.strip(), exp)


def is_allowed_bridge_chat(chat_id: int) -> bool:
    """Only allow bridged posts into negative group IDs that Evelyn already knows or allows."""
    if chat_id >= 0:
        return False
    if config.ALLOWED_GROUP_IDS and chat_id not in config.ALLOWED_GROUP_IDS:
        return False
    known = load_groups()
    if known and str(chat_id) not in known and not config.ALLOWED_GROUP_IDS:
        return False
    return True


# ==============================================================================
# OUTBOX RESPONSE PARSER (POLLING WEN FENG'S /bridge/outbox)
# ==============================================================================
def parse_outbox_response(data: Any) -> list[dict[str, Any]]:
    """
    Parses a peer bot's /bridge/outbox JSON into normalized inbound payloads.
    Supports messages as strings or dicts and coalesces consecutive lines from the same
    chat+sender in one poll into a single clean message so multi-bubble bursts don't burn
    multiple bot-exchange turns.
    """
    if not isinstance(data, dict):
        return []
    raw_messages = data.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        return []

    default_chat_id = data.get("chat_id")
    default_chat_title = str(data.get("chat_title") or "").strip()
    default_sender = str(data.get("sender_name") or "PeerBot").strip()
    default_username = str(data.get("sender_username") or "").lstrip("@").strip()
    default_sender_id = data.get("sender_id")

    grouped: dict[tuple[int, str], dict[str, Any]] = {}
    order: list[tuple[int, str]] = []

    for item in raw_messages:
        if isinstance(item, str):
            text = item.strip()
            raw_cid = default_chat_id
            chat_title = default_chat_title
            sender_name = default_sender
            sender_username = default_username
            raw_sid = default_sender_id
            raw_mid = None
        elif isinstance(item, dict):
            raw_text = (
                item.get("text")
                or item.get("message")
                or item.get("content")
                or item.get("body")
                or item.get("line")
                or item.get("msg")
                or ""
            )
            text = str(raw_text).strip()
            raw_cid = item.get("chat_id", default_chat_id)
            chat_title = str(item.get("chat_title") or default_chat_title).strip()
            sender_name = str(item.get("sender_name") or item.get("sender") or default_sender).strip()
            sender_username = str(item.get("sender_username") or default_username).lstrip("@").strip()
            raw_sid = item.get("sender_id", default_sender_id)
            raw_mid = item.get("message_id")
        else:
            continue

        if not text or not sender_name:
            continue
        try:
            chat_id = int(raw_cid)
        except (TypeError, ValueError):
            continue

        try:
            sender_id = int(raw_sid) if raw_sid is not None else -abs(hash(sender_name)) % 10**9
        except (TypeError, ValueError):
            sender_id = -abs(hash(sender_name)) % 10**9

        try:
            message_id = int(raw_mid) if raw_mid is not None else None
        except (TypeError, ValueError):
            message_id = None

        key = (chat_id, sender_name)
        if key not in grouped:
            order.append(key)
            grouped[key] = {
                "chat_id": chat_id,
                "chat_title": chat_title,
                "sender_id": sender_id,
                "sender_name": sender_name[:80],
                "sender_username": sender_username[:64],
                "texts": [text[:2000]],
                "message_id": message_id,
            }
        else:
            grouped[key]["texts"].append(text[:2000])
            if message_id is not None:
                grouped[key]["message_id"] = message_id

    results: list[dict[str, Any]] = []
    for key in order:
        g = grouped[key]
        results.append(
            {
                "chat_id": g["chat_id"],
                "chat_title": g["chat_title"],
                "sender_id": g["sender_id"],
                "sender_name": g["sender_name"],
                "sender_username": g["sender_username"],
                "text": "\n".join(g["texts"])[:2000],
                "message_id": g["message_id"],
            }
        )
    return results


# ==============================================================================
# INBOUND WEBHOOK SERVER (OPTIONAL)
# ==============================================================================
def create_bridge_app(
    on_inbound_message: InboundCallback,
    *,
    secret: str | None = None,
) -> web.Application:
    app = web.Application(client_max_size=64 * 1024)

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "service": "evelyn-bridge"})

    async def message_handler(request: web.Request) -> web.Response:
        provided_secret = request.headers.get("X-Bridge-Secret", "")
        if not verify_bridge_secret(provided_secret, expected=secret):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)

        raw_chat_id = payload.get("chat_id")
        sender_name = str(payload.get("sender_name") or "").strip()
        text = str(payload.get("text") or "").strip()

        try:
            chat_id = int(raw_chat_id)
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "invalid_chat_id"}, status=400)

        if not sender_name or not text:
            return web.json_response(
                {"ok": False, "error": "sender_name_and_text_required"}, status=400
            )

        if not is_allowed_bridge_chat(chat_id):
            return web.json_response({"ok": False, "error": "unknown_or_disallowed_group"}, status=403)

        raw_sender_id = payload.get("sender_id")
        try:
            sender_id = int(raw_sender_id) if raw_sender_id is not None else -abs(hash(sender_name)) % 10**9
        except (TypeError, ValueError):
            sender_id = -abs(hash(sender_name)) % 10**9

        raw_msg_id = payload.get("message_id")
        try:
            message_id = int(raw_msg_id) if raw_msg_id is not None else None
        except (TypeError, ValueError):
            message_id = None

        normalized = {
            "chat_id": chat_id,
            "chat_title": str(payload.get("chat_title") or "").strip(),
            "sender_id": sender_id,
            "sender_name": sender_name[:80],
            "sender_username": str(payload.get("sender_username") or "").lstrip("@").strip()[:64],
            "text": text[:2000],
            "message_id": message_id,
        }

        asyncio.create_task(_safe_dispatch(on_inbound_message, normalized))
        return web.json_response({"ok": True, "queued": True}, status=202)

    app.router.add_get("/bridge/health", health_handler)
    app.router.add_post("/bridge/message", message_handler)
    return app


async def _safe_dispatch(callback: InboundCallback, payload: dict[str, Any]) -> None:
    try:
        await callback(payload)
    except Exception as exc:
        logger.error("Bridged bot message dispatch failed: %s", exc)


async def start_bridge_server(
    on_inbound_message: InboundCallback,
) -> web.AppRunner | None:
    """Starts the aiohttp bridge listener inside the active asyncio loop."""
    if not config.BRIDGE_ENABLED:
        return None
    if not config.BRIDGE_SECRET:
        logger.warning("BRIDGE_ENABLED=true but BRIDGE_SECRET is empty; bridge disabled for safety.")
        return None

    web_app = create_bridge_app(on_inbound_message)
    runner = web.AppRunner(web_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=config.BRIDGE_HOST, port=config.BRIDGE_PORT)
    await site.start()
    logger.info("Bot-to-bot bridge listening on http://%s:%d", config.BRIDGE_HOST, config.BRIDGE_PORT)
    return runner


async def stop_bridge_server(runner: web.AppRunner | None) -> None:
    if runner is not None:
        await runner.cleanup()
        logger.info("Bot-to-bot bridge stopped.")


# ==============================================================================
# PEER OUTBOX POLLER (EVERY ~5s, ZERO OPEN PORTS REQUIRED)
# ==============================================================================
async def _peer_outbox_poll_loop(on_inbound_message: InboundCallback) -> None:
    last_error_log_mono = 0.0
    interval = max(2.0, config.PEER_BOT_POLL_INTERVAL_SECONDS)

    async with httpx.AsyncClient(timeout=8.0) as http:
        while True:
            try:
                cfg = get_peer_bridge_config()
                outbox_url = cfg.get("outbox_url") or ""
                secret = cfg.get("secret") or ""

                if outbox_url:
                    headers = {"X-Bridge-Secret": secret} if secret else {}
                    resp = await http.get(outbox_url, headers=headers)
                    if resp.status_code == 200:
                        data = resp.json()
                        raw_msgs = data.get("messages") if isinstance(data, dict) else None
                        if isinstance(raw_msgs, list) and raw_msgs:
                            logger.info(
                                "Peer outbox received %d raw item(s): %s",
                                len(raw_msgs),
                                str(raw_msgs)[:400],
                            )
                        payloads = parse_outbox_response(data)
                        for payload in payloads:
                            if is_allowed_bridge_chat(payload["chat_id"]):
                                logger.info(
                                    "Dispatching bridged bot msg: chat=%s sender=%s text=%r",
                                    payload["chat_id"],
                                    payload["sender_name"],
                                    payload["text"][:120],
                                )
                                asyncio.create_task(_safe_dispatch(on_inbound_message, payload))
                            else:
                                logger.warning(
                                    "Dropped bridged bot msg for unknown/disallowed chat_id=%s",
                                    payload["chat_id"],
                                )
                    else:
                        now_mono = time.monotonic()
                        if now_mono - last_error_log_mono >= 300.0:
                            logger.warning(
                                "Peer outbox poll returned HTTP %s (%s)",
                                resp.status_code,
                                outbox_url,
                            )
                            last_error_log_mono = now_mono
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                now_mono = time.monotonic()
                if now_mono - last_error_log_mono >= 300.0:
                    logger.warning("Peer outbox poll error: %s", exc)
                    last_error_log_mono = now_mono

            await asyncio.sleep(interval)


def start_peer_outbox_poller(on_inbound_message: InboundCallback) -> asyncio.Task:
    cfg = get_peer_bridge_config()
    if cfg.get("outbox_url"):
        logger.info(
            "Starting peer bot outbox poller (interval=%.1fs, url=%s)",
            config.PEER_BOT_POLL_INTERVAL_SECONDS,
            cfg["outbox_url"],
        )
    return asyncio.create_task(_peer_outbox_poll_loop(on_inbound_message))


async def stop_peer_outbox_poller(task: asyncio.Task | None) -> None:
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ==============================================================================
# OUTBOUND RELAY (EVELYN -> PEER BOT)
# ==============================================================================
async def notify_peer_bot(
    *,
    chat_id: int,
    chat_title: str,
    sender_id: int,
    sender_username: str,
    text: str,
) -> bool:
    """POSTs Evelyn's group message to PEER_BOT_WEBHOOK_URL (scoped strictly to PEER_BOT_CHAT_ID)."""
    cfg = get_peer_bridge_config()
    url = cfg.get("webhook_url") or ""
    if not url or not text.strip():
        return False

    # Privacy isolation: only relay messages from the configured peer bridge group
    allowed_chat_id = cfg.get("chat_id")
    if allowed_chat_id is not None and int(chat_id) != int(allowed_chat_id):
        return False

    headers = {"Content-Type": "application/json"}
    secret = cfg.get("secret") or ""
    if secret:
        headers["X-Bridge-Secret"] = secret

    payload = {
        "chat_id": chat_id,
        "chat_title": chat_title,
        "sender_name": "Evelyn the cutie~",
        "sender_username": sender_username,
        "sender_id": sender_id,
        "text": text,
    }
    try:
        async with httpx.AsyncClient(timeout=6.0) as http:
            resp = await http.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.warning(
                    "Peer bot webhook returned HTTP %s: %s",
                    resp.status_code,
                    resp.text[:200],
                )
                return False
            logger.info("Relayed Evelyn msg to peer bot -> HTTP %s", resp.status_code)
            return True
    except Exception as exc:
        logger.warning("Peer bot webhook POST failed: %s", exc)
        return False
