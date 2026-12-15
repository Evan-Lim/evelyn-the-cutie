"""Authenticated HTTP webhook bridge for direct bot-to-bot group communication.

Inbound:  POST /bridge/message  (Header: X-Bridge-Secret: <BRIDGE_SECRET>)
Health:   GET  /bridge/health
Outbound: Optional async POST to PEER_BOT_WEBHOOK_URL whenever Evelyn speaks in a group.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any, Awaitable, Callable

from aiohttp import web
import httpx

from core import config
from core.storage import load_groups

logger = logging.getLogger("evelyn.bridge")

InboundCallback = Callable[[dict[str, Any]], Awaitable[None]]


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

        # Normalize optional fields cleanly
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

        # Queue asynchronously so peer bot never blocks waiting on Gemini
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


async def notify_peer_bot(
    *,
    chat_id: int,
    chat_title: str,
    sender_id: int,
    sender_username: str,
    text: str,
) -> None:
    """Optional outbound relay: POSTs Evelyn's group message to PEER_BOT_WEBHOOK_URL."""
    url = config.PEER_BOT_WEBHOOK_URL
    if not url or not text.strip():
        return

    headers = {"Content-Type": "application/json"}
    if config.PEER_BOT_WEBHOOK_SECRET:
        headers["X-Bridge-Secret"] = config.PEER_BOT_WEBHOOK_SECRET

    payload = {
        "chat_id": chat_id,
        "chat_title": chat_title,
        "sender_name": "Evelyn",
        "sender_username": sender_username,
        "sender_id": sender_id,
        "text": text,
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            resp = await http.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.warning("Peer bot webhook returned HTTP %s", resp.status_code)
    except Exception as exc:
        logger.warning("Peer bot webhook POST failed: %s", exc)
