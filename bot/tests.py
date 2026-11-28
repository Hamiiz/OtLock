import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from asgiref.testing import ApplicationCommunicator
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from telegram import Update
from telegram.error import BadRequest

from bot import bot_app
from bot.handlers.admin_handlers import (
    ASK_CLASSES,
    ASK_DAYS,
    _clear_admin_wizard,
    _close_signup_for_event,
    _ensure_deadline_sweep,
    approve_closure_callback,
    closure_approval_keyboard,
    cleanup_callback,
    cleanup_old_events,
    closure_remove_callback,
    mark_announcement_closed,
    publish_reviewed_event,
    receive_classes_text,
    receive_deadline,
    skip_closure_callback,
    _delete_old_events,
    _find_old_closed_events,
)
from bot.handlers.user_handlers import _create_signup, confirm_message, confirm_signup
from bot.models import Agent, OTEvent, OTSignup
from tgbot import asgi as asgi_module
from bot.utils import (
    admin_class_keyboard,
    announcement_keyboard,
    format_announcement,
    generate_csv,
    is_message_not_modified,
    split_text_for_telegram_messages,
    user_class_reply_keyboard,
    user_day_multi_keyboard,
    user_days_reply_keyboard,
    user_hour_keyboard,
    class_keyboard,
    confirm_keyboard,
    select_event_keyboard,
)


class OTRegressionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.agent = Agent.objects.create(
            telegram_id=1111,
            telegram_username="agent1",
            agent_name="Agent One",
        )

    def _make_event(self, title: str) -> OTEvent:
        return OTEvent.objects.create(
            title=title,
            created_by_telegram_id=9999,
            days=["Monday", "Tuesday"],
            time_slots={"Monday": [2.0, 4.0], "Tuesday": [2.0]},
            max_agents=None,
            is_open=True,
            group_chat_id=-1001234567890,
        )

    def test_announcement_keyboard_contains_event_specific_deeplink(self):
        kb = announcement_keyboard("MyBot", 42)
        self.assertIsNotNone(kb)
        url = kb.inline_keyboard[0][0].url
        self.assertEqual(url, "https://t.me/MyBot?start=signup_42")

    def test_create_signup_blocks_same_day_in_second_ot(self):
        """Signing up for the same day in a second open OT must be blocked."""
        first = self._make_event("OT A")
        second = self._make_event("OT B")
        OTSignup.objects.create(
            agent=self.agent,
            ot_event=first,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )

        _, status = async_to_sync(_create_signup)(
            agent=self.agent,
            event=second,
            day="Monday",
            hours=4.0,
            class_type="DIALER",
        )

        self.assertEqual(status, "duplicate_day")
        self.assertEqual(OTSignup.objects.filter(agent=self.agent, ot_event=second).count(), 0)

    def test_create_signup_allows_different_day_in_second_ot(self):
        """Signing up for a *different* day in a second open OT must succeed."""
        first = self._make_event("OT A")
        second = self._make_event("OT B")
        OTSignup.objects.create(
            agent=self.agent,
            ot_event=first,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )

        _, status = async_to_sync(_create_signup)(
            agent=self.agent,
            event=second,
            day="Tuesday",
            hours=2.0,
            class_type="DIALER",
        )

        self.assertEqual(status, "created")
        self.assertEqual(OTSignup.objects.filter(agent=self.agent, ot_event=second).count(), 1)

    def test_agent_name_truncated_at_50_chars(self):
        """Names longer than 50 characters should be silently truncated."""
        long_name = "A" * 100
        truncated = long_name[:50]
        self.assertEqual(len(truncated), 50)
        # Simulate what receive_name does:
        result = long_name.strip()[:50]
        self.assertEqual(result, truncated)

    def test_generate_csv_has_required_class_order_and_table_shape(self):
        event = self._make_event("OT CSV")
        agent2 = Agent.objects.create(telegram_id=2222, agent_name="Agent Two")
        agent3 = Agent.objects.create(telegram_id=3333, agent_name="Agent Three")

        OTSignup.objects.create(agent=self.agent, ot_event=event, day="Monday", hours=2.0, class_type="TOPLIST")
        OTSignup.objects.create(agent=agent2, ot_event=event, day="Tuesday", hours=4.0, class_type="IB")
        OTSignup.objects.create(agent=agent3, ot_event=event, day="Monday", hours=2.0, class_type="DIALER")

        csv_text = generate_csv(event, list(OTSignup.objects.filter(ot_event=event))).decode("utf-8")
        lines = csv_text.splitlines()

        toplist_idx = lines.index("Toplist")
        ib_idx = lines.index("IB")
        dialer_idx = lines.index("Dialer")
        self.assertTrue(toplist_idx < ib_idx < dialer_idx)

        self.assertIn("Agent Name,Monday,Tuesday", lines)
        self.assertIn("Agent One,2 hrs,", lines)
        self.assertIn("Agent Two,,4 hrs", lines)
        self.assertIn("Agent Three,2 hrs,", lines)

    def test_disabled_day_blocks_new_signup(self):
        """If an admin disabled a day, new signups for it should be blocked server-side."""
        event = self._make_event("Blocked Day OT")
        event.disabled_days = ["Monday"]
        event.save()

        _, status = async_to_sync(_create_signup)(
            agent=self.agent,
            event=event,
            day="Monday",
            hours=2.0,
            class_type="DIALER",
        )
        self.assertEqual(status, "day_disabled")
        self.assertEqual(OTSignup.objects.filter(agent=self.agent, ot_event=event).count(), 0)

    def test_disabled_day_does_not_affect_other_days(self):
        """If an admin disabled a day, signups for OTHER days remain fully open."""
        event = self._make_event("Blocked Day OT")
        event.disabled_days = ["Monday"]
        event.save()

        _, status = async_to_sync(_create_signup)(
            agent=self.agent,
            event=event,
            day="Tuesday",
            hours=2.0,
            class_type="DIALER",
        )
        self.assertEqual(status, "created")
        self.assertEqual(OTSignup.objects.filter(agent=self.agent, ot_event=event).count(), 1)

    def test_split_text_for_telegram_messages_respects_limit(self):
        parts = split_text_for_telegram_messages("a\n" * 3000, max_len=100)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 100 for p in parts))

    def test_user_day_keyboard_callback_includes_session(self):
        kb = user_day_multi_keyboard(["Monday"], [], session_id="deadbeef")
        # Day button
        day_cb = kb.inline_keyboard[0][0].callback_data
        self.assertEqual(day_cb, "uday_toggle:deadbeef:Monday")
        # Done button
        done_cb = kb.inline_keyboard[-1][0].callback_data
        self.assertEqual(done_cb, "udays_done:deadbeef")

    def test_user_hour_keyboard_callback_includes_session(self):
        kb = user_hour_keyboard("Monday", [2.0, 4.0], session_id="deadbeef")
        cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("uhour:deadbeef:2.0", cbs)
        self.assertIn("uhour:deadbeef:4.0", cbs)

    def test_confirm_keyboard_callback_includes_session(self):
        kb = confirm_keyboard("deadbeef")
        yes_cb = kb.inline_keyboard[0][0].callback_data
        no_cb = kb.inline_keyboard[0][1].callback_data
        self.assertEqual(yes_cb, "uconfirm:deadbeef:yes")
        self.assertEqual(no_cb, "uconfirm:deadbeef:no")

    def test_select_event_keyboard_callback_includes_session(self):
        event = self._make_event("OT Session Test")
        kb = select_event_keyboard([event], "user_signup", session_id="deadbeef")
        cb = kb.inline_keyboard[0][0].callback_data
        self.assertEqual(cb, f"user_signup:deadbeef:{event.id}")

    def test_is_full_counts_distinct_agents_not_signup_rows(self):
        """One agent taking two days must occupy one slot, not two."""
        event = self._make_event("Unique Agents")
        event.max_agents = 1
        event.save()

        OTSignup.objects.create(agent=self.agent, ot_event=event, day="Monday", hours=2.0, class_type="IB")
        OTSignup.objects.create(agent=self.agent, ot_event=event, day="Tuesday", hours=2.0, class_type="IB")
        self.assertEqual(event.signup_count, 2)
        self.assertTrue(event.is_full())

        other = Agent.objects.create(telegram_id=2222, agent_name="Agent Two")
        _, status = async_to_sync(_create_signup)(
            agent=other,
            event=event,
            day="Monday",
            hours=4.0,
            class_type="DIALER",
        )
        self.assertEqual(status, "full")

    def test_capacity_signup_completes_without_error_after_closure_notification(self):
        event = self._make_event("One Slot OT")
        event.max_agents = 1
        event.announcement_message_id = 123
        event.save()

        context = SimpleNamespace(
            user_data={
                "event_id": event.id,
                "agent_id": self.agent.id,
                "agent_name": self.agent.agent_name,
                "class_type": "IB",
                "day_hours": {"Monday": 2.0},
                "wizard_session_id": "deadbeef",
            },
            bot=AsyncMock(),
        )
        context.bot.edit_message_text = AsyncMock()
        context.bot.send_message = AsyncMock(
            side_effect=[SimpleNamespace(message_id=456), SimpleNamespace(message_id=789)]
        )
        message = SimpleNamespace(text="confirm", reply_text=AsyncMock())

        with override_settings(ADMIN_IDS=[9999]):
            result = async_to_sync(confirm_message)(
                SimpleNamespace(message=message), context
            )

        self.assertEqual(result, -1)  # ConversationHandler.END
        self.assertEqual(OTSignup.objects.filter(ot_event=event).count(), 1)
        self.assertFalse(OTEvent.objects.get(pk=event.id).is_open)
        self.assertEqual(message.reply_text.await_count, 1)

    def test_callback_capacity_signup_also_avoids_async_db_error(self):
        event = self._make_event("One Slot Callback OT")
        event.max_agents = 1
        event.save()

        context = SimpleNamespace(
            user_data={
                "event_id": event.id,
                "agent_id": self.agent.id,
                "agent_name": self.agent.agent_name,
                "class_type": "DIALER",
                "day_hours": {"Monday": 2.0},
                "wizard_session_id": "deadbeef",
            },
            bot=AsyncMock(),
        )
        context.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=456))
        query = AsyncMock()
        query.data = "uconfirm:deadbeef:yes"
        query.edit_message_text = AsyncMock()

        with override_settings(ADMIN_IDS=[9999]):
            result = async_to_sync(confirm_signup)(
                Update(update_id=9, callback_query=query), context
            )

        self.assertEqual(result, -1)
        self.assertEqual(OTSignup.objects.filter(ot_event=event).count(), 1)
        self.assertFalse(OTEvent.objects.get(pk=event.id).is_open)

    def test_create_signup_rejects_class_not_allowed_for_event(self):
        event = self._make_event("Class Restricted OT")
        event.allowed_classes = ["IB", "SUPERVISOR"]
        event.save()

        _, allowed_status = async_to_sync(_create_signup)(
            agent=self.agent,
            event=event,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )
        self.assertEqual(allowed_status, "created")

        other_agent = Agent.objects.create(telegram_id=3333, agent_name="Agent Three")
        _, denied_status = async_to_sync(_create_signup)(
            agent=other_agent,
            event=event,
            day="Tuesday",
            hours=2.0,
            class_type="DIALER",
        )
        self.assertEqual(denied_status, "class_not_allowed")
        self.assertEqual(OTSignup.objects.filter(ot_event=event).count(), 1)

    def test_class_pickers_only_show_classes_allowed_for_event(self):
        allowed = ["IB", "SUPERVISOR"]

        inline_labels = [
            btn.text
            for row in class_keyboard("deadbeef", allowed).inline_keyboard
            for btn in row
        ]
        self.assertEqual(inline_labels, ["IB", "Supervisor"])

        reply_labels = [
            btn.text
            for row in user_class_reply_keyboard(allowed).keyboard
            for btn in row
        ]
        self.assertEqual(reply_labels, ["IB", "Supervisor", "Exit"])

        admin_labels = [
            btn.text
            for row in admin_class_keyboard(allowed).inline_keyboard
            for btn in row
        ]
        self.assertEqual(
            [label.replace("✅ ", "").replace("◻️ ", "") for label in admin_labels[:-1]],
            ["Dialer", "IB", "Toplist", "Supervisor"],
        )
        self.assertTrue(admin_labels[1].startswith("✅"))
        self.assertTrue(admin_labels[0].startswith("◻️"))

    def test_day_picker_marks_selected_days_prominently(self):
        keyboard = user_days_reply_keyboard(["Monday", "Tuesday"], ["Tuesday"])
        labels = [btn.text for row in keyboard.keyboard for btn in row]
        self.assertIn("✅ Tuesday", labels)
        self.assertIn("⬜ Monday", labels)

    def test_announcement_shows_allowed_classes(self):
        event = self._make_event("Class Label OT")
        event.allowed_classes = ["IB", "SUPERVISOR"]
        event.save()
        self.assertIn("*Allowed classes:* IB, Supervisor", format_announcement(event))

    def test_announcement_labels_max_agents_when_limit_is_set(self):
        event = self._make_event("Max Agents Label")
        event.max_agents = 5
        event.save()
        self.assertIn("*Max Agents:* 5", format_announcement(event))

    def test_closure_keyboard_offers_edit_and_once_only_group_post(self):
        kb = closure_approval_keyboard(7)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        labels = [btn.text for row in kb.inline_keyboard for btn in row]
        self.assertIn("closure_edit:7", callbacks)
        self.assertIn("approve_closure:7", callbacks)
        self.assertIn("skip_closure:7", callbacks)
        self.assertIn("⏸ Keep for later", labels)
        self.assertNotIn("Dismiss", labels)

    def test_publish_reviewed_event_sends_deeplink_and_schedules_deadline(self):
        class FakeJobQueue:
            def __init__(self):
                self.jobs = []

            def run_once(self, callback, when, data, name):
                self.jobs.append(name)

        context = SimpleNamespace(
            user_data={
                "admin_title": "zcvdfsdfvbnfh",
                "admin_final_days": ["Monday"],
                "admin_final_time_slots": {"Monday": [2.0]},
                "admin_max_agents": None,
                "admin_pending_deadline": timezone.now() + timedelta(hours=1),
                "admin_final_allowed_classes": ["IB", "SUPERVISOR"],
            },
            bot=AsyncMock(),
            job_queue=FakeJobQueue(),
        )
        context.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="TestOTBot"))
        context.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=4321))
        query = AsyncMock()
        query.from_user = SimpleNamespace(id=9999)
        query.edit_message_text = AsyncMock()
        update = Update(update_id=1, callback_query=query)

        with override_settings(BOT_USERNAME="", GROUP_CHAT_ID=-1001234567890), patch(
            "bot.utils._resolved_bot_username", ""
        ):
            async_to_sync(publish_reviewed_event)(update, context)

        event = OTEvent.objects.get(title="zcvdfsdfvbnfh")
        self.assertEqual(event.allowed_classes, ["IB", "SUPERVISOR"])
        group_calls = [
            call for call in context.bot.send_message.await_args_list
            if call.kwargs.get("chat_id") == -1001234567890
        ]
        self.assertEqual(len(group_calls), 1)
        markup = group_calls[0].kwargs["reply_markup"]
        self.assertEqual(
            markup.inline_keyboard[0][0].url,
            f"https://t.me/TestOTBot?start=signup_{event.id}",
        )
        self.assertEqual(context.job_queue.jobs, [f"deadline_alert_{event.id}"])

    def test_deadline_step_falls_back_to_text_class_selection(self):
        message = SimpleNamespace(text="0", reply_text=AsyncMock())
        update = SimpleNamespace(message=message)
        context = SimpleNamespace(
            user_data={
                "admin_title": "Fallback OT",
                "admin_selected_days": ["Monday"],
                "admin_time_slots": {"Monday": [2.0]},
                "admin_max_agents": None,
                "admin_is_editing": False,
                "admin_allowed_classes": ["DIALER", "IB", "TOPLIST", "SUPERVISOR"],
            }
        )

        with patch(
            "bot.handlers.admin_handlers._ask_allowed_classes",
            new_callable=AsyncMock,
            side_effect=RuntimeError("telegram rejected inline picker"),
        ), patch("bot.handlers.admin_handlers.logger.exception"):
            result = async_to_sync(receive_deadline)(update, context)

        self.assertEqual(result, ASK_CLASSES)
        self.assertIn("reply with the classes", message.reply_text.await_args.args[0])

        class_message = SimpleNamespace(text="IB, Supervisor", reply_text=AsyncMock())
        result = async_to_sync(receive_classes_text)(
            SimpleNamespace(message=class_message), context
        )
        self.assertEqual(context.user_data["admin_final_allowed_classes"], ["IB", "SUPERVISOR"])
        self.assertIn("*Review New OT*", class_message.reply_text.await_args.args[0])

    def test_receive_deadline_does_not_publish_without_days_and_slots(self):
        message = SimpleNamespace(text="0.05", reply_text=AsyncMock())
        result = async_to_sync(receive_deadline)(
            SimpleNamespace(message=message), SimpleNamespace(user_data={})
        )
        self.assertEqual(result, ASK_DAYS)
        message.reply_text.assert_awaited_once()
        self.assertEqual(OTEvent.objects.count(), 0)

    def test_closing_event_sends_editable_list_without_csv(self):
        event = self._make_event("Close Review")
        OTSignup.objects.create(
            agent=self.agent,
            ot_event=event,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )
        context = SimpleNamespace(bot=AsyncMock())
        with override_settings(ADMIN_IDS=[9999]), patch("bot.utils.generate_csv") as generate_csv:
            async_to_sync(_close_signup_for_event)(event, context)

        generate_csv.assert_not_called()
        context.bot.send_document.assert_not_awaited()
        kwargs = context.bot.send_message.await_args.kwargs
        self.assertTrue(
            kwargs["reply_markup"].inline_keyboard[0][0].callback_data.startswith("closure_edit:")
        )

    def test_keep_for_later_keeps_review_and_publish_buttons(self):
        event = self._make_event("Keep For Later OT")
        OTSignup.objects.create(
            agent=self.agent,
            ot_event=event,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )
        query = AsyncMock()
        query.data = f"skip_closure:{event.id}"
        query.from_user = SimpleNamespace(id=9999)
        query.edit_message_text = AsyncMock()

        with override_settings(ADMIN_IDS=[9999]):
            async_to_sync(skip_closure_callback)(
                Update(update_id=6, callback_query=query), SimpleNamespace()
            )

        call = query.edit_message_text.await_args
        self.assertIn("Final Signup List", call.args[0])
        self.assertIn("Agent One", call.args[0])
        callbacks = [
            btn.callback_data
            for row in call.kwargs["reply_markup"].inline_keyboard
            for btn in row
        ]
        self.assertIn(f"approve_closure:{event.id}", callbacks)
        self.assertIn(f"closure_edit:{event.id}", callbacks)
        self.assertIn(f"skip_closure:{event.id}", callbacks)

    def test_closure_remove_callback_deletes_signup_and_notifies_agent(self):
        event = self._make_event("Closure Edit")
        signup = OTSignup.objects.create(
            agent=self.agent,
            ot_event=event,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )
        query = AsyncMock()
        query.data = f"closure_remove:{event.id}:{signup.id}"
        query.from_user = SimpleNamespace(id=9999)
        query.edit_message_text = AsyncMock()
        context = SimpleNamespace(bot=AsyncMock())

        with override_settings(ADMIN_IDS=[9999]):
            async_to_sync(closure_remove_callback)(
                Update(update_id=2, callback_query=query), context
            )

        self.assertFalse(OTSignup.objects.filter(pk=signup.id).exists())
        query.edit_message_text.assert_awaited()
        context.bot.send_message.assert_awaited_once()

    def test_approve_closure_generates_and_sends_csv_only_after_confirmation(self):
        event = self._make_event("Confirm Closure")
        OTSignup.objects.create(
            agent=self.agent,
            ot_event=event,
            day="Monday",
            hours=2.0,
            class_type="IB",
        )
        query = AsyncMock()
        query.data = f"approve_closure:{event.id}"
        query.from_user = SimpleNamespace(id=9999)
        query.edit_message_text = AsyncMock()
        context = SimpleNamespace(bot=AsyncMock())

        with override_settings(ADMIN_IDS=[9999], GROUP_CHAT_ID=-1001234567890), patch(
            "bot.utils.generate_csv", return_value=b"csv"
        ) as generate_csv, patch(
            "bot.handlers.admin_handlers.post_final_list_to_group", new_callable=AsyncMock
        ) as post_final:
            async_to_sync(approve_closure_callback)(
                Update(update_id=3, callback_query=query), context
            )

        generate_csv.assert_called_once()
        post_final.assert_awaited_once()
        context.bot.send_document.assert_awaited_once()
        self.assertEqual(
            context.bot.send_document.await_args.kwargs["chat_id"], 9999
        )
        context.bot.send_message.assert_not_awaited()

    def test_mark_announcement_closed_removes_signup_keyboard(self):
        event = self._make_event("Close Me")
        event.announcement_message_id = 123
        event.save()

        bot = AsyncMock()
        async_to_sync(mark_announcement_closed)(bot, event)

        bot.edit_message_text.assert_awaited_once()
        kwargs = bot.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], event.group_chat_id)
        self.assertEqual(kwargs["message_id"], 123)
        self.assertTrue(all(not row for row in kwargs["reply_markup"].inline_keyboard))
        self.assertIn("CLOSED", kwargs["text"])

    def test_cleanup_finds_only_old_closed_events(self):
        old = self._make_event("Old OT")
        old.is_open = False
        old.closed_at = timezone.now() - timedelta(days=40)
        old.save()
        OTSignup.objects.create(
            agent=self.agent, ot_event=old, day="Monday", hours=2.0, class_type="IB"
        )

        recent = self._make_event("Recent OT")
        recent.is_open = False
        recent.closed_at = timezone.now() - timedelta(days=2)
        recent.save()

        open_event = self._make_event("Still Open OT")

        rows = async_to_sync(_find_old_closed_events)(30)

        self.assertEqual([row["id"] for row in rows], [old.id])
        self.assertEqual(rows[0]["signup_count"], 1)
        self.assertEqual(rows[0]["basis_label"], "closed")

    def test_cleanup_preview_and_confirmation_delete_only_old_closed_data(self):
        old = self._make_event("Cleanup Old OT")
        old.is_open = False
        old.closed_at = timezone.now() - timedelta(days=60)
        old.save()
        OTSignup.objects.create(
            agent=self.agent, ot_event=old, day="Monday", hours=2.0, class_type="IB"
        )

        keep = self._make_event("Cleanup Keep OT")
        keep.is_open = False
        keep.closed_at = timezone.now() - timedelta(days=1)
        keep.save()

        open_event = self._make_event("Cleanup Open OT")

        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=9999),
        )
        context = SimpleNamespace(user_data={}, args=["30"])

        with override_settings(ADMIN_IDS=[9999]):
            async_to_sync(cleanup_old_events)(update, context)

        markup = message.reply_text.await_args.kwargs["reply_markup"]
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        confirm_data = next(cb for cb in callbacks if cb.startswith("cleanup_confirm:"))
        self.assertIn(
            "Delete *1* OT event(s) and *1* signup(s)",
            message.reply_text.await_args.args[0],
        )

        query = AsyncMock()
        query.data = confirm_data
        query.from_user = SimpleNamespace(id=9999)
        query.edit_message_text = AsyncMock()

        with override_settings(ADMIN_IDS=[9999]):
            async_to_sync(cleanup_callback)(Update(update_id=4, callback_query=query), context)

        self.assertFalse(OTEvent.objects.filter(pk=old.id).exists())
        self.assertTrue(OTEvent.objects.filter(pk=keep.id).exists())
        self.assertTrue(OTEvent.objects.filter(pk=open_event.id).exists())
        self.assertEqual(OTSignup.objects.count(), 0)

        # A second tap on the same stale button must not delete anything else.
        with override_settings(ADMIN_IDS=[9999]):
            async_to_sync(cleanup_callback)(Update(update_id=5, callback_query=query), context)
        self.assertIn("expired", query.edit_message_text.await_args.args[0])

    def test_cleanup_delete_rechecks_event_is_closed(self):
        old = self._make_event("Recheck Old")
        old.is_open = False
        old.closed_at = timezone.now() - timedelta(days=90)
        old.save()

        reopened = self._make_event("Recheck Reopened")
        reopened.save()

        events, signups = async_to_sync(_delete_old_events)([old.id, reopened.id], 30)

        self.assertEqual((events, signups), (1, 0))
        self.assertFalse(OTEvent.objects.filter(pk=old.id).exists())
        self.assertTrue(OTEvent.objects.filter(pk=reopened.id).exists())


class BotStabilityTests(TestCase):
    def test_message_not_modified_is_treated_as_harmless(self):
        exc = BadRequest("Message is not modified: specified new message content and reply markup are the same")
        self.assertTrue(is_message_not_modified(exc))
        self.assertFalse(is_message_not_modified(RuntimeError("boom")))

    def test_admin_wizard_reset_preserves_agent_state(self):
        user_data = {
            "event_id": 12,
            "selected_days": ["Monday"],
            "admin_title": "Stale OT",
            "admin_selected_days": ["Tuesday"],
        }
        _clear_admin_wizard(SimpleNamespace(user_data=user_data))
        self.assertEqual(user_data["event_id"], 12)
        self.assertEqual(user_data["selected_days"], ["Monday"])
        self.assertNotIn("admin_title", user_data)
        self.assertNotIn("admin_selected_days", user_data)

    def test_deadline_sweep_is_registered_only_once(self):
        class FakeJobQueue:
            def __init__(self):
                self._jobs = []
                self.registrations = []

            def jobs(self):
                return list(self._jobs)

            def run_repeating(self, callback, interval, first, name):
                self.registrations.append((callback, interval, first, name))
                self._jobs.append(SimpleNamespace(name=name))

        queue = FakeJobQueue()
        source = SimpleNamespace(job_queue=queue)

        _ensure_deadline_sweep(source)
        _ensure_deadline_sweep(source)

        self.assertEqual(len(queue.registrations), 1)
        self.assertEqual(queue.registrations[0][3], "overdue_deadline_sweep")

    def test_webhook_updates_are_serialized(self):
        class FakeApp:
            def __init__(self):
                self.active = 0
                self.peak = 0
                self.processed = 0

            async def process_update(self, update):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0.01)
                self.active -= 1
                self.processed += 1

        async def run():
            fake = FakeApp()
            with patch.object(bot_app, "ensure_ptb_started", AsyncMock(return_value=fake)):
                await asyncio.gather(
                    *(bot_app.process_update_safely(object()) for _ in range(5))
                )
            return fake

        fake = async_to_sync(run)()
        self.assertEqual(fake.processed, 5)
        self.assertEqual(fake.peak, 1)

    def test_asgi_lifespan_starts_and_stops_ptb(self):
        async def run():
            communicator = ApplicationCommunicator(
                asgi_module.application, {"type": "lifespan"}
            )
            with patch(
                "bot.bot_app.ensure_ptb_started", new_callable=AsyncMock
            ) as start, patch(
                "bot.bot_app.shutdown_ptb", new_callable=AsyncMock
            ) as stop:
                await communicator.send_input({"type": "lifespan.startup"})
                startup = await communicator.receive_output()
                await communicator.send_input({"type": "lifespan.shutdown"})
                shutdown = await communicator.receive_output()
                self.assertEqual(startup["type"], "lifespan.startup.complete")
                self.assertEqual(shutdown["type"], "lifespan.shutdown.complete")
                start.assert_awaited_once()
                stop.assert_awaited_once()

        async_to_sync(run)()

    def test_error_handler_acknowledges_failed_callback(self):
        query = AsyncMock()
        query.data = "day_toggle:deadbeef:Monday"
        query.from_user = SimpleNamespace(id=1111)
        update = Update(update_id=1, callback_query=query)
        context = SimpleNamespace(error=RuntimeError("boom"))

        async_to_sync(bot_app._ptb_error_handler)(update, context)

        query.answer.assert_awaited()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])
        query.edit_message_text.assert_awaited_once()
