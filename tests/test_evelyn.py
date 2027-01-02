"""Unit tests covering punctuation filter, group history coalescing, privacy firewall, quota, and triggers."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from core import bridge, config, handlers_dm, handlers_group, llm, prompts, storage
from core.quota import QuotaManager
from core.roleplay import RoleplayTracker


class TestCleanReplyAndBubbles(unittest.TestCase):
    def test_strips_emojis_dashes_semicolons_colons_and_markdown(self) -> None:
        raw = "Notice this: **really** great 😊🔥 — we can do this; trust me – meet at 8:30 PM or see https://example.com -- okay!"
        cleaned = llm.clean_reply(raw)
        self.assertNotIn("😊", cleaned)
        self.assertNotIn("🔥", cleaned)
        self.assertNotIn("\u2014", cleaned)
        self.assertNotIn("\u2013", cleaned)
        self.assertNotIn("--", cleaned)
        self.assertNotIn(";", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertIn("Notice this, really", cleaned)
        # Clock times and URLs keep their colons intact
        self.assertIn("8:30 PM", cleaned)
        self.assertIn("https://example.com", cleaned)

    def test_preserves_schedule_newlines_strips_headers(self) -> None:
        raw = "## Afternoon Plan\n2:00 PM - 3:00 PM: circuits review\n3:00 PM - 3:30 PM: break"
        cleaned = llm.clean_reply(raw)
        self.assertFalse(cleaned.startswith("#"))
        self.assertEqual(len(cleaned.splitlines()), 3)

    def test_split_bubbles_caps_and_cleans(self) -> None:
        raw = "wait seriously?? 😂 || okay hold on — tell me everything; right now || part 3 || part 4"
        bubbles = llm.split_bubbles(raw, max_bubbles=3)
        self.assertEqual(len(bubbles), 3)
        self.assertEqual(bubbles[0], "wait seriously??")
        self.assertNotIn(";", bubbles[1])
        self.assertNotIn("\u2014", bubbles[1])
        self.assertIn("part 3", bubbles[2])
        self.assertIn("part 4", bubbles[2])


class TestPronounsAndPersonaPrompts(unittest.TestCase):
    def test_owner_pronouns_are_she_her(self) -> None:
        # Ensure Evan is referred to as she/her, never he/him/his
        for text in (prompts.DM_SYSTEM_PROMPT, prompts.GROUP_SYSTEM_PROMPT):
            self.assertNotRegex(text, r"\b(him|his)\b")
            self.assertNotRegex(text, r"\bhe is\b")
        self.assertIn("she/her", prompts.DM_SYSTEM_PROMPT)
        self.assertIn("she/her", prompts.GROUP_SYSTEM_PROMPT)

    def test_english_only_roleplay_and_polished_bestie_rules_present(self) -> None:
        self.assertIn("Match the language", prompts.CORE_HUMAN_RULES)
        self.assertIn("Chinese", prompts.CORE_HUMAN_RULES)
        self.assertIn("Chinese", prompts.GROUP_SYSTEM_PROMPT)
        self.assertIn("Never act lazy", prompts.CORE_HUMAN_RULES)
        self.assertIn("never scold", prompts.CORE_HUMAN_RULES)
        self.assertIn("science stuff", prompts.CORE_HUMAN_RULES)
        self.assertIn("reading books", prompts.CORE_HUMAN_RULES)
        self.assertIn("coding a lot", prompts.CORE_HUMAN_RULES)
        self.assertIn("2 to 4", prompts.CORE_HUMAN_RULES)
        self.assertIn("formal C2-level English", prompts.CORE_HUMAN_RULES)
        self.assertIn("Poetic Grace", prompts.CORE_HUMAN_RULES)
        self.assertIn("never shows off", prompts.CORE_HUMAN_RULES)
        self.assertIn("factual depth", prompts.CORE_HUMAN_RULES)
        self.assertIn("No Tacked-On Ending Questions", prompts.CORE_HUMAN_RULES)
        self.assertIn("Never use colons in prose", prompts.CORE_HUMAN_RULES)
        self.assertIn("Roleplay rule", prompts.CORE_HUMAN_RULES)
        self.assertIn("go by Evie", prompts.CORE_HUMAN_RULES)
        self.assertIn("closest bestie", prompts.DM_SYSTEM_PROMPT)
        self.assertIn("closest bestie", prompts.GROUP_SYSTEM_PROMPT)
        self.assertIn("Never refer to Evan as a girlfriend", prompts.DM_SYSTEM_PROMPT)
        self.assertIn("Never refer to Evan as a girlfriend", prompts.GROUP_SYSTEM_PROMPT)
        self.assertNotIn("unspoken romantic", prompts.DM_SYSTEM_PROMPT.lower())
        self.assertIn("too unrealistic", prompts.GROUP_SYSTEM_PROMPT)
        self.assertIn("Late Night", prompts.CORE_HUMAN_RULES)
        self.assertIn("Morning", prompts.CORE_HUMAN_RULES)
        # Ensure scheduler also never uses girlfriend framing
        scheduler_src = Path(config.BASE_DIR / "core" / "scheduler.py").read_text(encoding="utf-8")
        self.assertNotIn("girlfriend", scheduler_src.lower())


class TestCrossChatRoutingAndBubbles(unittest.TestCase):
    def test_allows_up_to_five_bubbles_by_default(self) -> None:
        raw = "one || two || three || four || five || six"
        bubbles = llm.split_bubbles(raw)
        self.assertEqual(len(bubbles), 5)
        self.assertIn("five", bubbles[4])
        self.assertIn("six", bubbles[4])

    def test_routes_by_group_id_and_title_and_dual_targets(self) -> None:
        known = {
            "-100555": {"chat_id": -100555, "title": "Physics Gang"},
            "-100777": {"chat_id": -100777, "title": "Study Squad"},
        }
        raw = (
            "[[SEND:group:-100555]]\n"
            "hey guys!! || Evan says hi~\n"
            "[[SEND:dm]]\n"
            "sent it for you cutie~"
        )
        routed = llm.parse_routed_messages(
            raw,
            default_chat_id=config.OWNER_USER_ID,
            default_chat_type="dm",
            default_chat_label="DM",
            known_groups=known,
            allow_cross_chat=True,
        )
        self.assertEqual(len(routed), 2)
        self.assertEqual(routed[0][:3], (-100555, "group", "Group: Physics Gang"))
        self.assertEqual(routed[1][:3], (config.OWNER_USER_ID, "dm", "DM"))

        # Group title fallback
        routed_by_name = llm.parse_routed_messages(
            "[[SEND:Study Squad]]\nready to code!",
            default_chat_id=config.OWNER_USER_ID,
            default_chat_type="dm",
            default_chat_label="DM",
            known_groups=known,
            allow_cross_chat=True,
        )
        self.assertEqual(len(routed_by_name), 1)
        self.assertEqual(routed_by_name[0][:3], (-100777, "group", "Group: Study Squad"))

    def test_non_owner_cannot_redirect_to_dm_or_other_groups(self) -> None:
        known = {"-100555": {"chat_id": -100555, "title": "Physics Gang"}}
        raw = "[[SEND:dm]]\nsecret message"
        routed = llm.parse_routed_messages(
            raw,
            default_chat_id=-100555,
            default_chat_type="group",
            default_chat_label="Group: Physics Gang",
            known_groups=known,
            allow_cross_chat=False,
        )
        self.assertEqual(len(routed), 1)
        self.assertEqual(routed[0][0], -100555)
        self.assertEqual(routed[0][3], "secret message")

    def test_cross_chat_gate_blocks_accidental_sends_and_isolates_groups(self) -> None:
        known = {
            "-1005957350263": {"chat_id": -1005957350263, "title": "AI测试聊天区"},
            "-5203709899": {"chat_id": -5203709899, "title": "the space but its on telegram"},
        }
        # Normal casual DM chat and meta-questions MUST NOT enable cross-chat routing
        self.assertFalse(llm.wants_cross_chat_routing("wait connecting telegram directly to the outbox?", known, current_chat_id=5018698668))
        self.assertFalse(llm.wants_cross_chat_routing("heyyy how are you doing today", known, current_chat_id=5018698668))
        self.assertFalse(llm.wants_cross_chat_routing("why did you send this to the space group though", known, current_chat_id=5018698668))
        self.assertFalse(llm.wants_cross_chat_routing("don't randomly send to diff groups okie", known, current_chat_id=5018698668))

        # Explicit Owner requests (with any verb or short follow-up) MUST resolve to exact target
        self.assertEqual(
            llm.detect_explicit_cross_chat_target("in the space group teach darthstorm about log of numbers", known, current_chat_id=5018698668),
            (-5203709899, "group", "Group: the space but its on telegram"),
        )
        self.assertEqual(
            llm.detect_explicit_cross_chat_target("to darthstorm space group", known, current_chat_id=5018698668),
            (-5203709899, "group", "Group: the space but its on telegram"),
        )
        self.assertEqual(
            llm.detect_explicit_cross_chat_target("reply to wen feng in the ai group", known, current_chat_id=5018698668),
            (-1005957350263, "group", "Group: AI测试聊天区"),
        )
        self.assertEqual(
            llm.detect_explicit_cross_chat_target("reply to me in dm please", known, current_chat_id=-5203709899),
            (config.OWNER_USER_ID, "dm", "DM"),
        )
        self.assertTrue(llm.is_cross_chat_followup_send("haven't, send it again"))
        self.assertTrue(llm.is_cross_chat_followup_send("send it"))
        self.assertFalse(llm.is_cross_chat_followup_send("don't send it"))

        # Group A messages MUST NOT appear in Group B's other-chats background memory
        stream = [
            {"chat_id": 5018698668, "chat_type": "dm", "chat_label": "DM", "time_label": "6:00 PM", "speaker": "Evan", "role": "owner", "text": "my dm note"},
            {"chat_id": -5203709899, "chat_type": "group", "chat_label": "Group: the space", "time_label": "6:01 PM", "speaker": "DarthStorm", "role": "member", "text": "!tenshi laser gun"},
            {"chat_id": -1005957350263, "chat_type": "group", "chat_label": "Group: AI测试聊天区", "time_label": "6:02 PM", "speaker": "Evan", "role": "owner", "text": "hey evelyn"},
        ]
        ai_group_bg = llm.build_other_chats_memory(
            stream, current_chat_id=-1005957350263, current_chat_type="group"
        )
        self.assertIn("my dm note", ai_group_bg)
        self.assertNotIn("laser gun", ai_group_bg)

        dm_bg = llm.build_other_chats_memory(
            stream, current_chat_id=5018698668, current_chat_type="dm"
        )
        self.assertIn("laser gun", dm_bg)
        self.assertIn("hey evelyn", dm_bg)


class TestRoleplayTracker(unittest.TestCase):
    def test_off_by_default_activates_on_invite_and_exits_on_inactivity(self) -> None:
        tracker = RoleplayTracker(inactivity_seconds=600.0, max_non_rp_messages=3)
        # Off by default on normal chat (even with regular non-action parentheses)
        self.assertFalse(tracker.update("dm_1", "hey how are you (just checking)", now_mono=100.0))
        # Activates when user invites roleplay
        self.assertTrue(tracker.update("dm_1", "*hands you a coffee* let's roleplay!", now_mono=200.0))
        # Stays active for 1-2 normal messages within timeout
        self.assertTrue(tracker.update("dm_1", "thanks, where should we sit?", now_mono=220.0))
        self.assertTrue(tracker.update("dm_1", "by the window?", now_mono=240.0))
        # Auto-exits on 3rd consecutive normal message without RP cues
        self.assertFalse(tracker.update("dm_1", "anyway did you finish that book", now_mono=260.0))

    def test_exits_on_timeout_and_explicit_stop(self) -> None:
        tracker = RoleplayTracker(inactivity_seconds=600.0, max_non_rp_messages=3)
        self.assertTrue(tracker.update("dm_2", "(pokes your cheek) hi", now_mono=100.0))
        # Auto-exits after inactivity timeout
        self.assertFalse(tracker.update("dm_2", "hello?", now_mono=800.0))
        # Explicit stop exits immediately
        self.assertTrue(tracker.update("dm_2", "let's rp studying in a cafe", now_mono=900.0))
        self.assertFalse(tracker.update("dm_2", "okay stop roleplay", now_mono=910.0))


class TestGroupHistoryCoalescing(unittest.TestCase):
    def test_five_consecutive_messages_from_three_users_collapse_to_one_user_turn(self) -> None:
        messages = [
            {"time_label": "2:30 PM", "speaker": "Jason", "username": "jason_lim", "role": "member", "text": "anyone eating later", "reply_to": None},
            {"time_label": "2:31 PM", "speaker": "Evan", "username": "evan_l", "role": "owner", "text": "maybe at 7", "reply_to": {"speaker": "Jason", "snippet": "anyone eating later"}},
            {"time_label": "2:31 PM", "speaker": "Alex", "username": "alex_k", "role": "member", "text": "im down for ramen", "reply_to": None},
            {"time_label": "2:32 PM", "speaker": "Jason", "username": "jason_lim", "role": "member", "text": "ramen sounds solid", "reply_to": None},
            {"time_label": "2:32 PM", "speaker": "Evan", "username": "evan_l", "role": "owner", "text": "evelyn what do you think", "reply_to": None},
        ]
        history = llm.build_group_gemini_history(messages)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].role, "user")
        combined = history[0].parts[0].text
        self.assertIn("Jason (@jason_lim, member)", combined)
        self.assertIn("Evan (@evan_l, owner, she/her)", combined)
        self.assertIn("Alex (@alex_k, member)", combined)
        self.assertIn('replying to Jason: "anyone eating later"', combined)

    def test_shared_context_bridges_dm_and_group_with_valid_alternation(self) -> None:
        stream = [
            {"chat_label": "DM", "time_label": "3:00 PM", "speaker": "Evan", "username": "evan_l", "role": "owner", "text": "thinking of making a physics sim", "reply_to": None},
            {"chat_label": "DM", "time_label": "3:01 PM", "speaker": "Evelyn", "username": "evelyn_bot", "role": "evelyn", "text": "ooh yesss!! what kind?", "reply_to": None},
            {"chat_label": "Group: Study Squad", "time_label": "3:05 PM", "speaker": "Jason", "username": "jason_lim", "role": "member", "text": "hey what are we building tonight", "reply_to": None},
            {"chat_label": "Group: Study Squad", "time_label": "3:06 PM", "speaker": "Evan", "username": "evan_l", "role": "owner", "text": "evelyn tell him about my sim idea", "reply_to": None},
        ]
        history = llm.build_shared_gemini_history(stream)
        self.assertEqual([h.role for h in history], ["user", "model", "user"])
        self.assertIn("[DM | 3:00 PM | Evan (@evan_l, owner, she/her)]", history[0].parts[0].text)
        self.assertIn("[Group: Study Squad | 3:05 PM | Jason (@jason_lim, member)]", history[2].parts[0].text)
        self.assertIn("[Group: Study Squad | 3:06 PM | Evan (@evan_l, owner, she/her)]", history[2].parts[0].text)

    def test_leading_model_dropped_and_strict_alternation_preserved(self) -> None:
        messages = [
            {"time_label": "2:00 PM", "speaker": "Evelyn", "username": "evelynbot", "role": "evelyn", "text": "old orphan msg", "reply_to": None},
            {"time_label": "2:01 PM", "speaker": "Jason", "username": "jason_lim", "role": "member", "text": "hey", "reply_to": None},
            {"time_label": "2:02 PM", "speaker": "Alex", "username": "alex_k", "role": "member", "text": "yo", "reply_to": None},
            {"time_label": "2:03 PM", "speaker": "Evelyn", "username": "evelynbot", "role": "evelyn", "text": "hey guys", "reply_to": None},
            {"time_label": "2:04 PM", "speaker": "Evelyn", "username": "evelynbot", "role": "evelyn", "text": "whats up", "reply_to": None},
            {"time_label": "2:05 PM", "speaker": "Evan", "username": "evan_l", "role": "owner", "text": "not much", "reply_to": None},
        ]
        history = llm.build_group_gemini_history(messages)
        roles = [item.role for item in history]
        self.assertEqual(roles, ["user", "model", "user"])


class TestQuotaManager(unittest.IsolatedAsyncioTestCase):
    async def test_group_blocked_at_owner_reserve_while_dm_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qm = QuotaManager(
                Path(tmp) / "quota.json",
                daily_limit=10,
                owner_reserve=3,
                chime_in_daily_cap=5,
                rpm_soft_cap=100,
            )
            # First 5 calls: group_chime allowed
            for _ in range(5):
                self.assertTrue(await qm.acquire("group_chime", wait_for_rpm=False))
            # 6th call: chime-in blocked (hit chime_in_daily_cap=5), regular group allowed up to 7
            self.assertFalse(await qm.acquire("group_chime", wait_for_rpm=False))
            self.assertTrue(await qm.acquire("group", wait_for_rpm=False))
            self.assertTrue(await qm.acquire("group", wait_for_rpm=False))
            # Now at 7/10 (remaining 3 = owner_reserve) -> group MUST be blocked
            self.assertFalse(await qm.acquire("group", wait_for_rpm=False))
            # Owner DM MUST still pass for the remaining 3 calls
            for _ in range(3):
                self.assertTrue(await qm.acquire("dm", wait_for_rpm=False))
            # Now at 10/10 -> DM also blocked
            self.assertFalse(await qm.acquire("dm", wait_for_rpm=False))


class TestPrivacyFirewallAndGroupTriggers(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        handlers_group.reset_group_runtime()

    def test_group_handler_module_does_not_import_supabase_or_dm_storage(self) -> None:
        src = Path(handlers_group.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module)
                for alias in node.names:
                    imported.add(alias.name)
        for forbidden in (
            "core.supabase_client",
            "supabase_client",
            "fetch_autumn_data",
            "load_dm_history",
            "load_daily_tasks",
            "load_reminders",
        ):
            self.assertNotIn(forbidden, imported)

    async def test_group_non_text_sticker_buffered_without_crashing_or_calling_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                patch.object(config, "DATA_DIR", tmp_path),
                patch.object(config, "CHATS_DIR", tmp_path / "chats"),
                patch.object(config, "SHARED_STREAM_FILE", tmp_path / "chats" / "shared_stream.json"),
                patch.object(config, "GROUPS_FILE", tmp_path / "groups.json"),
                patch.object(config, "USERS_FILE", tmp_path / "users.json"),
                patch("core.handlers_group.ask_group_gemini", new_callable=AsyncMock) as mock_gemini,
            ):
                update = MagicMock()
                update.effective_chat.id = -100999
                update.effective_chat.type = "group"
                update.effective_chat.title = "Friends"
                update.effective_user.id = 555
                update.effective_user.is_bot = False
                update.effective_user.first_name = "Maya"
                update.effective_user.username = "maya_t"
                update.message.text = None
                update.message.caption = None
                update.message.sticker = MagicMock()
                update.message.reply_to_message = None

                context = MagicMock()
                context.bot_data = {"bot_id": 111111, "bot_username": "evelyn_bot"}

                await handlers_group.handle_group_message(update, context)
                mock_gemini.assert_not_called()
                buffered = storage.load_shared_messages()
                self.assertEqual(len(buffered), 1)
                self.assertEqual(buffered[0]["text"], "[sent a sticker]")
                self.assertEqual(buffered[0]["chat_label"], "Group: Friends")

    async def test_unauthorized_private_dm_is_ignored_silently(self) -> None:
        with (
            patch.object(config, "ALLOW_OTHER_DMS", False),
            patch("core.handlers_dm.ask_dm_gemini", new_callable=AsyncMock) as mock_gemini,
            patch("core.handlers_dm.fetch_autumn_data", new_callable=AsyncMock) as mock_autumn,
        ):
            update = MagicMock()
            update.effective_chat.id = 777777
            update.effective_chat.type = "private"
            update.effective_user.id = 777777
            update.effective_user.is_bot = False
            update.message.text = "hi who is this"
            update.message.reply_text = AsyncMock()

            context = MagicMock()
            await handlers_dm.handle_private_message(update, context)

            mock_gemini.assert_not_called()
            mock_autumn.assert_not_called()
            update.message.reply_text.assert_not_called()

    async def test_group_message_never_calls_fetch_autumn_data_and_buffers_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                patch.object(config, "DATA_DIR", tmp_path),
                patch.object(config, "CHATS_DIR", tmp_path / "chats"),
                patch.object(config, "SHARED_STREAM_FILE", tmp_path / "chats" / "shared_stream.json"),
                patch.object(config, "GROUPS_FILE", tmp_path / "groups.json"),
                patch.object(config, "USERS_FILE", tmp_path / "users.json"),
                patch.object(config, "GROUP_CHIME_IN_ENABLED", False),
                patch("core.supabase_client.fetch_autumn_data", new_callable=AsyncMock) as mock_autumn,
                patch("core.handlers_group.ask_group_gemini", new_callable=AsyncMock) as mock_gemini,
            ):
                update = MagicMock()
                update.effective_chat.id = -100123456
                update.effective_chat.type = "supergroup"
                update.effective_chat.title = "Physics Gang"
                update.effective_user.id = 987654321
                update.effective_user.is_bot = False
                update.effective_user.first_name = "Jason"
                update.effective_user.username = "jason_lim"
                update.message.text = "anyone grabbing dinner at 7?"
                update.message.caption = None
                update.message.reply_to_message = None
                update.message.message_id = 42

                context = MagicMock()
                context.bot_data = {"bot_id": 111111, "bot_username": "evelyn_bot"}

                await handlers_group.handle_group_message(update, context)

                mock_autumn.assert_not_called()
                mock_gemini.assert_not_called()

                buffered = storage.load_shared_messages()
                self.assertEqual(len(buffered), 1)
                self.assertEqual(buffered[0]["speaker"], "Jason")
                self.assertEqual(buffered[0]["role"], "member")
                self.assertEqual(buffered[0]["chat_label"], "Group: Physics Gang")

    async def test_owner_only_status_command_blocked_in_group(self) -> None:
        with patch("core.handlers_dm.fetch_autumn_data", new_callable=AsyncMock) as mock_autumn:
            update = MagicMock()
            update.effective_chat.id = -100123456
            update.effective_chat.type = "supergroup"
            update.effective_user.id = 987654321
            update.effective_user.is_bot = False
            update.message.reply_text = AsyncMock()

            context = MagicMock()
            await handlers_dm.status_command(update, context)

            mock_autumn.assert_not_called()
            update.message.reply_text.assert_awaited_once_with("that one only works in private chat")

    def test_trigger_rules_mention_name_reply_followup_and_chime_in(self) -> None:
        rt = {"last_reply_mono": 0.0, "last_target_user_id": None, "consecutive_followups": 0}
        # Mention triggers
        trig, chime = handlers_group.decide_group_trigger(
            text="hey @evelyn_bot thoughts?",
            sender_id=999,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=None,
            runtime=rt,
            now_mono=1000.0,
        )
        self.assertEqual((trig, chime), ("mention", False))

        # Name call triggers
        trig, chime = handlers_group.decide_group_trigger(
            text="wait evie what do you think",
            sender_id=999,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=None,
            runtime=rt,
            now_mono=1000.0,
        )
        self.assertEqual((trig, chime), ("name", False))

        # Active human participation triggers on normal human message (respecting cooldown)
        trig, chime = handlers_group.decide_group_trigger(
            text="this rain in KL is actually insane today",
            sender_id=999,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=None,
            runtime=rt,
            now_mono=2000.0,
            can_chime_quota=True,
        )
        self.assertEqual((trig, chime), ("chime_in", True))

        # Blocked during short cooldown right after a previous reply
        rt_recent = {"last_reply_mono": 1998.0, "last_target_user_id": 888, "consecutive_followups": 0}
        trig, chime = handlers_group.decide_group_trigger(
            text="haha nice",
            sender_id=999,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=None,
            runtime=rt_recent,
            now_mono=2000.0,
            can_chime_quota=True,
        )
        self.assertEqual((trig, chime), (None, False))

    def test_bots_can_banter_with_silent_anti_runaway_caps(self) -> None:
        rt = handlers_group._get_group_runtime(-100777)

        # Turn 1: another bot talks (even without mentioning Evelyn) -> allowed
        trig, chime = handlers_group.decide_group_trigger(
            text="Matthias is being silly again while Evan is awesome!",
            sender_id=222,
            sender_is_bot=True,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=None,
            runtime=rt,
            now_mono=1000.0,
            can_chime_quota=True,
        )
        self.assertEqual((trig, chime), ("bot_banter", True))

        # Simulate reply 1 at t=1000
        rt["last_reply_mono"] = 1000.0
        rt["last_bot_reply_mono"] = 1000.0
        rt["consecutive_bot_replies"] = 1
        rt["bot_reply_timestamps"].append(1000.0)

        # Too fast (<30s cooldown) -> silently blocked
        trig, _ = handlers_group.decide_group_trigger(
            text="hey evelyn reply fast",
            sender_id=222,
            sender_is_bot=True,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=111,
            runtime=rt,
            now_mono=1010.0,
            can_chime_quota=True,
        )
        self.assertIsNone(trig)

        # After 30s -> turn 2 allowed
        trig, _ = handlers_group.decide_group_trigger(
            text="hey evelyn what do you think",
            sender_id=222,
            sender_is_bot=True,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=111,
            runtime=rt,
            now_mono=1040.0,
            can_chime_quota=True,
        )
        self.assertEqual(trig, "reply_to_bot")

        # Turn 3 without a human in between -> silently blocked (anti-runaway!)
        rt["last_reply_mono"] = 1040.0
        rt["last_bot_reply_mono"] = 1040.0
        rt["consecutive_bot_replies"] = 2
        rt["bot_reply_timestamps"].append(1040.0)
        trig, _ = handlers_group.decide_group_trigger(
            text="evelyn keep going forever!",
            sender_id=222,
            sender_is_bot=True,
            bot_id=111,
            bot_username="evelyn_bot",
            reply_to_user_id=111,
            runtime=rt,
            now_mono=1200.0,
            can_chime_quota=True,
        )
        self.assertIsNone(trig)


class TestBotBridgeWebhook(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_health_auth_and_dispatch(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        received: list[dict] = []

        async def _cb(payload: dict) -> None:
            received.append(payload)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            groups_file = tmp_path / "groups.json"
            groups_file.write_text(
                '{"-1005957350263": {"chat_id": -1005957350263, "title": "AI Group"}}',
                encoding="utf-8",
            )
            with patch.object(config, "GROUPS_FILE", groups_file):
                app = bridge.create_bridge_app(_cb, secret="super_secret_123")
                async with TestClient(TestServer(app)) as client:
                    # 1) Health check
                    r_health = await client.get("/bridge/health")
                    self.assertEqual(r_health.status, 200)

                    # 2) Missing/wrong secret -> 401
                    r_unauth = await client.post(
                        "/bridge/message",
                        headers={"X-Bridge-Secret": "wrong"},
                        json={"chat_id": -1005957350263, "sender_name": "BigFish", "text": "hi"},
                    )
                    self.assertEqual(r_unauth.status, 401)

                    # 3) Unknown group -> 403
                    r_unknown = await client.post(
                        "/bridge/message",
                        headers={"X-Bridge-Secret": "super_secret_123"},
                        json={"chat_id": -1009999999, "sender_name": "BigFish", "text": "hi"},
                    )
                    self.assertEqual(r_unknown.status, 403)

                    # 4) Valid group & secret -> 202 and dispatched
                    r_ok = await client.post(
                        "/bridge/message",
                        headers={"X-Bridge-Secret": "super_secret_123"},
                        json={
                            "chat_id": -1005957350263,
                            "sender_name": "大肥鱼",
                            "sender_username": "bigfish121_bot",
                            "text": "hello evelyn!",
                        },
                    )
                    self.assertEqual(r_ok.status, 202)
                    await asyncio.sleep(0.05)
                    self.assertEqual(len(received), 1)
                    self.assertEqual(received[0]["sender_name"], "大肥鱼")
                    self.assertEqual(received[0]["chat_id"], -1005957350263)

    async def test_outbox_parser_coalescing_override_and_chat_isolation(self) -> None:
        raw_outbox = {
            "ok": True,
            "service": "dafiyu-bridge",
            "chat_id": -1005957350263,
            "sender_name": "大肥鱼",
            "sender_username": "bigfish121_bot",
            "messages": [
                "哼，Matthias 就是个坏叔叔！",
                {"text": "而 Evan 是美丽姐姐！", "message_id": 777},
            ],
        }
        parsed = bridge.parse_outbox_response(raw_outbox)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["chat_id"], -1005957350263)
        self.assertEqual(parsed[0]["sender_name"], "大肥鱼")
        self.assertEqual(parsed[0]["message_id"], 777)
        self.assertIn("Matthias", parsed[0]["text"])
        self.assertIn("Evan", parsed[0]["text"])

        # Live URL override & strict chat_id isolation
        with tempfile.TemporaryDirectory() as tmp:
            override_file = Path(tmp) / "bridge_override.json"
            with patch.object(config, "BRIDGE_OVERRIDE_FILE", override_file):
                updated = bridge.set_peer_bridge_override(
                    "https://example-new.trycloudflare.com/bridge/outbox",
                    secret="abc123",
                    chat_id=-1005957350263,
                )
                self.assertEqual(updated["outbox_url"], "https://example-new.trycloudflare.com/bridge/outbox")
                self.assertEqual(updated["webhook_url"], "https://example-new.trycloudflare.com/bridge/message")

                # Different group MUST NOT relay to peer bot
                relayed = await bridge.notify_peer_bot(
                    chat_id=-5203709899,
                    chat_title="the space",
                    sender_id=111,
                    sender_username="evelyn_bot",
                    text="private group chat",
                )
                self.assertFalse(relayed)


class TestOpenAICompatibleProvider(unittest.TestCase):
    def test_build_openai_messages_maps_roles_and_merges_cleanly(self) -> None:
        from google.genai import types

        prior = [
            types.Content(role="user", parts=[types.Part.from_text(text="hi")]),
            types.Content(role="model", parts=[types.Part.from_text(text="heyyy~")]),
        ]
        msgs = llm.build_openai_messages("SYS", prior, "how are you")
        self.assertEqual(
            msgs,
            [
                {"role": "system", "content": "SYS"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "heyyy~"},
                {"role": "user", "content": "how are you"},
            ],
        )

    def test_call_openai_chat_sync_parses_content(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "choices": [{"message": {"role": "assistant", "content": "hiii~ || missed you!"}}]
        }
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.return_value = mock_resp

        with (
            patch.object(config, "LLM_API_KEY", "sk-test-key"),
            patch.object(config, "LLM_BASE_URL", "https://hollowapi.cv/v1"),
            patch.object(config, "LLM_MODEL", "gpt-6.2-sol"),
            patch("core.llm.httpx.Client", return_value=mock_client),
        ):
            out = llm._call_openai_chat_sync(
                [{"role": "user", "content": "hi"}],
                reasoning_effort="high",
            )
            self.assertEqual(out, "hiii~ || missed you!")
            sent_payload = mock_client.__enter__.return_value.post.call_args.kwargs["json"]
            self.assertEqual(sent_payload.get("reasoning_effort"), "high")

    def test_should_think_longer_triggers_on_explicit_or_scientific_prompts(self) -> None:
        self.assertFalse(llm.should_think_longer("hii"))
        self.assertFalse(llm.should_think_longer("just had lunch, how are you?"))
        self.assertTrue(llm.should_think_longer("think longer about this one"))
        self.assertTrue(llm.should_think_longer("why does thermal noise equal kTB in circuits?"))
        self.assertTrue(llm.should_think_longer("derive the Laplace transform of sin(wt)"))
        self.assertTrue(llm.should_think_longer("仔细想想为什么量子纠缠不能超光速传信息？"))

    def test_gemini_fallback_sets_flag_and_sends_notice_only_on_fallback(self) -> None:
        # 1) Primary OpenAI succeeds -> used_gemini_fallback is False, send_bubbles sends ONLY main message
        with (
            patch.object(config, "LLM_PROVIDER", "openai"),
            patch.object(config, "LLM_MODEL", "gpt-6.2-sol"),
            patch.object(config, "GEMINI_API_KEY", "test-gemini-key"),
            patch.object(config, "GEMINI_MODEL", "gemini-3.5-flash-lite"),
            patch("core.llm._call_openai_chat_sync", return_value="Primary polished reply."),
            patch("core.llm._call_gemini_chat_sync") as mock_gem,
        ):
            primary = llm._generate_chat_reply_sync(
                system_instruction="SYS",
                prior_history=[],
                current_prompt="hello",
            )
            self.assertEqual(primary, "Primary polished reply.")
            self.assertFalse(primary.used_gemini_fallback)
            mock_gem.assert_not_called()

        bot_primary = MagicMock()
        bot_primary.send_message = AsyncMock()
        bot_primary.send_chat_action = AsyncMock()
        sent_p = asyncio.run(llm.send_bubbles(bot_primary, 123, primary))
        self.assertEqual(sent_p, "Primary polished reply.")
        self.assertEqual(bot_primary.send_message.await_count, 1)
        self.assertEqual(bot_primary.send_message.await_args_list[0].kwargs["text"], "Primary polished reply.")

        # 2) Primary OpenAI fails -> falls back to Gemini -> used_gemini_fallback is True -> sends notice BEFORE main message
        with (
            patch.object(config, "LLM_PROVIDER", "openai"),
            patch.object(config, "LLM_MODEL", "gpt-6.2-sol"),
            patch.object(config, "GEMINI_API_KEY", "test-gemini-key"),
            patch.object(config, "GEMINI_MODEL", "gemini-3.5-flash-lite"),
            patch("core.llm._call_openai_chat_sync", side_effect=RuntimeError("503 upstream error")),
            patch("core.llm._call_gemini_chat_sync", return_value="Fallback Gemini reply.") as mock_gem,
        ):
            fallback = llm._generate_chat_reply_sync(
                system_instruction="SYS",
                prior_history=[],
                current_prompt="hello",
            )
            self.assertEqual(fallback, "Fallback Gemini reply.")
            self.assertTrue(fallback.used_gemini_fallback)
            mock_gem.assert_called_once()

        bot_fb = MagicMock()
        bot_fb.send_message = AsyncMock()
        bot_fb.send_chat_action = AsyncMock()
        sent_fb = asyncio.run(llm.send_bubbles(bot_fb, 123, fallback, reply_to_message_id=99))
        self.assertEqual(sent_fb, "Fallback Gemini reply.")
        self.assertEqual(bot_fb.send_message.await_count, 2)
        first_msg = bot_fb.send_message.await_args_list[0].kwargs
        second_msg = bot_fb.send_message.await_args_list[1].kwargs
        self.assertIn("Fell back to Gemini", first_msg["text"])
        self.assertEqual(first_msg.get("reply_to_message_id"), 99)
        self.assertEqual(second_msg["text"], "Fallback Gemini reply.")
        self.assertNotIn("reply_to_message_id", second_msg)

    def test_openai_retries_transient_429_before_succeeding(self) -> None:
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.headers = {"Retry-After": "1"}
        resp_429.text = '{"error":"rate limited"}'

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.headers = {}
        resp_200.json.return_value = {
            "choices": [{"message": {"role": "assistant", "content": "Recovered on retry."}}]
        }

        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.side_effect = [resp_429, resp_200]

        with (
            patch.object(config, "LLM_API_KEY", "sk-test-key"),
            patch.object(config, "LLM_BASE_URL", "https://hollowapi.cv/v1"),
            patch.object(config, "LLM_MODEL", "gpt-6.2-sol"),
            patch("core.llm.httpx.Client", return_value=mock_client),
            patch("core.llm.time.sleep") as mock_sleep,
        ):
            out = llm._call_openai_chat_sync([{"role": "user", "content": "hi"}])
            self.assertEqual(out, "Recovered on retry.")
            self.assertEqual(mock_client.__enter__.return_value.post.call_count, 2)
            mock_sleep.assert_called_once()

    def test_shared_history_enforces_char_budget(self) -> None:
        long_msgs = []
        for i in range(20):
            long_msgs.append(
                {
                    "time_label": "10:00 PM",
                    "chat_label": "DM",
                    "speaker": "Evan" if i % 2 == 0 else "Evelyn",
                    "role": "owner" if i % 2 == 0 else "evelyn",
                    "text": ("x" * 500) + f"_{i}",
                    "reply_to": None,
                }
            )
        history = llm.build_shared_gemini_history(long_msgs, max_chars=2500)
        total_chars = sum(len(item.parts[0].text) for item in history)
        self.assertLess(total_chars, 4000)
        self.assertIn("_19", history[-1].parts[0].text)


class TestLegacyMigration(unittest.TestCase):
    def test_migrates_legacy_files_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "evelyn_memory.json").write_text("[]", encoding="utf-8")
            (base / "evelyn_state.json").write_text('{"last_anchor_dates": {}}', encoding="utf-8")
            with (
                patch.object(config, "BASE_DIR", base),
                patch.object(config, "DATA_DIR", base / "data"),
                patch.object(config, "CHATS_DIR", base / "data" / "chats"),
                patch.object(config, "TASKS_FILE", base / "data" / "daily_tasks.json"),
                patch.object(config, "REMINDERS_FILE", base / "data" / "reminders.json"),
                patch.object(config, "STATE_FILE", base / "data" / "state.json"),
                patch.object(config, "LEGACY_HISTORY_FILE", base / "evelyn_memory.json"),
                patch.object(config, "LEGACY_TASKS_FILE", base / "evelyn_daily_tasks.json"),
                patch.object(config, "LEGACY_REMINDERS_FILE", base / "evelyn_reminders.json"),
                patch.object(config, "LEGACY_STATE_FILE", base / "evelyn_state.json"),
            ):
                migrated = storage.migrate_legacy_files()
                self.assertEqual(len(migrated), 2)
                self.assertTrue((base / "data" / "chats" / f"dm_{config.OWNER_USER_ID}.json").exists())
                self.assertTrue((base / "data" / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
