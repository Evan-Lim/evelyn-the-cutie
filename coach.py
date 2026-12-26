"""Evelyn Telegram Bot — Multi-Chat Entrypoint (systemd compatible: python coach.py)."""

from __future__ import annotations

import logging

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
)
from telegram.ext import Application, CommandHandler, MessageHandler, filters

from core import config
from core.bridge import (
    start_bridge_server,
    start_peer_outbox_poller,
    stop_bridge_server,
    stop_peer_outbox_poller,
)
from core.handlers_dm import (
    add_task_command,
    alias_command,
    bridge_command,
    clear_reminders_command,
    clear_tasks_command,
    done_task_command,
    groups_command,
    handle_private_message,
    help_command,
    list_reminders_command,
    quota_command,
    reset_dm_command,
    schedule_command,
    status_command,
    tasks_command,
)
from core.handlers_group import (
    groupinfo_command,
    handle_bridged_bot_message,
    handle_group_message,
)
from core.scheduler import exact_schedule_tick, random_progress_check
from core.storage import migrate_legacy_files

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
# Keep httpx at WARNING so the Telegram bot token URL is never logged to journalctl
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("evelyn")


async def post_init(app: Application) -> None:
    """Fetches bot identity and registers scoped command menus for Private vs Group chats."""
    bot_info = await app.bot.get_me()
    app.bot_data["bot_id"] = bot_info.id
    app.bot_data["bot_username"] = bot_info.username or ""
    logger.info("Authenticated as @%s (id=%s)", bot_info.username, bot_info.id)

    # Full command list visible in private chats
    await app.bot.set_my_commands(
        [
            BotCommand("help", "List all available commands"),
            BotCommand("status", "Show today's Autumn hours, steps, calendar, and tasks"),
            BotCommand("schedule", "List today's classes and calendar events"),
            BotCommand("tasks", "View today's daily tasks"),
            BotCommand("add", "Add daily task(s) for today"),
            BotCommand("done", "Check off a daily task by number or name"),
            BotCommand("cleartasks", "Clear all of today's daily tasks"),
            BotCommand("reminders", "View active custom check-in times"),
            BotCommand("clear", "Clear all custom check-in times"),
            BotCommand("alias", "Save a nickname or note for a group member"),
            BotCommand("groups", "List known group chats Evelyn can message"),
            BotCommand("bridge", "View or update peer bot bridge URL"),
            BotCommand("quota", "Check today's Gemini API usage"),
            BotCommand("reset", "Reset shared conversation memory for a fresh start"),
        ],
        scope=BotCommandScopeAllPrivateChats(),
    )

    # Minimal group-safe command list visible in group chats (hides Owner-only commands)
    await app.bot.set_my_commands(
        [
            BotCommand("help", "How to chat with Evelyn in this group"),
        ],
        scope=BotCommandScopeAllGroupChats(),
    )

    # Optional authenticated HTTP webhook bridge for direct bot-to-bot banter
    async def _on_bridged_message(payload: dict) -> None:
        await handle_bridged_bot_message(app.bot, app.bot_data, payload)

    app.bot_data["bridge_runner"] = await start_bridge_server(_on_bridged_message)
    app.bot_data["bridge_poller"] = start_peer_outbox_poller(_on_bridged_message)


async def post_shutdown(app: Application) -> None:
    """Cleanly stops the optional bot-to-bot HTTP bridge server and peer outbox poller."""
    await stop_peer_outbox_poller(app.bot_data.get("bridge_poller"))
    await stop_bridge_server(app.bot_data.get("bridge_runner"))


def build_application() -> Application:
    if not config.TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is missing. Check your .env file.")
    if config.LLM_PROVIDER == "openai" and not config.LLM_API_KEY:
        raise RuntimeError("LLM_API_KEY is missing for LLM_PROVIDER=openai. Check your .env file.")
    if config.LLM_PROVIDER != "openai" and not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing. Check your .env file.")

    migrate_legacy_files()

    app = (
        Application.builder()
        .token(config.TELEGRAM_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Shared /help & /start (routes cleanly by chat type)
    app.add_handler(CommandHandler("start", help_command))
    app.add_handler(CommandHandler("help", help_command))

    # Owner DM-only commands (blocked in groups by hard privacy firewall)
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("schedule", schedule_command))
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CommandHandler("add", add_task_command))
    app.add_handler(CommandHandler("done", done_task_command))
    app.add_handler(CommandHandler("cleartasks", clear_tasks_command))
    app.add_handler(CommandHandler("reminders", list_reminders_command))
    app.add_handler(CommandHandler("clear", clear_reminders_command))
    app.add_handler(CommandHandler("alias", alias_command))
    app.add_handler(CommandHandler("groups", groups_command))
    app.add_handler(CommandHandler("bridge", bridge_command))
    app.add_handler(CommandHandler("quota", quota_command))
    app.add_handler(CommandHandler("reset", reset_dm_command))

    # Group Owner utility command
    app.add_handler(CommandHandler("groupinfo", groupinfo_command))

    # Lane 1 & 3: Private DM text messages
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            handle_private_message,
        )
    )

    # Lane 2: Group & Supergroup messages (text + non-text media buffered cleanly)
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.COMMAND,
            handle_group_message,
        )
    )

    # Owner DM-only scheduled jobs (never target group chats)
    app.job_queue.run_repeating(exact_schedule_tick, interval=60, first=5)
    app.job_queue.run_repeating(
        random_progress_check, interval=config.TICK_INTERVAL_SECONDS, first=30
    )

    return app


def main() -> None:
    app = build_application()
    logger.info(
        "Evelyn is awake (provider=%s, model=%s, owner=%s, group_chime_in=%s). Press Ctrl+C to stop.",
        config.LLM_PROVIDER,
        config.ACTIVE_MODEL,
        config.OWNER_USER_ID,
        config.GROUP_CHIME_IN_ENABLED,
    )
    app.run_polling()


if __name__ == "__main__":
    main()
