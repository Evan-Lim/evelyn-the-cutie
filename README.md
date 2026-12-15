# Evelyn (`evelyn-the-cutie`)

A modular, multi-chat Telegram bot powered by Google Gemini (`gemini-3.5-flash-lite`) with shared cross-chat conversation memory across private DMs and group chats, free-tier quota protection, optional read-only Autumn Supabase integration in Owner DM, and a strict privacy firewall for group chats.

## Project Structure

- `coach.py` — Entrypoint (`Application` setup, scoped command registration, handlers, job queue, polling)
- `core/config.py` — Environment loading (`.env`), timezones, quota limits, and paths
- `core/prompts.py` — Persona and behavioral prompts for private DM and group chats
- `core/storage.py` — Atomic JSON persistence for shared chat stream, user registry, group directory, tasks, reminders, and state
- `core/quota.py` — Sliding-window RPM soft cap and daily RPD tracker with Owner DM reserve
- `core/roleplay.py` — Per-chat roleplay mode tracker with automatic inactivity exit
- `core/supabase_client.py` — Read-only Autumn Supabase reader (Owner DM only)
- `core/llm.py` — Gemini wrapper, strict history alternation coalescing, punctuation filter, multi-bubble sender, and cross-chat router
- `core/handlers_dm.py` — Owner DM message handler and Owner-only slash commands
- `core/handlers_group.py` — Group passive buffering, triggers, optional chime-ins, and group-safe commands
- `core/scheduler.py` — Owner DM-only scheduled check-ins and reminders
- `tests/test_evelyn.py` — Unit tests

## Setup

1. Copy `.env.example` to `.env` and fill in your credentials (`chmod 600 .env`).
2. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```
3. Run tests:
   ```bash
   ./venv/bin/python -m unittest discover -s tests -v
   ```
4. Start the bot:
   ```bash
   ./venv/bin/python coach.py
   ```
