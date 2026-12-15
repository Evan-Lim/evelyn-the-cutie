# Evelyn (`evelyn-the-cutie`)

A modular, multi-chat Telegram bot powered by Google Gemini (`gemini-3.5-flash-lite`). Evelyn holds natural, varied-length human conversations across both private DMs and Telegram group chats with shared cross-chat memory, free-tier quota protection, optional read-only Autumn Supabase context in private DM, and a strict privacy firewall for groups.

## Key Features

- **Unified Cross-Chat Context:** Shares one rolling chronological conversation window across your private DM and group chats (tagged by chat and speaker) so conversations continue seamlessly anywhere.
- **Multi-User Group Differentiation:** Tracks participants in `data/users.json` (with custom `/alias` nicknames and notes), tags speaker names, usernames, roles, and reply-to snippets, and coalesces consecutive user messages into strictly alternating Gemini turns.
- **Smart Group Triggers & Occasional Chime-Ins:** Buffers all group messages (including stickers/media) with zero API calls; replies on `@mention`, direct replies, name calls (`Evelyn` / `Evie`), active follow-ups, and optional low-frequency unprompted chime-ins with `SKIP` opt-out.
- **Cross-Chat Message Routing (Owner Only):** From DM or a group, the Owner can ask Evelyn to send a message to a specific known group (or Evelyn can choose to reply in DM/group). Non-owner group members are locked strictly to the current group.
- **Hard Privacy Firewall:** Group handlers never import or query Autumn Supabase tables (`study_ledger`, `steps_ledger`, `calendar_events_cache`, `daily_notes`), daily tasks, or reminders. Owner-only commands are hidden from group menus and blocked in groups.
- **Free-Tier Quota Guard:** Enforces a sliding-window 12 RPM soft cap and 500 RPD daily limit (Pacific Time reset) with the final 100 RPD hard-reserved exclusively for Owner DM.
- **Roleplay-on-Invite with Auto-Exit:** Stays off by default during normal chat, activates when invited, and automatically exits after 10 minutes of inactivity, 3 consecutive normal messages, or an explicit stop.
- **Natural Multi-Bubble Texting:** Supports 1 to 5 consecutive short Telegram bubbles (`||`) with typing indicators and automatic stripping of emojis, em/en-dashes, semicolons, and markdown formatting.

## Commands

| Command | Scope | Description |
| --- | --- | --- |
| `/start`, `/help` | DM & Groups | Full command list in Owner DM; group-safe usage hint in groups |
| `/status` | Owner DM | Live Autumn study hours, steps, today's calendar, and daily tasks |
| `/schedule` | Owner DM | Today's classes and calendar events from Autumn |
| `/tasks`, `/add`, `/done`, `/cleartasks` | Owner DM | Manage today's self-set local daily tasks |
| `/reminders`, `/clear` | Owner DM | View or clear custom check-in times |
| `/alias <@user\|id> <name> [\| note]` | Owner DM | Save a friendly nickname and optional note for a group member |
| `/groups` | Owner DM | List known group chats Evelyn can message |
| `/quota` | Owner DM | Check today's Gemini API usage (DM vs. Group breakdown) |
| `/reset` | Owner DM | Clear shared conversation memory for a fresh start |
| `/groupinfo` | Group (Owner only) | Print the current group's `chat_id` for `ALLOWED_GROUP_IDS` |

## Project Structure

```text
evelyn-the-cutie/
├── coach.py                 # Entrypoint: Application setup, scoped commands, handlers, job queue
├── requirements.txt         # Python dependencies
├── .env.example             # Environment variable template
├── core/
│   ├── config.py            # .env loading, timezones, quota limits, paths
│   ├── prompts.py           # Private DM and group chat persona prompts
│   ├── storage.py           # Atomic JSON persistence (shared stream, users, groups, tasks, reminders, state)
│   ├── quota.py             # Sliding-window RPM & daily RPD quota manager with Owner reserve
│   ├── roleplay.py          # Per-chat roleplay mode tracker with inactivity auto-exit
│   ├── supabase_client.py   # Read-only Autumn Supabase client (Owner DM only)
│   ├── llm.py               # Gemini client wrapper, history coalescing, reply filter, multi-bubble & cross-chat router
│   ├── handlers_dm.py       # Owner DM handler and Owner-only commands
│   ├── handlers_group.py    # Group passive buffering, triggers, chime-ins, and group-safe commands
│   └── scheduler.py         # Owner DM-only scheduled check-ins and reminders
└── tests/
    └── test_evelyn.py       # Unit test suite
```

## Setup

1. **Configure environment variables:**
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
   Fill in `GEMINI_API_KEY`, `TELEGRAM_TOKEN`, `OWNER_USER_ID`, and optional Supabase/group settings in `.env`.

2. **Install dependencies:**
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```

3. **Run tests:**
   ```bash
   ./venv/bin/python -m unittest discover -s tests -v
   ```

4. **Run locally:**
   ```bash
   ./venv/bin/python coach.py
   ```

## Telegram Group Setup (`@BotFather`)

To allow Evelyn to read group context and respond to her name or chime in naturally:
1. Open `@BotFather` -> `/mybots` -> select your bot -> **Bot Settings** -> **Allow Groups?** -> **Turn groups on**.
2. **Bot Settings** -> **Group Privacy** -> **Turn off** (disable Privacy Mode).
3. If the bot was already in a group before disabling Privacy Mode, remove and re-add it so Telegram refreshes message visibility.

## Bot-to-Bot Webhook Bridge (Optional)

Because Telegram's Bot API hides messages between bots server-side, Evelyn includes an optional authenticated HTTP webhook bridge (`core/bridge.py`) so trusted peer bots in the same group can exchange messages directly while still enforcing Evelyn's silent anti-runaway limits (max 2 consecutive bot replies per human turn, 30s cooldown, max 6/hour).

- **Inbound endpoint:** `POST /bridge/message` with header `X-Bridge-Secret: <BRIDGE_SECRET>` and JSON `{"chat_id": -100..., "sender_name": "PeerBot", "text": "hello!"}`
- **Health endpoint:** `GET /bridge/health`
- **Outbound relay:** Set `PEER_BOT_WEBHOOK_URL` in `.env` so Evelyn automatically POSTs her group replies to the peer bot as well.
