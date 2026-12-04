# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import asyncio
import json
import threading
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from database import Database
from services.db_worker import DatabaseWorker
from services.scheduling import DEFAULT_TIMEZONE, due_blocks, next_block, occurrence, valid_timezone


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "upgrade.db"))
    database.initialize()
    database.ensure_user(1, "Student")
    return database


def fake_bot(db):
    return SimpleNamespace(db=db, db_worker=DatabaseWorker(), user_locks=defaultdict(asyncio.Lock), tree=SimpleNamespace(interaction_check=AsyncMock(return_value=True)), is_lite_user=lambda uid: False, allowed_guild_ids={99}, get_channel=Mock(), fetch_channel=AsyncMock(), get_cog=Mock(return_value=None), cogs={})


def interaction(bot, uid=1):
    return SimpleNamespace(client=bot, user=SimpleNamespace(id=uid, display_name="Student"), guild_id=99, response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock(), edit_message=AsyncMock(), is_done=Mock(return_value=False)), followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock(), expires_at=datetime.now(timezone.utc) + timedelta(minutes=15))


def test_schedule_dst_skip_and_single_fall_occurrence():
    block = {"id": 1, "user_id": 1, "days_of_week": "sunday", "hour": 2, "minute": 30, "timezone": "America/New_York"}
    assert occurrence(block, datetime(2026, 3, 8).date()) is None
    block.update(hour=1)
    assert len(due_blocks([block], datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc))) == 1
    assert not due_blocks([block], datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc))


def test_schedule_timezone_and_next_week(db):
    block_id = db.add_schedule_block(1, "Math", "monday", 9, 0, 60, timezone_name="Europe/London")
    block = db.get_user_schedule(1)[0]
    assert block["id"] == block_id and block["timezone"] == "Europe/London"
    now = datetime(2026, 10, 12, 8, 1, tzinfo=timezone.utc)
    selected, start = next_block([block], now)
    assert selected["id"] == block_id
    assert start == datetime(2026, 10, 19, 8, tzinfo=timezone.utc)
    assert due_blocks([block], datetime(2026, 10, 12, 8, 0, tzinfo=timezone.utc))[0]["starts_at"].hour == 8


def test_schedule_default_migration_preserves_deployment_timezone(db):
    block_id = db.add_schedule_block(1, "Legacy", "monday", 9, 0, 60)
    session_id = db.start_session(1, "Legacy study")
    task_id = db.add_task(1, "Legacy task", "", 10, "medium", None)
    # Recreate the pre-upgrade schema with real saved rows, then migrate it twice.
    with sqlite3.connect(db.path) as conn:
        conn.execute("ALTER TABLE schedule_blocks DROP COLUMN timezone")
        conn.execute("ALTER TABLE study_sessions DROP COLUMN live_kind")
        conn.execute("ALTER TABLE tasks DROP COLUMN source_message_url")
    db.initialize()
    db.initialize()
    block = db.get_user_schedule(1)[0]
    session = db.get_active_session(1)
    task = db.get_user_tasks(1)[0]
    assert block["id"] == block_id and block["timezone"] == DEFAULT_TIMEZONE
    assert session["id"] == session_id and session["live_kind"] == "ephemeral"
    assert task["user_task_num"] == task_id and task["source_message_url"] is None
    with pytest.raises(ValueError):
        valid_timezone("This/DoesNotExist")


def test_explicit_preferences_are_atomic_and_keep_existing_blocks(db):
    db.add_schedule_block(1, "Math", "monday", 9, 0, 60)
    db.save_preferences(1, ghost=True, block_cheers=True, settings={"timezone": "Europe/London", "dm_schedule_reminders": "0"})
    assert db.get_user(1)["ghost_mode"] == 1
    assert not db.get_dm_enabled(1, "schedule_reminders")
    assert db.get_user_schedule(1)[0]["timezone"] == DEFAULT_TIMEZONE
    with pytest.raises(ValueError):
        db.save_preferences(1, ghost=False, block_cheers=False, settings={"timezone": "Invalid/Zone"})
    assert db.get_user(1)["ghost_mode"] == 1


def test_migration_preserves_custom_deployment_timezone(db, monkeypatch):
    import database
    db.add_schedule_block(1, "Legacy London block", "monday", 9, 0, 60)
    with sqlite3.connect(db.path) as conn:
        conn.execute("ALTER TABLE schedule_blocks DROP COLUMN timezone")
    monkeypatch.setattr(database, "DEFAULT_TIMEZONE", "Europe/London")
    db.initialize()
    db.initialize()
    block = db.get_user_schedule(1)[0]
    assert block["timezone"] == "Europe/London" and block["hour"] == 9


def test_outbox_accepts_serialized_embed_and_dedupes(db):
    payload = json.dumps({"discord": {"title": "Study time"}})
    kwargs = dict(target_type="user", target_id=1, embed_json=payload, dedupe_key="same-occurrence")
    first = db.enqueue_outbox(**kwargs)
    assert db.enqueue_outbox(**kwargs) == first
    assert db.claim_outbox_batch()[0]["embed_json"] == payload
    with pytest.raises(ValueError):
        db.enqueue_outbox(target_type="user", target_id=1, embed={}, embed_json=payload)


def test_worker_does_not_block_event_loop_and_serializes_writes():
    async def run():
        worker = DatabaseWorker()
        entered, release = threading.Event(), threading.Event()
        sequence = []
        def first():
            entered.set()
            assert release.wait(2)
            sequence.append(1)
        try:
            job = asyncio.create_task(worker.run(first))
            for _ in range(200):
                if entered.is_set(): break
                await asyncio.sleep(.005)
            assert entered.is_set()
            second = asyncio.create_task(worker.run(lambda: sequence.append(2)))
            await asyncio.sleep(.02)
            assert sequence == []
            release.set()
            await asyncio.gather(job, second)
            assert sequence == [1, 2]
        finally:
            release.set()
            worker.close()
    asyncio.run(run())


def test_cancelled_write_finishes_before_releasing_callers():
    async def run():
        worker = DatabaseWorker()
        entered, release = threading.Event(), threading.Event()
        def write():
            entered.set()
            assert release.wait(2)
        try:
            job = asyncio.create_task(worker.run(write))
            while not entered.is_set(): await asyncio.sleep(.005)
            job.cancel()
            await asyncio.sleep(.02)
            assert not job.done()
            release.set()
            with pytest.raises(asyncio.CancelledError): await job
        finally:
            release.set()
            worker.close()
    asyncio.run(run())


def test_forms_serialize_and_reject_wrong_owner(db):
    from views.forms import ScheduleModal, PreferencesModal, TaskModal
    async def run():
        bot = fake_bot(db)
        try:
            forms = [ScheduleModal(bot, 1, "America/New_York"), PreferencesModal(bot, 1, db.get_user(1), {}), TaskModal(bot, 1, [])]
            for form in forms:
                payload = form.to_components()
                assert 1 <= len(payload) <= 5
                assert all(item["type"] == 18 for item in payload)
                wrong = interaction(bot, 2)
                assert not await form.interaction_check(wrong)
                wrong.response.send_message.assert_awaited_once()
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_preferences_form_saves_all_explicit_choices(db):
    from cogs.profile import DM_TOGGLES
    from views.forms import PreferencesModal
    async def run():
        bot = fake_bot(db)
        try:
            form = PreferencesModal(bot, 1, db.get_user(1), {})
            form.zone._value = "Europe/London"
            form.ghost._value = True
            form.cheers._value = False
            form.notifications[0]._values = ["schedule_reminders"]
            form.notifications[1]._values = []
            await form.on_submit(interaction(bot))
            settings = db.get_all_settings(1)
            assert settings["timezone"] == "Europe/London"
            assert db.get_user(1)["ghost_mode"] == 1
            assert all(settings[f"dm_{key}"] == ("1" if key == "schedule_reminders" else "0") for key in DM_TOGGLES)
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_timer_buttons_are_persistent_and_bound_to_session(db):
    from cogs.study import Study, StudySessionControlsView
    from cogs.pomodoro import GroupLobbyActiveView, GroupLobbyWaitingView
    async def run():
        bot = fake_bot(db)
        try:
            sid = db.start_session(1, "Math")
            cog = Study(bot)
            view = StudySessionControlsView(cog, 1, sid)
            assert view.is_persistent()
            assert all(f"sb:study:1:{sid}:" in button.custom_id for button in view.children)
            assert GroupLobbyWaitingView(None, 3).is_persistent()
            assert GroupLobbyActiveView(None, 3).is_persistent()
            db.end_session(1)
            db.start_session(1, "New session")
            assert not await view.interaction_check(interaction(bot))
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_private_timer_edits_webhook_without_channel_fetch(db):
    from cogs.study import Study
    async def run():
        bot = fake_bot(db)
        try:
            sid = db.start_session(1, "Math")
            db.set_session_live_message(sid, 10, 20)
            cog = Study(bot)
            message = SimpleNamespace(edit=AsyncMock())
            cog._private_panels[1] = (message, datetime.now(timezone.utc) + timedelta(minutes=10))
            assert await cog._edit_live_session_message(1)
            message.edit.assert_awaited_once()
            bot.get_channel.assert_not_called()
            cog._private_panels[1] = (message, datetime.now(timezone.utc) - timedelta(seconds=1))
            assert not await cog._edit_live_session_message(1)
            assert message.edit.await_count == 1
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_stale_stop_modal_does_not_end_new_session(db):
    from cogs.study import Study
    async def run():
        bot = fake_bot(db)
        try:
            old = db.start_session(1, "Old")
            db.end_session(1)
            current = db.start_session(1, "New")
            await Study(bot)._stop_session(interaction(bot), expected_session_id=old)
            assert db.get_active_session(1)["id"] == current
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_today_components_include_tasks_schedule_and_hide_rpg(db):
    from views.today import build_dashboard
    async def run():
        bot = fake_bot(db)
        try:
            db.add_task(1, "Read chapter", "", 10, "medium", None)
            db.add_schedule_block(1, "Math", "monday,tuesday,wednesday,thursday,friday,saturday,sunday", 9, 0, 60)
            awaiter = interaction(bot)
            awaiter.guild_id = None
            view = await build_dashboard(bot, awaiter)
            serialized = json.dumps(view.to_components())
            assert "Read chapter" in serialized and "Next study block" in serialized
            assert "Quests and raid" not in serialized
            assert "Create task" in serialized and "Start Pomodoro" in serialized
            assert not await view.interaction_check(interaction(bot, 2))
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_task_draft_submit_is_idempotent_and_keeps_source(db):
    from views.forms import TaskDraftView, TaskDetailsModal
    async def run():
        bot = fake_bot(db)
        try:
            data = {"title": "Read chapter", "description": "", "priority": "medium", "project_id": None, "review": False, "source_url": "https://discord.com/channels/99/10/20"}
            draft = TaskDraftView(bot, 1, data)
            first, duplicate = TaskDetailsModal(draft), TaskDetailsModal(draft)
            for form in (first, duplicate):
                form.points._value, form.interval._value, form.due._value = "10", "1", ""
            await asyncio.gather(first.on_submit(interaction(bot)), duplicate.on_submit(interaction(bot)))
            tasks = db.get_user_tasks(1)
            assert len(tasks) == 1 and tasks[0]["source_message_url"] == data["source_url"]
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_dm_timer_restores_destination_and_private_status_keeps_it(db):
    from cogs.study import Study
    async def run():
        bot = fake_bot(db)
        try:
            sid = db.start_session(1, "Math")
            db.set_session_live_message(sid, 10, 20, kind="dm")
            message = SimpleNamespace(edit=AsyncMock())
            channel = SimpleNamespace(get_partial_message=Mock(return_value=message))
            bot.get_channel.return_value = channel
            cog = Study(bot)
            assert await cog._edit_live_session_message(1)
            channel.get_partial_message.assert_called_once_with(20)
            message.edit.assert_awaited_once()
            await Study.study_status.callback(cog, interaction(bot))
            session = db.get_active_session(1)
            assert (session["live_kind"], session["live_channel_id"], session["live_message_id"]) == ("dm", 10, 20)
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_restored_dynamic_study_button_rechecks_owner_and_session(db):
    from cogs.study import Study
    from views.persistent import StudyControl
    async def run():
        bot = fake_bot(db)
        try:
            sid = db.start_session(1, "Math")
            cog = Study(bot)
            cog._set_paused = AsyncMock()
            bot.get_cog.return_value = cog
            item = StudyControl(discord.ui.Button(custom_id=f"sb:study:1:{sid}:pause_btn"), 1, sid, "pause_btn")
            await item.callback(interaction(bot, 2))
            cog._set_paused.assert_not_awaited()
            await item.callback(interaction(bot))
            assert cog._set_paused.await_args.kwargs == {"expected_session_id": sid}
            db.end_session(1)
            db.start_session(1, "New")
            await item.callback(interaction(bot))
            assert cog._set_paused.await_count == 1
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_stale_pause_and_note_leave_new_session_untouched(db):
    from cogs.study import Study, SessionNoteModal
    async def run():
        bot = fake_bot(db)
        try:
            old = db.start_session(1, "Old")
            db.end_session(1)
            current = db.start_session(1, "New")
            cog = Study(bot)
            await cog._set_paused(interaction(bot), True, expected_session_id=old)
            form = SessionNoteModal(cog, 1, old)
            form.text._value = "Old note"
            await form.on_submit(interaction(bot))
            session = db.get_active_session(1)
            assert session["id"] == current and not session["is_paused"] and not session["notes"]
            assert not db.pause_session(1, expected_session_id=old)
            assert not db.add_session_note(1, "Old", expected_session_id=old)
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_schedule_form_validates_before_saving(db):
    from views.forms import ScheduleModal
    async def run():
        bot = fake_bot(db)
        try:
            form = ScheduleModal(bot, 1, "Europe/London")
            form.subject._value, form.duration._value = "Math", "60"
            form.days._values = ["monday", "wednesday"]
            form.time._value = "25:00"
            await form.on_submit(interaction(bot))
            assert db.get_user_schedule(1) == []
            form.time._value = "09:30"
            await form.on_submit(interaction(bot))
            block = db.get_user_schedule(1)[0]
            assert (block["days_of_week"], block["hour"], block["minute"], block["timezone"]) == ("monday,wednesday", 9, 30, "Europe/London")
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_planning_posts_native_poll_and_rejects_duplicate_choices(db):
    from cogs.planning import Planning
    async def run():
        bot = fake_bot(db)
        try:
            cog = Planning(bot)
            event = interaction(bot)
            event.guild = SimpleNamespace()
            event.permissions = SimpleNamespace(send_messages=True, send_polls=True)
            event.app_permissions = SimpleNamespace(send_polls=True)
            await Planning.poll.callback(cog, event, "Subject?", "Math | Reading", 2, True)
            poll = event.response.send_message.await_args.kwargs["poll"]
            assert len(poll.answers) == 2 and poll.multiple and poll.duration == timedelta(hours=2)
            invalid = interaction(bot)
            await Planning.poll.callback(cog, invalid, "Subject?", "Math | math", 2, False)
            assert "distinct choices" in invalid.response.send_message.await_args.args[0]
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_planning_event_sets_schedule_and_honors_permissions(db):
    from cogs.planning import Planning
    async def run():
        bot = fake_bot(db)
        try:
            cog = Planning(bot)
            event = interaction(bot)
            event.guild = SimpleNamespace(create_scheduled_event=AsyncMock(return_value=SimpleNamespace(url="https://discord.com/events/99/1")))
            event.channel = SimpleNamespace(name="study")
            event.permissions = SimpleNamespace(create_events=False)
            start = datetime.now(timezone.utc) + timedelta(days=1)
            await Planning.event.callback(cog, event, "Math", start, 60)
            event.guild.create_scheduled_event.assert_not_awaited()
            event.permissions.create_events = True
            await Planning.event.callback(cog, event, "Math", start, 60)
            payload = event.guild.create_scheduled_event.await_args.kwargs
            assert payload["start_time"] == start and payload["end_time"] == start + timedelta(hours=1)
            assert payload["entity_type"] == discord.EntityType.external
        finally:
            bot.db_worker.close()
    asyncio.run(run())


def test_full_bootstrap_and_command_scopes_without_discord_login(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "bootstrap.db"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    monkeypatch.setenv("SYNC_COMMANDS", "false")
    monkeypatch.setenv("SYNC_GUILD_COMMANDS", "false")
    from bot import StudyBot
    async def run():
        bot = StudyBot()
        assert str(bot.scheduler.timezone) == DEFAULT_TIMEZONE
        bot.scheduler.start = Mock()
        try:
            await bot.setup_hook()
            assert len(bot.cogs) == 21
            assert not bot.intents.message_content and bot.intents.members
            for name in ("today", "task", "schedule", "study", "remind", "Create task", "Remind me about this"):
                command = next(c for c in bot.tree.get_commands() if c.name == name)
                payload = command.to_dict(bot.tree)
                assert payload["contexts"] == [0, 1, 2] and payload["integration_types"] == [0, 1]
            for name in ("study_plan", "admin", "raid", "group_pomo"):
                command = next(c for c in bot.tree.get_commands() if c.name == name)
                payload = command.to_dict(bot.tree)
                assert payload["contexts"] == [0] and payload["integration_types"] == [0]
        finally:
            await bot.close()
            bot.db_worker.close()
    asyncio.run(run())


def test_complete_smoke_check(monkeypatch):
    import smoke_check
    monkeypatch.setenv("SMOKE_WITH_DB_SIM", "false")
    smoke_check.main()


def test_schedule_default_migration_preserves_configured_timezone(db):
    block_id = db.add_schedule_block(1, "Legacy", "monday", 9, 0, 60)
    session_id = db.start_session(1, "Legacy study")
    task_id = db.add_task(1, "Legacy task", "", 10, "medium", None)
    # Recreate the pre-upgrade schema with real saved rows, then migrate it twice.
    with sqlite3.connect(db.path) as conn:
        conn.execute("ALTER TABLE schedule_blocks DROP COLUMN timezone")
        conn.execute("ALTER TABLE study_sessions DROP COLUMN live_kind")
        conn.execute("ALTER TABLE tasks DROP COLUMN source_message_url")
    db.initialize()
    db.initialize()
    block = db.get_user_schedule(1)[0]
    session = db.get_active_session(1)
    task = db.get_user_tasks(1)[0]
    assert block["id"] == block_id and block["timezone"] == DEFAULT_TIMEZONE
    assert session["id"] == session_id and session["live_kind"] == "ephemeral"
    assert task["user_task_num"] == task_id and task["source_message_url"] is None
    with pytest.raises(ValueError):
        valid_timezone("This/DoesNotExist")



def test_segmented_analytics_and_study_autocompletes_and_modals(db):
    from cogs.study import (
        Study,
        StudySessionControlsView,
        SessionSwitchModal,
        SessionExtendModal,
        build_session_embed,
    )
    async def run():
        bot = fake_bot(db)
        try:
            cog = Study(bot)
            db.add_schedule_block(1, "Organic Chemistry", "monday", 9, 0, 60)

            now = datetime.now(timezone.utc).replace(tzinfo=None)
            s_start = (now - timedelta(minutes=60)).isoformat(timespec="seconds")
            s_mid = (now - timedelta(minutes=20)).isoformat(timespec="seconds")
            s_end = now.isoformat(timespec="seconds")
            with db._conn() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO study_sessions
                        (user_id, subject, tags, started_at, ended_at, duration_minutes, xp_earned, points_earned, focus_rating)
                    VALUES (1, 'Physics', 'exam,anki', ?, ?, 60, 120, 60, 4)
                    """,
                    (s_start, s_end),
                )
                sid_completed = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT INTO study_session_segments
                        (session_id, user_id, subject, tags, started_at, ended_at, duration_minutes, paused_offset_seconds_start)
                    VALUES
                        (?, 1, 'Calculus', 'math,homework', ?, ?, 40, 0),
                        (?, 1, 'Physics', 'exam,anki', ?, ?, 20, 0)
                    """,
                    (sid_completed, s_start, s_mid, sid_completed, s_mid, s_end),
                )

            subj_stats = {row["subject"]: row for row in db.get_subject_stats(1, days=30)}
            assert subj_stats["Calculus"]["total_minutes"] == 40
            assert subj_stats["Calculus"]["total_xp"] == 80
            assert subj_stats["Calculus"]["total_points"] == 40
            assert subj_stats["Calculus"]["avg_rating"] == 4.0
            assert subj_stats["Physics"]["total_minutes"] == 20
            assert subj_stats["Physics"]["total_xp"] == 40

            tag_stats = {row["tag"]: row for row in db.get_tag_stats(1, days=30)}
            assert tag_stats["math"]["total_minutes"] == 40
            assert tag_stats["math"]["total_xp"] == 80
            assert tag_stats["anki"]["total_minutes"] == 20
            assert tag_stats["anki"]["total_xp"] == 40
            assert tag_stats["anki"]["avg_rating"] == 4.0

            subj_choices = await cog.study_switch_subject_autocomplete(interaction(bot), "org")
            assert any(c.value == "Organic Chemistry" for c in subj_choices)
            tag_choices = await cog.study_switch_tags_autocomplete(interaction(bot), "math, an")
            assert any(c.value == "math, anki" for c in tag_choices)

            old_sid = db.start_session(1, "Biology", target_minutes=30, tags="lab,notes")
            db.end_session(1)
            active_sid = db.start_session(1, "History", target_minutes=25, tags="essay,reading")
            active_session = db.get_active_session(1)
            embed = build_session_embed(active_session)
            assert any(f.name == "🏷️ Tags" and "`#essay`" in f.value for f in embed.fields)

            stale_switch = SessionSwitchModal(cog, 1, old_sid)
            stale_switch.subject._value = "ShouldNotApply"
            stale_switch.tags._value = "nope"
            await stale_switch.on_submit(interaction(bot))
            assert db.get_active_session(1)["subject"] == "History"

            valid_switch = SessionSwitchModal(cog, 1, active_sid)
            valid_switch.subject._value = "Economics"
            valid_switch.tags._value = "macro,graphs"
            await valid_switch.on_submit(interaction(bot))
            assert db.get_active_session(1)["subject"] == "Economics"
            assert db.get_active_session(1)["tags"] == "macro,graphs"

            stale_extend = SessionExtendModal(cog, 1, old_sid)
            stale_extend.minutes._value = "30"
            await stale_extend.on_submit(interaction(bot))
            assert db.get_active_session(1)["target_minutes"] == 25

            valid_extend = SessionExtendModal(cog, 1, active_sid)
            valid_extend.minutes._value = "20"
            await valid_extend.on_submit(interaction(bot))
            assert db.get_active_session(1)["target_minutes"] == 45

            running_view = StudySessionControlsView(cog, 1, active_sid, is_paused=False)
            assert not running_view.pause_btn.disabled and running_view.resume_btn.disabled and not running_view.switch_btn.disabled
            paused_view = StudySessionControlsView(cog, 1, active_sid, is_paused=True)
            assert paused_view.pause_btn.disabled and not paused_view.resume_btn.disabled and paused_view.switch_btn.disabled
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_interactive_breakdown_views_subjects_tags_focus(db):
    from cogs.stats import Stats, SubjectBreakdownView, FocusBreakdownView, TagBreakdownView, _DaysModal
    async def run():
        bot = fake_bot(db)
        try:
            cog = Stats(bot)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            old_ts = (now - timedelta(days=90)).isoformat(timespec="seconds")
            with db._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO study_sessions
                        (user_id, subject, tags, started_at, ended_at, duration_minutes, xp_earned, points_earned, focus_rating)
                    VALUES (1, 'Ancient History', 'archive,reading', ?, ?, 50, 100, 50, 5)
                    """,
                    (old_ts, old_ts),
                )

            evt = interaction(bot)
            await Stats.breakdown_subjects.callback(cog, evt, "30d", None)
            embed_30 = evt.response.send_message.await_args.kwargs["embed"]
            view_30 = evt.response.send_message.await_args.kwargs["view"]
            assert isinstance(view_30, SubjectBreakdownView)
            assert view_30.b30.style == discord.ButtonStyle.success
            assert "_No sessions in this range._" in (embed_30.description or "")

            evt_all = interaction(bot)
            await view_30.ball.callback(evt_all)
            embed_all = evt_all.response.edit_message.await_args.kwargs["embed"]
            view_all = evt_all.response.edit_message.await_args.kwargs["view"]
            assert view_all.ball.style == discord.ButtonStyle.success
            assert any("Ancient History" in f.name for f in embed_all.fields)

            evt_focus = interaction(bot)
            await Stats.breakdown_focus.callback(cog, evt_focus, "all", None)
            focus_embed = evt_focus.response.send_message.await_args.kwargs["embed"]
            focus_view = evt_focus.response.send_message.await_args.kwargs["view"]
            assert isinstance(focus_view, FocusBreakdownView)
            assert focus_view.ball.style == discord.ButtonStyle.success
            assert any("Insights" in f.name for f in focus_embed.fields)

            custom_modal = _DaysModal(cog, 1, kind="tags")
            custom_modal.days._value = "120"
            evt_custom = interaction(bot)
            await custom_modal.on_submit(evt_custom)
            tag_embed = evt_custom.response.edit_message.await_args.kwargs["embed"]
            tag_view = evt_custom.response.edit_message.await_args.kwargs["view"]
            assert isinstance(tag_view, TagBreakdownView)
            assert tag_view.bcustom.style == discord.ButtonStyle.success
            assert "120 Days" in tag_embed.title
            assert any("archive" in f.name and "Focus: ⭐⭐⭐⭐⭐" in f.value for f in tag_embed.fields)
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_task_and_project_edit_and_interactive_views(db):
    from cogs.tasks import Tasks, EditTaskModal, TaskListView, _QuickCompleteTaskSelect
    from cogs.projects import Projects, EditProjectModal, ProjectDetailView
    async def run():
        bot = fake_bot(db)
        try:
            tasks_cog = Tasks(bot)
            proj_cog = Projects(bot)
            db.ensure_user(1, "Tester")

            # Create a project and two tasks (for user 2 first so internal id != user_task_num for user 1)
            db.ensure_user(2, "Other")
            db.add_task(2, "Other user's task", "", 10, "low", None)
            pid = db.add_project(1, "Bio Exam", "Ch 1-5", "2026-12-01")
            tnum = db.add_task(1, "Read Ch 1", "Take notes", 10, "low", "2026-11-15", project_id=pid)
            assert tnum == 1
            tid = db.resolve_task_num(1, tnum)
            task_row = db.get_task_by_id(tid, 1)
            assert task_row["user_task_num"] == 1
            assert tid > 1  # Internal ID differs from user_task_num

            # 1. /project view shows user_task_num (#1) and attaches ProjectDetailView
            evt_pview = interaction(bot)
            await Projects.project_view.callback(proj_cog, evt_pview, pid)
            p_embed = evt_pview.response.send_message.await_args.kwargs["embed"]
            p_view = evt_pview.response.send_message.await_args.kwargs["view"]
            assert isinstance(p_view, ProjectDetailView)
            pending_field = next(f for f in p_embed.fields if "Pending" in f.name)
            assert "`#1` Read Ch 1" in pending_field.value

            # 2. /task edit with no fields opens EditTaskModal
            evt_tedit_modal = interaction(bot)
            await Tasks.task_edit.callback(tasks_cog, evt_tedit_modal, 1)
            modal = evt_tedit_modal.response.send_modal.await_args.args[0]
            assert isinstance(modal, EditTaskModal)
            modal.title_input._value = "Read Ch 1 & 2"
            modal.priority_input._value = "high"
            modal.due_input._value = "2026-11-20"
            modal.description_input._value = "Updated notes"
            evt_modal_sub = interaction(bot)
            await modal.on_submit(evt_modal_sub)
            updated_task = db.get_task_by_id(tid, 1)
            assert updated_task["title"] == "Read Ch 1 & 2"
            assert updated_task["priority"] == "high"
            assert updated_task["due_date"] == "2026-11-20"
            assert updated_task["description"] == "Updated notes"

            # 3. /task edit inline with due_date='clear' and project_id=0 unlinks project
            evt_tedit_inline = interaction(bot)
            await Tasks.task_edit.callback(
                tasks_cog, evt_tedit_inline, 1,
                title="", priority="medium", due_date="clear", description="", project_id=0
            )
            updated_task2 = db.get_task_by_id(tid, 1)
            assert updated_task2["priority"] == "medium"
            assert updated_task2["due_date"] is None
            assert updated_task2["project_id"] is None

            # 4. /task list attaches TaskListView and quick-completing works
            evt_tlist = interaction(bot)
            await Tasks.task_list.callback(tasks_cog, evt_tlist, False, None)
            t_view = evt_tlist.followup.send.await_args.kwargs["view"]
            assert isinstance(t_view, TaskListView)
            select = next(c for c in t_view.children if isinstance(c, _QuickCompleteTaskSelect))
            select._values = ["1"]
            evt_complete = interaction(bot)
            await select.callback(evt_complete)
            assert db.get_task_by_id(tid, 1)["completed"] == 1
            comp_embed = evt_complete.followup.send.await_args.kwargs["embed"]
            assert "Read Ch 1 & 2" in (comp_embed.description or "")

            # 5. /project edit modal + ProjectDetailView.done_btn
            evt_pedit = interaction(bot)
            await Projects.project_edit.callback(proj_cog, evt_pedit, pid)
            p_modal = evt_pedit.response.send_modal.await_args.args[0]
            assert isinstance(p_modal, EditProjectModal)
            p_modal.name_input._value = "Bio Final Exam"
            p_modal.due_input._value = "clear"
            p_modal.desc_input._value = "Comprehensive"
            await p_modal.on_submit(interaction(bot))
            proj_after = db.get_project(pid, 1)
            assert proj_after["name"] == "Bio Final Exam"
            assert proj_after["due_date"] is None
            assert proj_after["description"] == "Comprehensive"

            evt_pdone = interaction(bot)
            await p_view.done_btn.callback(evt_pdone)
            assert db.get_project(pid, 1)["completed"] == 1
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_today_pomodoro_and_interactive_schedule_and_reminders(db):
    from views.today import build_dashboard
    from cogs.schedule import Schedule, ScheduleManageView, _DeleteScheduleBlockSelect
    from cogs.reminders import Reminders, ReminderListView, _CancelReminderSelect, AddReminderModal
    async def run():
        bot = fake_bot(db)
        bot._add_reminder_job = Mock()
        bot.scheduler = SimpleNamespace(remove_job=Mock())
        try:
            sched_cog = Schedule(bot)
            rem_cog = Reminders(bot)
            db.ensure_user(1, "Tester")
            db.add_project(1, "Thesis", "Draft", "2026-12-15")
            db.add_task(1, "Write abstract", "", 25, "high", "2026-11-01")
            db.start_session(1, "Thesis Writing")
            db.start_pomodoro(1, 25, 5, 15, 4)

            # 1. /today shows active Pomodoro and active project count
            evt_today = interaction(bot)
            today_view = await build_dashboard(bot, evt_today)
            serialized = json.dumps(today_view.to_components())
            assert "Current Pomodoro" in serialized
            assert "Thesis Writing" in serialized
            assert "1 active project" in serialized
            assert "Pomodoro controls" in serialized

            # 2. /schedule view attaches ScheduleManageView and _DeleteScheduleBlockSelect removes block in-place
            bid = db.add_schedule_block(1, "Linear Algebra", "monday,wednesday,friday", 10, 0, 60)
            evt_sview = interaction(bot)
            await Schedule.schedule_view.callback(sched_cog, evt_sview)
            s_view = evt_sview.followup.send.await_args.kwargs["view"]
            assert isinstance(s_view, ScheduleManageView)
            del_select = next(c for c in s_view.children if isinstance(c, _DeleteScheduleBlockSelect))
            del_select._values = [str(bid)]
            evt_sdel = interaction(bot)
            await del_select.callback(evt_sdel)
            assert db.get_user_schedule(1) == []
            assert "Removed **Linear Algebra**" in evt_sdel.response.edit_message.await_args.kwargs["content"]

            # 3. /remind add without args opens AddReminderModal; submitting saves reminder
            evt_radd = interaction(bot)
            await Reminders.remind_add.callback(rem_cog, evt_radd)
            r_modal = evt_radd.response.send_modal.await_args.args[0]
            assert isinstance(r_modal, AddReminderModal)
            r_modal.when_input._value = "45m"
            r_modal.message_input._value = "Review flashcards"
            evt_rsub = interaction(bot)
            await r_modal.on_submit(evt_rsub)
            reminders = db.get_user_reminders(1)
            assert len(reminders) == 1
            assert reminders[0]["message"] == "Review flashcards"

            # 4. /remind list attaches ReminderListView and _CancelReminderSelect cancels reminder in-place
            evt_rlist = interaction(bot)
            await Reminders.remind_list.callback(rem_cog, evt_rlist)
            r_view = evt_rlist.response.send_message.await_args.kwargs["view"]
            assert isinstance(r_view, ReminderListView)
            cancel_select = next(c for c in r_view.children if isinstance(c, _CancelReminderSelect))
            cancel_select._values = [str(reminders[0]["id"])]
            evt_rcancel = interaction(bot)
            await cancel_select.callback(evt_rcancel)
            assert db.get_user_reminders(1) == []
            assert "deleted" in evt_rcancel.response.edit_message.await_args.kwargs["content"]
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_export_rewards_checkin_and_temptation_views(db):
    import zipfile
    from cogs.export import Export
    from cogs.rewards import Rewards, RewardShopView, EditRewardModal, _QuickRedeemSelect, RedeemView
    from cogs.checkin import Checkin, CheckinHistoryView
    from cogs.temptation import Temptation, BundleStatusView, BundleEditModal
    async def run():
        bot = fake_bot(db)
        try:
            exp_cog = Export(bot)
            rew_cog = Rewards(bot)
            chk_cog = Checkin(bot)
            tmp_cog = Temptation(bot)
            db.ensure_user(1, "Tester")
            db.add_points(1, 200, "Seed points")
            db.add_project(1, "Capstone", "Final paper", "2026-12-01")
            db.add_schedule_block(1, "Physics", "tuesday,thursday", 14, 0, 90)
            sid = db.start_session(1, "Physics", tags="lab,exam")
            db.end_session(1)

            # 1. /export includes projects, schedule, and session tags/points_earned
            evt_exp = interaction(bot)
            await Export.export.callback(exp_cog, evt_exp)
            exp_kwargs = evt_exp.followup.send.await_args.kwargs
            exp_embed = exp_kwargs["embed"]
            assert any(f.name == "📁 Projects" and f.value == "1" for f in exp_embed.fields)
            assert any(f.name == "📅 Schedule" and f.value == "1" for f in exp_embed.fields)
            zip_file = exp_kwargs["file"]
            zip_file.fp.seek(0)
            with zipfile.ZipFile(zip_file.fp, "r") as zf:
                names = zf.namelist()
                assert any(n.startswith("projects_") for n in names)
                assert any(n.startswith("schedule_") for n in names)
                sess_name = next(n for n in names if n.startswith("sessions_"))
                sess_csv_text = zf.read(sess_name).decode("utf-8")
                assert "tags" in sess_csv_text and "points_earned" in sess_csv_text
                assert "lab,exam" in sess_csv_text

            # 2. /reward edit modal and RewardShopView on /reward list
            rid = db.add_reward(1, "Gaming Break", "30 mins", 50)
            evt_rew_edit = interaction(bot)
            await Rewards.reward_edit.callback(rew_cog, evt_rew_edit, rid)
            rew_modal = evt_rew_edit.response.send_modal.await_args.args[0]
            assert isinstance(rew_modal, EditRewardModal)
            rew_modal.name_input._value = "Anime Episode"
            rew_modal.cost_input._value = "75"
            rew_modal.desc_input._value = "1 episode"
            await rew_modal.on_submit(interaction(bot))
            updated_rew = db.get_reward(rid, 1)
            assert updated_rew["name"] == "Anime Episode" and updated_rew["cost"] == 75

            evt_rew_list = interaction(bot)
            await Rewards.reward_list.callback(rew_cog, evt_rew_list)
            rew_view = evt_rew_list.response.send_message.await_args.kwargs["view"]
            assert isinstance(rew_view, RewardShopView)
            redeem_sel = next(c for c in rew_view.children if isinstance(c, _QuickRedeemSelect))
            redeem_sel._values = [str(rid)]
            evt_redeem = interaction(bot)
            evt_redeem.original_response = AsyncMock()
            await redeem_sel.callback(evt_redeem)
            confirm_view = evt_redeem.response.send_message.await_args.kwargs["view"]
            assert isinstance(confirm_view, RedeemView)

            # 3. CheckinHistoryView range switching + quick check-in button
            evt_chk = interaction(bot)
            await Checkin.checkin_history.callback(chk_cog, evt_chk)
            chk_view = evt_chk.response.send_message.await_args.kwargs["view"]
            assert isinstance(chk_view, CheckinHistoryView)
            assert chk_view.b14.style == discord.ButtonStyle.success
            evt_b30 = interaction(bot)
            await chk_view.b30.callback(evt_b30)
            assert chk_view.b30.style == discord.ButtonStyle.success
            assert "30 days" in evt_b30.response.edit_message.await_args.kwargs["embed"].title
            evt_studied = interaction(bot)
            await chk_view.studied_today_btn.callback(evt_studied)
            assert "Logged today as studied" in evt_studied.response.edit_message.await_args.kwargs["content"]

            # 4. Temptation /bundle status attaches BundleStatusView & BundleEditModal
            evt_bstat = interaction(bot)
            await Temptation.bundle_status.callback(tmp_cog, evt_bstat)
            b_view = evt_bstat.response.send_message.await_args.kwargs["view"]
            assert isinstance(b_view, BundleStatusView)
            assert b_view.clear_btn.disabled
            evt_bedit = interaction(bot)
            await b_view.edit_btn.callback(evt_bedit)
            b_modal = evt_bedit.response.send_modal.await_args.args[0]
            assert isinstance(b_modal, BundleEditModal)
            b_modal.label_input._value = "1 YouTube Video"
            b_modal.rule_input._value = "study_min"
            b_modal.mins_input._value = "30"
            b_modal.url_input._value = "https://youtube.com"
            evt_bsub = interaction(bot)
            await b_modal.on_submit(evt_bsub)
            assert db.get_setting(1, "temptation_bundle_enabled") == "1"
            assert db.get_setting(1, "temptation_bundle_label") == "1 YouTube Video"
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_quests_inventory_and_raid_interactive_views(db):
    from cogs.quests import Quests, QuestsView, _RerollTierButton
    from cogs.economy import Economy, InventoryView, _DrinkPotionSelect
    from cogs.raid import Raid, RaidView
    async def run():
        bot = fake_bot(db)
        try:
            q_cog = Quests(bot)
            eco_cog = Economy(bot)
            raid_cog = Raid(bot)
            db.ensure_user(1, "Tester")
            # Set prestige=2 (unlocks Tactician reroll) and give points + potion inventory
            with db._conn() as conn:
                conn.execute("UPDATE users SET prestige = 2, points = 5000 WHERE user_id = 1")
            db.add_inventory_item(1, "potion", "small_potion", 2)

            # 1. /quests shows progress bars and attaches QuestsView with Tactician reroll buttons
            evt_q = interaction(bot)
            await Quests.quests_cmd.callback(q_cog, evt_q)
            q_kwargs = evt_q.response.send_message.await_args.kwargs
            q_embed = q_kwargs["embed"]
            q_view = q_kwargs["view"]
            assert isinstance(q_view, QuestsView)
            assert any("░" in f.value or "█" in f.value for f in q_embed.fields)
            reroll_btns = [c for c in q_view.children if isinstance(c, _RerollTierButton)]
            assert len(reroll_btns) >= 1
            evt_reroll = interaction(bot)
            await reroll_btns[0].callback(evt_reroll)
            assert "Rerolled" in (evt_reroll.response.edit_message.await_args.kwargs.get("content") or "")

            # 2. /inventory attaches InventoryView, drinks potion via _DrinkPotionSelect, and converts 1 coin
            evt_inv = interaction(bot)
            await Economy.inventory.callback(eco_cog, evt_inv)
            inv_kwargs = evt_inv.response.send_message.await_args.kwargs
            inv_view = inv_kwargs["view"]
            assert isinstance(inv_view, InventoryView)
            drink_sel = next(c for c in inv_view.children if isinstance(c, _DrinkPotionSelect))
            drink_sel._values = ["small_potion"]
            evt_drink = interaction(bot)
            await drink_sel.callback(evt_drink)
            assert len(db.get_active_potions(1)) == 1
            evt_conv = interaction(bot)
            await inv_view.convert_btn.callback(evt_conv)
            assert db.get_user(1)["coins"] >= 1

            # 3. /raid attaches RaidView and switches between Boss Status and Leaderboard
            boss = db.spawn_boss(5000)
            db.add_raid_damage(1, boss["id"], 120)
            evt_raid = interaction(bot)
            await Raid.raid_cmd.callback(raid_cog, evt_raid)
            r_kwargs = evt_raid.followup.send.await_args.kwargs
            r_view = r_kwargs["view"]
            assert isinstance(r_view, RaidView)
            assert r_view.status_btn.style == discord.ButtonStyle.success
            evt_rlb = interaction(bot)
            await r_view.lb_btn.callback(evt_rlb)
            assert r_view.lb_btn.style == discord.ButtonStyle.success
            lb_embed = evt_rlb.response.edit_message.await_args.kwargs["embed"]
            assert "Raid Leaderboard" in lb_embed.title
            assert "120 dmg" in lb_embed.description
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_profile_leaderboard_badges_and_who_interactive_views(db):
    from cogs.profile import Profile, ProfileView, LeaderboardView
    from cogs.badges import Badges, BadgesView, _FeaturedBadgeSelect
    from cogs.social import Social, WhoStudyingView, _QuickCheerSelect
    async def run():
        bot = fake_bot(db)
        try:
            prof_cog = Profile(bot)
            badge_cog = Badges(bot)
            soc_cog = Social(bot)
            bot.cogs["Social"] = soc_cog
            bot.cogs["Badges"] = badge_cog

            db.ensure_user(1, "Tester")
            db.ensure_user(2, "Buddy")
            db.award_badge(1, "boss_slayer", 1)
            db.award_badge(1, "boss_slayer", 4)
            db.award_badge(1, "centurion", 6000)

            # 1. /badges deduplicates multi-tier badges, attaches BadgesView, and _FeaturedBadgeSelect updates featured badges
            evt_b = interaction(bot)
            await Badges.badges_cmd.callback(badge_cog, evt_b)
            b_kwargs = evt_b.response.send_message.await_args.kwargs
            b_embed = b_kwargs["embed"]
            b_view = b_kwargs["view"]
            assert isinstance(b_view, BadgesView)
            assert "2/" in b_embed.description
            feat_sel = next(c for c in b_view.children if isinstance(c, _FeaturedBadgeSelect))
            feat_sel._values = ["boss_slayer", "centurion"]
            evt_fsub = interaction(bot)
            await feat_sel.callback(evt_fsub)
            assert db.get_featured_badges(1) == ["boss_slayer", "centurion"]

            # 2. /profile shows Today minutes & featured badges and attaches ProfileView
            evt_p = interaction(bot)
            await Profile.profile_cmd.callback(prof_cog, evt_p, None)
            p_kwargs = evt_p.response.send_message.await_args.kwargs
            p_embed = p_kwargs["embed"]
            p_view = p_kwargs["view"]
            assert isinstance(p_view, ProfileView)
            assert any(f.name == "📌 Today" for f in p_embed.fields)
            assert any(f.name == "🏅 Badges" and "Boss Slayer" in f.value for f in p_embed.fields)

            # 3. /leaderboard attaches LeaderboardView and switches categories in-place
            evt_lb = interaction(bot)
            await Profile.leaderboard_cmd.callback(prof_cog, evt_lb, "xp")
            lb_view = evt_lb.response.send_message.await_args.kwargs["view"]
            assert isinstance(lb_view, LeaderboardView)
            assert lb_view.xp_btn.style == discord.ButtonStyle.success
            evt_lb_streak = interaction(bot)
            await lb_view.streak_btn.callback(evt_lb_streak)
            assert lb_view.streak_btn.style == discord.ButtonStyle.success
            assert "Streak Leaderboard" in evt_lb_streak.response.edit_message.await_args.kwargs["embed"].title

            # 4. /who attaches WhoStudyingView and _QuickCheerSelect cheers active studier
            db.start_session(2, "Organic Chemistry")
            evt_who = interaction(bot)
            await Social.who.callback(soc_cog, evt_who)
            who_view = evt_who.followup.send.await_args.kwargs["view"]
            assert isinstance(who_view, WhoStudyingView)
            cheer_sel = next(c for c in who_view.children if isinstance(c, _QuickCheerSelect))
            cheer_sel._values = ["2"]
            evt_cheer = interaction(bot)
            await cheer_sel.callback(evt_cheer)
            assert "Cheer sent to **Buddy**" in evt_cheer.response.edit_message.await_args.kwargs["content"]
            assert db.get_cheers_received(2) == 1
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_shop_gacha_and_cosmetics_customization(db):
    from cogs.shop import Shop, ShopView, GachaResultView
    from cogs.economy import Economy, InventoryView, CosmeticsModal
    from cogs.profile import Profile
    async def run():
        bot = fake_bot(db)
        try:
            shop_cog = Shop(bot)
            eco_cog = Economy(bot)
            prof_cog = Profile(bot)
            bot.cogs["Shop"] = shop_cog

            db.ensure_user(1, "Tester")
            with db._conn() as conn:
                conn.execute("UPDATE users SET coins = 100, prestige = 3 WHERE user_id = 1")

            # 1. /shop shows prestige-discounted Emergency Save (2c) and attaches ShopView
            evt_shop = interaction(bot)
            await Shop.shop_cmd.callback(shop_cog, evt_shop)
            shop_kwargs = evt_shop.response.send_message.await_args.kwargs
            shop_embed = shop_kwargs["embed"]
            shop_view = shop_kwargs["view"]
            assert isinstance(shop_view, ShopView)
            assert any("**2c**" in f.value for f in shop_embed.fields)  # Resilient perk discount on Emergency Save
            assert any(opt.label == "Emergency Save (2c)" for opt in shop_view.select_item.options)

            # 2. Buy suffix_title and role_color via ShopView.select_item (view stays interactive)
            shop_view.select_item._values = ["suffix_title"]
            evt_buy1 = interaction(bot)
            await shop_view.select_item.callback(evt_buy1)
            buy1_kwargs = evt_buy1.edit_original_response.await_args.kwargs
            assert "Suffix Title" in buy1_kwargs["embed"].description
            assert isinstance(buy1_kwargs["view"], ShopView)

            shop_view.select_item._values = ["role_color"]
            evt_buy2 = interaction(bot)
            await shop_view.select_item.callback(evt_buy2)
            buy2_kwargs = evt_buy2.edit_original_response.await_args.kwargs
            assert "Role Color" in buy2_kwargs["embed"].description

            # 3. 1-click Gacha pull from ShopView and Pull Again from GachaResultView
            evt_gacha = interaction(bot)
            await shop_view.gacha_bronze_btn.callback(evt_gacha)
            g_embed = evt_gacha.response.edit_message.await_args.kwargs["embed"]
            assert "Bronze Gacha" in g_embed.description

            evt_gcmd = interaction(bot)
            await Shop.gacha_cmd.callback(shop_cog, evt_gcmd, "bronze")
            g_view = evt_gcmd.followup.send.await_args.kwargs["view"]
            assert isinstance(g_view, GachaResultView)
            evt_again = interaction(bot)
            await g_view.pull_again_btn.callback(evt_again)
            assert "Bronze Gacha" in evt_again.response.edit_message.await_args.kwargs["embed"].description

            # 4. Customize cosmetics from /inventory -> CosmeticsModal and verify on /profile
            evt_inv = interaction(bot)
            await Economy.inventory.callback(eco_cog, evt_inv)
            inv_view = evt_inv.response.send_message.await_args.kwargs["view"]
            assert isinstance(inv_view, InventoryView)
            assert any(getattr(c, "label", "") == "Customize Cosmetics" for c in inv_view.children)
            evt_cos = interaction(bot)
            await inv_view.cosmetics_btn.callback(evt_cos)
            cos_modal = evt_cos.response.send_modal.await_args.args[0]
            assert isinstance(cos_modal, CosmeticsModal)
            cos_modal.suffix_input._value = "the Relentless"
            cos_modal.color_input._value = "#FF5733"
            evt_csub = interaction(bot)
            await cos_modal.on_submit(evt_csub)

            user_after = db.get_user(1)
            assert user_after["suffix_title"] == "the Relentless"
            assert user_after["role_color_hex"] == "FF5733"

            evt_prof = interaction(bot)
            await Profile.profile_cmd.callback(prof_cog, evt_prof, None)
            p_embed = evt_prof.response.send_message.await_args.kwargs["embed"]
            assert "the Relentless" in p_embed.title
            assert p_embed.color.value == 0xFF5733
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_study_history_goals_and_stats_navigation_views(db):
    from cogs.study import Study, StudyHistoryView, _HistorySubjectFilterSelect, GoalsView, EditGoalsModal
    from cogs.stats import Stats, StatsDashboardView, SubjectBreakdownView
    async def run():
        bot = fake_bot(db)
        try:
            study_cog = Study(bot)
            stats_cog = Stats(bot)
            db.ensure_user(1, "Tester")

            # Seed 8 sessions across 2 subjects with tags and notes
            for idx in range(8):
                subj = "Algorithms" if idx % 2 == 0 else "Japanese"
                db.start_session(1, subj, tags="review,exam", allowed_member=True)
                if idx == 7:
                    db.add_session_note(1, "Finished dynamic programming chapter")
                db.end_session(1)

            # 1. /study history shows tags + note snippet, pagination, and subject filter
            evt_hist = interaction(bot)
            await Study.study_history.callback(study_cog, evt_hist)
            h_kwargs = evt_hist.response.send_message.await_args.kwargs
            h_embed = h_kwargs["embed"]
            h_view = h_kwargs["view"]
            assert isinstance(h_view, StudyHistoryView)
            assert "Page 1/2" in h_embed.footer.text
            assert any("`review`" in f.value for f in h_embed.fields)
            assert any("Finished dynamic programming chapter" in f.value for f in h_embed.fields)

            evt_next = interaction(bot)
            await h_view.next_btn.callback(evt_next)
            next_embed = evt_next.response.edit_message.await_args.kwargs["embed"]
            assert "Page 2/2" in next_embed.footer.text

            filt_sel = next(c for c in h_view.children if isinstance(c, _HistorySubjectFilterSelect))
            filt_sel._values = ["Algorithms"]
            evt_filt = interaction(bot)
            await filt_sel.callback(evt_filt)
            filt_embed = evt_filt.response.edit_message.await_args.kwargs["embed"]
            assert "Study History — Algorithms" in filt_embed.title
            assert len(filt_embed.fields) == 4

            # 2. /goals view attaches GoalsView, opens EditGoalsModal, toggles adaptive, and clears day overrides
            evt_goals = interaction(bot)
            await Study.goals_view.callback(study_cog, evt_goals)
            g_view = evt_goals.followup.send.await_args.kwargs["view"]
            assert isinstance(g_view, GoalsView)
            assert g_view.clear_overrides_btn.disabled

            evt_gedit = interaction(bot)
            await g_view.edit_btn.callback(evt_gedit)
            g_modal = evt_gedit.response.send_modal.await_args.args[0]
            assert isinstance(g_modal, EditGoalsModal)
            g_modal.default_input._value = "120"
            g_modal.day_input._value = "sat"
            g_modal.day_mins_input._value = "0"
            evt_gsub = interaction(bot)
            await g_modal.on_submit(evt_gsub)
            u_goals = db.get_user(1)
            assert u_goals["daily_goal_minutes"] == 120
            assert u_goals["goal_sat"] == 0

            g_view2 = evt_gsub.response.edit_message.await_args.kwargs["view"]
            assert not g_view2.clear_overrides_btn.disabled
            evt_gclear = interaction(bot)
            await g_view2.clear_overrides_btn.callback(evt_gclear)
            assert db.get_user(1)["goal_sat"] is None

            # 3. /stats attaches StatsDashboardView and switches seamlessly to Subjects and Week tabs
            evt_stats = interaction(bot)
            await Stats.stats.callback(stats_cog, evt_stats)
            s_view = evt_stats.followup.send.await_args.kwargs["view"]
            assert isinstance(s_view, StatsDashboardView)
            assert s_view.overview_btn.style == discord.ButtonStyle.success

            evt_subj = interaction(bot)
            await s_view.subjects_btn.callback(evt_subj)
            subj_view = evt_subj.response.edit_message.await_args.kwargs["view"]
            assert isinstance(subj_view, SubjectBreakdownView)
            assert subj_view.tab_subjects.style == discord.ButtonStyle.success

            evt_back = interaction(bot)
            await subj_view.tab_overview.callback(evt_back)
            back_embed = evt_back.response.edit_message.await_args.kwargs["embed"]
            assert "Your Study Dashboard" in back_embed.title
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_pomodoro_solo_and_group_interactive_upgrades(db):
    from cogs.pomodoro import Pomodoro, PomodoroSoloView, GroupJoinedView, GroupStatusView
    async def run():
        bot = fake_bot(db)
        cog = Pomodoro(bot)
        try:
            db.ensure_user(2, "Peer")
            db.add_schedule_block(1, "Quantum Mechanics", "monday", 10, 0, 60)

            # 1. Subject autocomplete works on /pomodoro start and /group_pomo start
            choices = await cog.pomo_start_subject_autocomplete(interaction(bot), "quant")
            assert any(c.value == "Quantum Mechanics" for c in choices)
            g_choices = await cog.group_start_subject_autocomplete(interaction(bot), "quant")
            assert any(c.value == "Quantum Mechanics" for c in g_choices)

            # 2. /pomodoro start and /pomodoro status attach PomodoroSoloView; status_btn edits in-place; skip_btn keeps view
            evt_pstart = interaction(bot)
            await Pomodoro.pomo_start.callback(cog, evt_pstart, 25, 5, 15, 0, "Quantum Mechanics")
            p_view = evt_pstart.followup.send.await_args.kwargs["view"]
            assert isinstance(p_view, PomodoroSoloView)

            evt_pstatus = interaction(bot)
            evt_pstatus.message = SimpleNamespace(edit=AsyncMock())
            await p_view.status_btn.callback(evt_pstatus)
            assert isinstance(evt_pstatus.response.edit_message.await_args.kwargs["view"], PomodoroSoloView)

            evt_pskip = interaction(bot)
            evt_pskip.message = SimpleNamespace(edit=AsyncMock())
            await p_view.skip_btn.callback(evt_pskip)
            evt_pskip.message.edit.assert_awaited_once()
            assert isinstance(evt_pskip.followup.send.await_args.kwargs["view"], PomodoroSoloView)
            assert db.get_active_pomodoro(1)["current_phase"] == "break"

            evt_pstop = interaction(bot)
            evt_pstop.message = SimpleNamespace(edit=AsyncMock())
            await p_view.stop_btn.callback(evt_pstop)
            assert db.get_active_pomodoro(1) is None

            # 3. /group_pomo start, /group_pomo join (attaches GroupJoinedView), and /group_pomo status (attaches GroupStatusView)
            evt_gstart = interaction(bot, 1)
            evt_gstart.channel_id = 55
            evt_gstart.original_response = AsyncMock(return_value=SimpleNamespace(id=777))
            await Pomodoro.group_start.callback(cog, evt_gstart, 25, 5, 15, 4, "Quantum Group")
            lobby = db.get_user_group_lobby(1)
            assert lobby is not None

            evt_gjoin = interaction(bot, 2)
            await Pomodoro.group_join.callback(cog, evt_gjoin, lobby["code"])
            join_view = evt_gjoin.response.send_message.await_args.kwargs["view"]
            assert isinstance(join_view, GroupJoinedView)

            evt_gstatus = interaction(bot, 1)
            await Pomodoro.group_status.callback(cog, evt_gstatus)
            gs_view = evt_gstatus.response.send_message.await_args.kwargs["view"]
            assert isinstance(gs_view, GroupStatusView)
            # Host in waiting state sees Begin Session button
            assert any(getattr(c, "label", "") == "Begin Session" for c in gs_view.children)

            evt_gvote = interaction(bot, 1)
            await gs_view.vote_btn.callback(evt_gvote)
            assert db.get_group_lobby_vote_count(lobby["id"]) == 1

            evt_gbegin = interaction(bot, 1)
            await gs_view.begin_btn.callback(evt_gbegin)
            assert db.get_group_lobby_by_id(lobby["id"])["state"] == "active"
        finally:
            cog.cog_unload()
            bot.db_worker.close()
    asyncio.run(run())



def test_tutorial_help_and_streak_interactive_views(db):
    async def run():
        from cogs.tutorial import TutorialNavView
        from bot import HelpNavView, HelpTopicSelect, _build_help_embed
        from cogs.study import Study, StreakView, GoalsView
        from cogs.stats import Stats, StatsDashboardView

        bot = fake_bot(db)
        study_cog = Study(bot)
        stats_cog = Stats(bot)
        bot.cogs["Study"] = study_cog
        bot.cogs["Stats"] = stats_cog

        try:
            # 1. TutorialNavView prev/next/overview buttons (both regular and Lite mode)
            tut_view = TutorialNavView(is_lite=False, current_idx=0)
            assert tut_view.overview_btn.disabled is True
            assert tut_view.prev_btn.disabled is True
            assert tut_view.next_btn.disabled is False

            evt_next = interaction(bot)
            await tut_view.next_btn.callback(evt_next)
            next_view = evt_next.response.edit_message.await_args.kwargs["view"]
            assert isinstance(next_view, TutorialNavView)
            assert next_view.current_idx == 1
            assert next_view.overview_btn.disabled is False
            assert next_view.prev_btn.disabled is False

            # Lite mode jumps from chapter 3 to chapter 8
            lite_tut = TutorialNavView(is_lite=True, current_idx=3)
            evt_lite_next = interaction(bot)
            await lite_tut.next_btn.callback(evt_lite_next)
            lite_next_view = evt_lite_next.response.edit_message.await_args.kwargs["view"]
            assert lite_next_view.current_idx == 8

            # 2. HelpNavView topic selection, overview button, and tutorial button
            help_view = HelpNavView(is_lite=False, topic_index=0)
            assert help_view.overview_btn.disabled is True
            select = next(c for c in help_view.children if isinstance(c, HelpTopicSelect))
            select._values = ["1"]
            evt_topic = interaction(bot)
            await select.callback(evt_topic)
            topic_view = evt_topic.response.edit_message.await_args.kwargs["view"]
            assert isinstance(topic_view, HelpNavView)
            assert topic_view.topic_index == 1
            assert topic_view.overview_btn.disabled is False

            evt_overview = interaction(bot)
            await topic_view.overview_btn.callback(evt_overview)
            reset_view = evt_overview.response.edit_message.await_args.kwargs["view"]
            assert reset_view.topic_index == 0

            evt_open_tut = interaction(bot)
            await reset_view.tutorial_btn.callback(evt_open_tut)
            assert type(evt_open_tut.response.edit_message.await_args.kwargs["view"]).__name__ == "TutorialNavView"

            # 3. /streak attaches StreakView and supports Refresh, Today's Goal, and Full Dashboard
            db.ensure_user(1, "Tester")
            evt_streak = interaction(bot)
            await Study.streak.callback(study_cog, evt_streak)
            s_embed = evt_streak.followup.send.await_args.kwargs["embed"]
            s_view = evt_streak.followup.send.await_args.kwargs["view"]
            assert isinstance(s_view, StreakView)
            assert any(f.name == "📌 Today" for f in s_embed.fields)

            evt_sgoal = interaction(bot)
            await s_view.goal_btn.callback(evt_sgoal)
            assert isinstance(evt_sgoal.response.edit_message.await_args.kwargs["view"], GoalsView)

            evt_sstats = interaction(bot)
            await s_view.stats_btn.callback(evt_sstats)
            assert isinstance(evt_sstats.response.edit_message.await_args.kwargs["view"], StatsDashboardView)
        finally:
            study_cog.cog_unload()
            bot.db_worker.close()
    asyncio.run(run())



def test_project_list_points_reward_and_task_history_views(db):
    async def run():
        from cogs.projects import Projects, ProjectListView, ProjectDetailView, AddProjectModal, _ProjectSelect
        from cogs.rewards import Rewards, PointsView, RewardHistoryView, RewardShopView
        from cogs.tasks import Tasks, TaskHistoryView, TaskListView
        from cogs.economy import Economy

        bot = fake_bot(db)
        proj_cog = Projects(bot)
        rew_cog = Rewards(bot)
        task_cog = Tasks(bot)
        econ_cog = Economy(bot)

        try:
            db.ensure_user(1, "Tester")

            # 1. /project list attaches ProjectListView, AddProjectModal creates project, _ProjectSelect opens ProjectDetailView, list_btn returns
            evt_plist = interaction(bot)
            await Projects.project_list.callback(proj_cog, evt_plist)
            pl_view = evt_plist.response.send_message.await_args.kwargs["view"]
            assert isinstance(pl_view, ProjectListView)

            modal = AddProjectModal(proj_cog, 1)
            modal.name_input._value = "Linear Algebra"
            modal.due_input._value = "2026-12-15"
            modal.desc_input._value = "Eigenvalues & SVD"
            evt_psub = interaction(bot)
            await modal.on_submit(evt_psub)
            pl_view2 = evt_psub.response.edit_message.await_args.kwargs["view"]
            assert isinstance(pl_view2, ProjectListView)
            p_select = next(c for c in pl_view2.children if isinstance(c, _ProjectSelect))
            p_select._values = [p_select.options[0].value]

            evt_popen = interaction(bot)
            await p_select.callback(evt_popen)
            detail_view = evt_popen.response.edit_message.await_args.kwargs["view"]
            assert isinstance(detail_view, ProjectDetailView)

            evt_pback = interaction(bot)
            await detail_view.list_btn.callback(evt_pback)
            assert isinstance(evt_pback.response.edit_message.await_args.kwargs["view"], ProjectListView)

            # 2. /points attaches PointsView with 1-click Convert 1 Coin & Personal Shop navigation
            db.add_points(1, 2500, "Bonus")
            evt_pts = interaction(bot)
            await Rewards.points.callback(rew_cog, evt_pts)
            pts_view = evt_pts.response.send_message.await_args.kwargs["view"]
            assert isinstance(pts_view, PointsView)

            evt_conv = interaction(bot)
            await pts_view.convert_btn.callback(evt_conv)
            assert db.get_user(1)["coins"] == 1
            assert isinstance(evt_conv.edit_original_response.await_args.kwargs["view"], PointsView)

            # 3. /reward history attaches RewardHistoryView & switches to RewardShopView
            rid = db.add_reward(1, "Coffee Break", "Latte", 50)
            db.redeem_reward(1, rid)
            evt_rhist = interaction(bot)
            await Rewards.reward_history.callback(rew_cog, evt_rhist)
            rh_view = evt_rhist.response.send_message.await_args.kwargs["view"]
            assert isinstance(rh_view, RewardHistoryView)

            evt_rshop = interaction(bot)
            await rh_view.shop_btn.callback(evt_rshop)
            shop_view = evt_rshop.response.edit_message.await_args.kwargs["view"]
            assert isinstance(shop_view, RewardShopView)

            evt_rback = interaction(bot)
            await shop_view.history_btn.callback(evt_rback)
            assert isinstance(evt_rback.response.edit_message.await_args.kwargs["view"], RewardHistoryView)

            # 4. /task history attaches TaskHistoryView & switches to TaskListView
            tid1 = db.add_task(1, "Done Task", "", 10, "medium", None)
            tid2 = db.add_task(1, "Pending Task", "", 15, "high", None)
            db.complete_task_with_review(tid1, 1)

            evt_thist = interaction(bot)
            await Tasks.task_history.callback(task_cog, evt_thist)
            th_view = evt_thist.response.send_message.await_args.kwargs["view"]
            assert isinstance(th_view, TaskHistoryView)

            evt_tpend = interaction(bot)
            await th_view.pending_btn.callback(evt_tpend)
            tl_view = evt_tpend.response.edit_message.await_args.kwargs["view"]
            assert isinstance(tl_view, TaskListView)

            evt_thback = interaction(bot)
            await tl_view.history_btn.callback(evt_thback)
            assert isinstance(evt_thback.response.edit_message.await_args.kwargs["view"], TaskHistoryView)

            # 5. /prestige under Level 50 includes Prestige Roadmap embed
            evt_pres = interaction(bot)
            await Economy.prestige.callback(econ_cog, evt_pres)
            p_embed = evt_pres.response.send_message.await_args.kwargs["embed"]
            assert "Prestige Roadmap" in p_embed.title
            assert len(p_embed.fields) == 5
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_settings_interactive_toggles_and_shop_inventory_cross_nav(db):
    async def run():
        bot = fake_bot(db)
        try:
            from cogs.profile import Profile
            from cogs.shop import Shop, ShopView
            from cogs.economy import Economy, InventoryView
            from views.forms import PreferencesView, _QuickDmToggleSelect

            prof_cog = Profile(bot)
            shop_cog = Shop(bot)
            econ_cog = Economy(bot)
            bot.cogs["Profile"] = prof_cog
            bot.cogs["Shop"] = shop_cog
            bot.cogs["Economy"] = econ_cog

            db.ensure_user(1, "Tester")

            # 1. /settings builds embed with 1-click Ghost, Cheers, and DM toggle select
            evt_set = interaction(bot)
            await Profile.settings_cmd.callback(prof_cog, evt_set)
            set_view = evt_set.followup.send.await_args.kwargs["view"]
            assert isinstance(set_view, PreferencesView)

            evt_ghost = interaction(bot)
            await set_view.ghost_btn.callback(evt_ghost)
            assert db.get_user(1)["ghost_mode"] == 1
            assert "Ghost Mode **enabled**" in evt_ghost.response.edit_message.await_args.kwargs["content"]

            evt_cheer = interaction(bot)
            await set_view.cheers_btn.callback(evt_cheer)
            assert db.get_user(1)["block_cheers"] == 1
            assert "Cheers now **blocked**" in evt_cheer.response.edit_message.await_args.kwargs["content"]

            dm_sel = next(c for c in set_view.children if isinstance(c, _QuickDmToggleSelect))
            dm_sel._values = ["morning_briefing"]
            evt_dm = interaction(bot)
            await dm_sel.callback(evt_dm)
            assert not db.get_dm_enabled(1, "morning_briefing")
            assert "Morning Briefing" in evt_dm.response.edit_message.await_args.kwargs["content"]

            # 2. /shop -> buy The Beacon -> switch to InventoryView -> switch back to ShopView
            db.add_coins(1, 15)

            evt_shop = interaction(bot)
            await Shop.shop_cmd.callback(shop_cog, evt_shop)
            sv = evt_shop.response.send_message.await_args.kwargs["view"]
            assert isinstance(sv, ShopView)

            sv.select_item._values = ["the_beacon"]
            evt_beacon = interaction(bot)
            await sv.select_item.callback(evt_beacon)
            beacon_embed = evt_beacon.edit_original_response.await_args.kwargs["embed"]
            assert "The Beacon is Lit" in beacon_embed.title
            assert db.get_user(1)["coins"] == 5
            assert db.get_active_beacon(0) is not None

            evt_to_inv = interaction(bot)
            await sv.inventory_btn.callback(evt_to_inv)
            iv = evt_to_inv.response.edit_message.await_args.kwargs["view"]
            assert isinstance(iv, InventoryView)

            evt_to_shop = interaction(bot)
            await iv.shop_btn.callback(evt_to_shop)
            sv2 = evt_to_shop.response.edit_message.await_args.kwargs["view"]
            assert isinstance(sv2, ShopView)
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave14_rating_breaks_checkin_social_and_admin_dashboard(db):
    async def run():
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from cogs.study import SessionRatingView, BreakSuggestionView
        from cogs.checkin import Checkin, CheckinHistoryView, CheckinNoteModal
        from cogs.social import Social, CheerSentView, WhoStudyingView
        from cogs.admin import Admin, AdminDashboardView

        bot = fake_bot(db)
        bot.owner_id = 1
        bot._add_reminder_job = MagicMock()
        checkin_cog = Checkin(bot)
        social_cog = Social(bot)
        admin_cog = Admin(bot)
        bot.cogs["Checkin"] = checkin_cog
        bot.cogs["Social"] = social_cog
        bot.cogs["Admin"] = admin_cog

        try:
            db.ensure_user(1, "Tester")
            db.ensure_user(2, "Friend")

            # 1. SessionRatingView skip_rating_btn -> BreakSuggestionView -> break_10_btn
            sid = db.start_session(1, "Math", 30, source_guild_id=100, allowed_member=True)
            db.end_session(1, "")
            rv = SessionRatingView(bot, 1, sid, 7)
            evt_skip = interaction(bot)
            await rv.skip_rating_btn.callback(evt_skip)
            bv = evt_skip.response.edit_message.await_args.kwargs["view"]
            assert isinstance(bv, BreakSuggestionView)
            assert bv.start_break.label == "Suggested (7m)"

            evt_b10 = interaction(bot)
            await bv.break_10_btn.callback(evt_b10)
            b_embed = evt_b10.response.edit_message.await_args.kwargs["embed"]
            assert "10 min" in b_embed.title
            assert len(db.get_user_reminders(1)) == 1

            # 2. CheckinNoteModal and CheckinHistoryView note display
            modal = CheckinNoteModal(checkin_cog, 1, active_days=14)
            modal.studied_input._value = "yes"
            modal.note_input._value = "Solved 20 PDE problems"
            evt_cmod = interaction(bot)
            await modal.on_submit(evt_cmod)
            c_embed = evt_cmod.response.edit_message.await_args.kwargs["embed"]
            assert "Solved 20 PDE problems" in c_embed.description
            assert isinstance(evt_cmod.response.edit_message.await_args.kwargs["view"], CheckinHistoryView)

            # 3. /cheer attaches CheerSentView -> who_btn transitions to WhoStudyingView
            db.start_session(2, "Physics", 45, source_guild_id=100, allowed_member=True)
            evt_cheer = interaction(bot)
            target_user = SimpleNamespace(id=2, display_name="Friend")
            await Social.cheer.callback(social_cog, evt_cheer, target=target_user)
            cs_view = evt_cheer.response.send_message.await_args.kwargs["view"]
            assert isinstance(cs_view, CheerSentView)

            evt_who = interaction(bot)
            await cs_view.who_btn.callback(evt_who)
            who_view = evt_who.response.edit_message.await_args.kwargs["view"]
            assert isinstance(who_view, WhoStudyingView)

            # 4. /admin health attaches AdminDashboardView and switches between status & usage
            evt_adm = interaction(bot)
            await Admin.health.callback(admin_cog, evt_adm)
            adm_view = evt_adm.followup.send.await_args.kwargs["view"]
            assert isinstance(adm_view, AdminDashboardView)

            evt_st = interaction(bot)
            await adm_view.status_btn.callback(evt_st)
            assert "Admin status" in evt_st.response.edit_message.await_args.kwargs["embed"].title

            evt_us = interaction(bot)
            await adm_view.usage_btn.callback(evt_us)
            assert "Usage report" in evt_us.response.edit_message.await_args.kwargs["embed"].title
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave15_bundle_today_onboarding_and_export_segments(db):
    async def run():
        import zipfile
        from datetime import datetime, timedelta, timezone
        from cogs.temptation import Temptation, BundleStatusView
        from cogs.export import Export
        from cogs.stats import Stats, StatsDashboardView
        from views.today import build_dashboard, DashboardAction
        from views.onboarding import OnboardingView
        from views.forms import StartStudyModal

        bot = fake_bot(db)
        tmp_cog = Temptation(bot)
        exp_cog = Export(bot)
        stats_cog = Stats(bot)
        bot.cogs["Temptation"] = tmp_cog
        bot.cogs["Export"] = exp_cog
        bot.cogs["Stats"] = stats_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")

            # 1. Temptation /bundle set rich embed + 1-click rule switchers + clear
            evt_bset = interaction(bot)
            await Temptation.bundle_set.callback(
                tmp_cog, evt_bset, label="1 Episode of Attack on Titan", rule="pomo_work", study_minutes=30, url="https://crunchyroll.com"
            )
            bset_kwargs = evt_bset.response.send_message.await_args.kwargs
            b_embed = bset_kwargs["embed"]
            b_view = bset_kwargs["view"]
            assert isinstance(b_view, BundleStatusView)
            assert "Temptation Bundling — Active" in b_embed.title
            assert b_view.rule_pomo_work_btn.style == discord.ButtonStyle.success
            assert b_view.rule_study_min_btn.style == discord.ButtonStyle.secondary

            evt_switch_rule = interaction(bot)
            await b_view.rule_study_min_btn.callback(evt_switch_rule)
            assert db.get_setting(1, "temptation_bundle_rule") == "study_minutes"
            assert b_view.rule_study_min_btn.style == discord.ButtonStyle.success
            sw_embed = evt_switch_rule.response.edit_message.await_args.kwargs["embed"]
            assert any(f.name == "📏 Min Focus" and "30m" in f.value for f in sw_embed.fields)

            # 2. /today dashboard shows pending reminders, active temptation bundle, and Stats action button
            db.add_reminder(1, "Submit problem set", datetime.now(timezone.utc) + timedelta(minutes=30))
            evt_today = interaction(bot)
            today_view = await build_dashboard(bot, evt_today)
            serialized = json.dumps(today_view.to_components())
            assert "Submit problem set" in serialized
            assert "1 Episode of Attack on Titan" in serialized
            assert "Stats" in serialized

            # Click Stats button on TodayView -> opens StatsDashboardView
            stats_btn = next(
                item
                for row in today_view.children
                if isinstance(row, discord.ui.ActionRow)
                for item in row.children
                if isinstance(item, DashboardAction) and item.action == "stats"
            )
            evt_stats = interaction(bot)
            await stats_btn.callback(evt_stats)
            assert isinstance(evt_stats.followup.send.await_args.kwargs["view"], StatsDashboardView)

            # Clear bundle and verify buttons disable in-place
            evt_bclear = interaction(bot)
            await b_view.clear_btn.callback(evt_bclear)
            assert b_view.clear_btn.disabled
            assert b_view.rule_study_min_btn.disabled

            # 3. OnboardingView.start_study opens StartStudyModal
            ob_view = OnboardingView(bot, 1)
            evt_ob_study = interaction(bot)
            await ob_view.start_study.callback(evt_ob_study)
            assert isinstance(evt_ob_study.response.send_modal.await_args.args[0], StartStudyModal)

            # 4. Multi-segment session export in session_segments.csv
            sid = db.start_session(1, "Calculus", 60, source_guild_id=99, allowed_member=True, tags="hw,ch1")
            db.switch_active_session_segment(1, subject="Linear Algebra", tags="matrix", expected_session_id=sid)
            db.end_session(1, "Finished both")

            segs = db.get_all_session_segments(1)
            assert len(segs) == 2
            assert [s["subject"] for s in segs] == ["Calculus", "Linear Algebra"]

            evt_exp = interaction(bot)
            await Export.export.callback(exp_cog, evt_exp)
            exp_kwargs = evt_exp.followup.send.await_args.kwargs
            exp_embed = exp_kwargs["embed"]
            assert any(f.name == "🔀 Segments" and f.value == "2" for f in exp_embed.fields)
            zip_file = exp_kwargs["file"]
            zip_file.fp.seek(0)
            with zipfile.ZipFile(zip_file.fp, "r") as zf:
                seg_name = next(n for n in zf.namelist() if n.startswith("session_segments_"))
                seg_csv_text = zf.read(seg_name).decode("utf-8")
                assert "Calculus" in seg_csv_text and "Linear Algebra" in seg_csv_text
                assert "matrix" in seg_csv_text
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave16_badge_progress_shop_beacon_schedule_and_reminders(db):
    async def run():
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock
        from cogs.badges import Badges, BadgesView
        from cogs.shop import Shop
        from cogs.schedule import Schedule, ScheduleManageView
        from cogs.reminders import Reminders, ReminderListView

        bot = fake_bot(db)
        bot._remove_reminder_job = MagicMock()
        badges_cog = Badges(bot)
        shop_cog = Shop(bot)
        sched_cog = Schedule(bot)
        rem_cog = Reminders(bot)
        bot.cogs["Badges"] = badges_cog
        bot.cogs["Shop"] = shop_cog
        bot.cogs["Schedule"] = sched_cog
        bot.cogs["Reminders"] = rem_cog

        try:
            db.ensure_user(1, "Tester")

            # 1. /badges with 0 badges attaches BadgesView -> switch to Progress tab -> /badge progress
            evt_bdg = interaction(bot)
            await Badges.badges_cmd.callback(badges_cog, evt_bdg)
            b_view = evt_bdg.response.send_message.await_args.kwargs["view"]
            assert isinstance(b_view, BadgesView)
            assert b_view.earned_btn.style == discord.ButtonStyle.success

            evt_prog_tab = interaction(bot)
            await b_view.progress_btn.callback(evt_prog_tab)
            prog_embed = evt_prog_tab.response.edit_message.await_args.kwargs["embed"]
            prog_view = evt_prog_tab.response.edit_message.await_args.kwargs["view"]
            assert "Badge Catalog & Progress" in prog_embed.title
            assert prog_view.progress_btn.style == discord.ButtonStyle.success

            # 2. /beacon with exactly 10 coins triggers both check_beacon_badge (1/3 progress) and calculated_risk unlock (0 coins left)
            db.add_coins(1, 10)
            evt_beacon = interaction(bot)
            await Shop.beacon_cmd.callback(shop_cog, evt_beacon)
            assert db.get_user(1)["coins"] == 0
            all_prog = db.get_all_badge_progress(1)
            assert all_prog.get("the_beacon") == 1
            unlocked = {b["badge_key"] for b in db.get_badges(1)}
            assert "calculated_risk" in unlocked

            # 3. /schedule add attaches ScheduleManageView -> toggle_dms_btn toggles dm_schedule_reminders
            evt_sadd = interaction(bot)
            await Schedule.schedule_add.callback(
                sched_cog, evt_sadd, subject="Organic Chemistry", days="MWF", hour=9, minute=0, duration=90
            )
            s_view = evt_sadd.followup.send.await_args.kwargs["view"]
            assert isinstance(s_view, ScheduleManageView)
            assert db.get_dm_enabled(1, "schedule_reminders")

            evt_stoggle = interaction(bot)
            await s_view.toggle_dms_btn.callback(evt_stoggle)
            assert not db.get_dm_enabled(1, "schedule_reminders")
            assert "Disabled" in evt_stoggle.response.edit_message.await_args.kwargs["content"]

            # 4. ReminderListView clear_all_btn clears all pending reminders
            db.add_reminder(1, "Check lab notebook", datetime.now(timezone.utc) + timedelta(minutes=20))
            db.add_reminder(1, "Email TA", datetime.now(timezone.utc) + timedelta(minutes=45))
            evt_rlist = interaction(bot)
            await Reminders.remind_list.callback(rem_cog, evt_rlist)
            r_view = evt_rlist.response.send_message.await_args.kwargs["view"]
            assert isinstance(r_view, ReminderListView)
            assert not r_view.clear_all_btn.disabled

            evt_rclear = interaction(bot)
            await r_view.clear_all_btn.callback(evt_rclear)
            assert len(db.get_user_reminders(1)) == 0
            new_r_view = evt_rclear.response.edit_message.await_args.kwargs["view"]
            assert new_r_view.clear_all_btn.disabled
            assert "Cleared **2** upcoming reminder(s)" in evt_rclear.response.edit_message.await_args.kwargs["content"]
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave17_forms_quick_save_stats_cross_nav_and_planning_event_view(db):
    async def run():
        from cogs.tasks import Tasks, TaskListView
        from cogs.schedule import Schedule, ScheduleManageView
        from cogs.stats import Stats, StatsDashboardView
        from cogs.study import Study, GoalsView, StudyHistoryView
        from cogs.planning import Planning, StudyEventCreatedView
        from cogs.pomodoro import Pomodoro
        from views.forms import TaskDraftView, ScheduleModal, PreferencesModal, PreferencesView

        bot = fake_bot(db)
        tasks_cog = Tasks(bot)
        sched_cog = Schedule(bot)
        stats_cog = Stats(bot)
        study_cog = Study(bot)
        plan_cog = Planning(bot)
        pomo_cog = Pomodoro(bot)
        bot.cogs["Tasks"] = tasks_cog
        bot.cogs["Schedule"] = sched_cog
        bot.cogs["Stats"] = stats_cog
        bot.cogs["Study"] = study_cog
        bot.cogs["Planning"] = plan_cog
        bot.cogs["Pomodoro"] = pomo_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")

            # 1. TaskDraftView.quick_save saves task in 1 click and attaches TaskListView
            data = {
                "title": "Finish Problem Set 4",
                "description": "Chapters 5-6",
                "priority": "high",
                "project_id": None,
                "review": False,
                "source_url": None,
            }
            draft = TaskDraftView(bot, 1, data)
            evt_qsave = interaction(bot)
            await draft.quick_save.callback(evt_qsave)
            q_kwargs = evt_qsave.response.edit_message.await_args.kwargs
            assert "Finish Problem Set 4" in q_kwargs["embed"].description
            assert isinstance(q_kwargs["view"], TaskListView)
            assert len(db.get_user_tasks(1)) == 1

            # 2. ScheduleModal.on_submit attaches ScheduleManageView & PreferencesModal.on_submit attaches PreferencesView + embed
            s_form = ScheduleModal(bot, 1, "America/New_York")
            s_form.subject._value = "Linear Algebra"
            s_form.days._values = ["monday", "wednesday"]
            s_form.time._value = "14:00"
            s_form.duration._value = "60"
            evt_sform = interaction(bot)
            evt_sform.response.is_done = Mock(return_value=True)
            await s_form.on_submit(evt_sform)
            assert isinstance(evt_sform.followup.send.await_args.kwargs["view"], ScheduleManageView)

            p_form = PreferencesModal(bot, 1, db.get_user(1), {})
            p_form.zone._value = "America/Chicago"
            p_form.ghost._value = True
            p_form.cheers._value = False
            p_form.notifications[0]._values = ["schedule_reminders"]
            p_form.notifications[1]._values = []
            evt_pform = interaction(bot)
            evt_pform.response.is_done = Mock(return_value=True)
            await p_form.on_submit(evt_pform)
            p_kwargs = evt_pform.followup.send.await_args.kwargs
            assert isinstance(p_kwargs["view"], PreferencesView)
            assert "Settings" in p_kwargs["embed"].title

            # 3. /goals set attaches GoalsView; StatsDashboardView cross-navigates to GoalsView and StudyHistoryView; _build_week_embed shows Top Subject & Top Tag
            sid = db.start_session(1, "Quantum Mechanics", 45, source_guild_id=99, allowed_member=True, tags="spin,dirac")
            with db._conn() as conn:
                old_start = (datetime.now(timezone.utc) - timedelta(minutes=45)).replace(tzinfo=None).isoformat(timespec="seconds")
                conn.execute("UPDATE study_sessions SET started_at = ? WHERE id = ?", (old_start, sid))
                conn.execute("UPDATE study_session_segments SET started_at = ? WHERE session_id = ?", (old_start, sid))
            db.end_session(1, "Finished wavefunctions")
            db.set_session_rating(sid, 5)

            evt_gset = interaction(bot)
            await Study.goals_set.callback(study_cog, evt_gset, minutes=120)
            assert isinstance(evt_gset.response.send_message.await_args.kwargs["view"], GoalsView)

            week_embed = await stats_cog._build_week_embed(1)
            field_names = {f.name: f.value for f in week_embed.fields}
            assert "Quantum Mechanics" in field_names.get("🏆 Top Subject", "")
            assert "#spin" in field_names.get("🏷️ Top Tag", "") or "#dirac" in field_names.get("🏷️ Top Tag", "")
            assert "⭐⭐⭐⭐⭐" in field_names.get("🎯 Avg Focus", "")

            sd_view = StatsDashboardView(stats_cog, 1, active_tab="overview")
            evt_to_goals = interaction(bot)
            await sd_view.goals_btn.callback(evt_to_goals)
            assert isinstance(evt_to_goals.response.edit_message.await_args.kwargs["view"], GoalsView)

            evt_to_hist = interaction(bot)
            await sd_view.history_btn.callback(evt_to_hist)
            assert isinstance(evt_to_hist.response.edit_message.await_args.kwargs["view"], StudyHistoryView)

            # 4. Planning.event attaches StudyEventCreatedView -> start_group_pomo_btn creates lobby
            evt_plan = interaction(bot)
            evt_plan.response.is_done = Mock(return_value=True)
            evt_plan.guild = SimpleNamespace(
                create_scheduled_event=AsyncMock(return_value=SimpleNamespace(url="https://discord.com/events/99/42"))
            )
            evt_plan.channel = SimpleNamespace(name="study-hall")
            evt_plan.permissions = SimpleNamespace(create_events=True)
            start_dt = datetime.now(timezone.utc) + timedelta(hours=2)
            await Planning.event.callback(plan_cog, evt_plan, "Thermodynamics", start_dt, 50)
            ev_view = evt_plan.followup.send.await_args.kwargs["view"]
            assert isinstance(ev_view, StudyEventCreatedView)

            evt_gp = interaction(bot)
            evt_gp.channel_id = 1234
            evt_gp.original_response = AsyncMock(return_value=SimpleNamespace(id=5678))
            await ev_view.start_group_pomo_btn.callback(evt_gp)
            lobby = db.get_user_group_lobby(1)
            assert lobby is not None and lobby["subject"] == "Thermodynamics"
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave18_multiselect_tasks_undo_nav_and_project_task_modal(db):
    async def run():
        from cogs.tasks import Tasks, TaskListView, UndoBatchTaskView, _QuickCompleteTaskSelect
        from cogs.projects import Projects, ProjectDetailView, AddProjectTaskModal

        bot = fake_bot(db)
        tasks_cog = Tasks(bot)
        proj_cog = Projects(bot)
        bot.cogs["Tasks"] = tasks_cog
        bot.cogs["Projects"] = proj_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")

            # 1. /project add attaches ProjectDetailView -> AddProjectTaskModal adds linked task -> project_tasks_btn opens TaskListView
            evt_padd = interaction(bot)
            await Projects.project_add.callback(proj_cog, evt_padd, name="Final Thesis", due_date="12/15/2026", description="Senior research")
            p_view = evt_padd.response.send_message.await_args.kwargs["view"]
            assert isinstance(p_view, ProjectDetailView)
            pid = p_view.project_id

            t_modal = AddProjectTaskModal(proj_cog, 1, pid)
            t_modal.title_input._value = "Draft Literature Review"
            t_modal.points_input._value = "30"
            t_modal.priority_input._value = "high"
            t_modal.due_input._value = ""
            t_modal.description_input._value = "At least 15 papers"
            evt_tmod = interaction(bot)
            await t_modal.on_submit(evt_tmod)
            assert "Draft Literature Review" in evt_tmod.response.edit_message.await_args.kwargs["content"]

            evt_ptasks = interaction(bot)
            await p_view.project_tasks_btn.callback(evt_ptasks)
            tl_view = evt_ptasks.response.edit_message.await_args.kwargs["view"]
            assert isinstance(tl_view, TaskListView)
            assert tl_view.project_id == pid

            # 2. /task add attaches TaskListView; multi-select _QuickCompleteTaskSelect completes multiple tasks in batch
            evt_tadd1 = interaction(bot)
            await Tasks.task_add.callback(tasks_cog, evt_tadd1, title="Outline Methodology", points=20, priority="medium", project_id=pid)
            tl_after_add = evt_tadd1.followup.send.await_args.kwargs["view"]
            assert isinstance(tl_after_add, TaskListView)

            evt_tadd2 = interaction(bot)
            await Tasks.task_add.callback(tasks_cog, evt_tadd2, title="Run Experiments", points=40, priority="high", project_id=pid)
            tl_view2 = evt_tadd2.followup.send.await_args.kwargs["view"]
            select = next(c for c in tl_view2.children if isinstance(c, _QuickCompleteTaskSelect))
            assert select.max_values == 3

            # Select 2 tasks at once -> triggers _task_complete_many_inner and attaches UndoBatchTaskView
            select._values = ["1", "2"]
            evt_batch = interaction(bot)
            await select.callback(evt_batch)
            b_kwargs = evt_batch.followup.send.await_args.kwargs
            assert "2 Tasks Complete!" in b_kwargs["embed"].title
            undo_batch_view = b_kwargs["view"]
            assert isinstance(undo_batch_view, UndoBatchTaskView)

            # Click Pending Tasks on UndoBatchTaskView -> shows remaining task #3 in TaskListView
            evt_rem = interaction(bot)
            await undo_batch_view.tasks_btn.callback(evt_rem)
            rem_view = evt_rem.response.edit_message.await_args.kwargs["view"]
            assert isinstance(rem_view, TaskListView)
            rem_embed = evt_rem.response.edit_message.await_args.kwargs["embed"]
            assert "Run Experiments" in rem_embed.fields[0].value
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave19_economy_rewards_quests_raid_flows(db):
    async def run():
        from cogs.economy import Economy, InventoryView
        from cogs.rewards import Rewards, RewardShopView, RedeemView
        from cogs.quests import Quests, QuestsView
        from cogs.raid import Raid, RaidView
        from cogs.shop import Shop

        bot = fake_bot(db)
        econ_cog = Economy(bot)
        rewards_cog = Rewards(bot)
        quests_cog = Quests(bot)
        raid_cog = Raid(bot)
        shop_cog = Shop(bot)
        bot.cogs["Economy"] = econ_cog
        bot.cogs["Rewards"] = rewards_cog
        bot.cogs["Quests"] = quests_cog
        bot.cogs["Raid"] = raid_cog
        bot.cogs["Shop"] = shop_cog

        try:
            db.ensure_user(1, "Tester")
            db.add_points(1, 2500, "test")
            db.add_inventory_item(1, "potion", "small_potion", 1)

            # 1. /use_potion & /convert attach InventoryView
            evt_pot = interaction(bot)
            await Economy.use_potion.callback(econ_cog, evt_pot, which="small_potion")
            assert isinstance(evt_pot.followup.send.await_args.kwargs["view"], InventoryView)

            evt_conv = interaction(bot)
            await Economy.convert.callback(econ_cog, evt_conv, amount=1)
            assert isinstance(evt_conv.followup.send.await_args.kwargs["view"], InventoryView)

            # 2. /reward add, /reward edit, RedeemView.confirm attach RewardShopView
            evt_radd = interaction(bot)
            await Rewards.reward_add.callback(rewards_cog, evt_radd, name="Ice Cream", cost=50, description="Treat")
            r_view = evt_radd.response.send_message.await_args.kwargs["view"]
            assert isinstance(r_view, RewardShopView)
            rid = db.get_rewards(1)[0]["id"]

            evt_redit = interaction(bot)
            await Rewards.reward_edit.callback(rewards_cog, evt_redit, reward_id=rid, name="Gelato", cost=60)
            assert isinstance(evt_redit.response.send_message.await_args.kwargs["view"], RewardShopView)

            evt_rred = interaction(bot)
            await Rewards.reward_redeem.callback(rewards_cog, evt_rred, reward_id=rid)
            red_view = evt_rred.response.send_message.await_args.kwargs["view"]
            assert isinstance(red_view, RedeemView)

            evt_rconf = interaction(bot)
            await red_view.confirm.callback(evt_rconf)
            assert isinstance(evt_rconf.response.edit_message.await_args.kwargs["view"], RewardShopView)

            # 3. /raid shows Your Rank & Participation Loot; RaidView cross-navigates to Quests
            boss = db.spawn_boss(1000)
            db.add_raid_damage(1, boss["id"], 45)
            evt_raid = interaction(bot)
            await Raid.raid_cmd.callback(raid_cog, evt_raid)
            r_embed = evt_raid.followup.send.await_args.kwargs["embed"]
            r_fields = {f.name: f.value for f in r_embed.fields}
            assert r_fields["📊 Your Rank"] == "#1 of 1"
            assert "15 more dmg needed" in r_fields["🎁 Participation Loot"]
            rv = evt_raid.followup.send.await_args.kwargs["view"]
            assert isinstance(rv, RaidView)

            evt_rq = interaction(bot)
            await rv.quests_btn.callback(evt_rq)
            qv = evt_rq.response.edit_message.await_args.kwargs["view"]
            assert isinstance(qv, QuestsView)
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave20_profile_duo_leaderboard_and_who_flows(db, monkeypatch):
    async def run():
        from cogs.profile import Profile, ProfileView, DuoView, LeaderboardView
        from cogs.social import Social, WhoStudyingView
        from cogs.badges import Badges, BadgesView
        import cogs.profile as profile_module
        monkeypatch.setattr(profile_module, "DUO_LEADERBOARD_ORDER", (1, 2))
        monkeypatch.setattr(profile_module, "DUO_LEADERBOARD_USER_IDS", frozenset({1, 2}))

        bot = fake_bot(db)
        prof_cog = Profile(bot)
        soc_cog = Social(bot)
        badges_cog = Badges(bot)
        bot.cogs["Profile"] = prof_cog
        bot.cogs["Social"] = soc_cog
        bot.cogs["Badges"] = badges_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")
            db.ensure_user(2, "Buddy")
            db.send_cheer(2, 1)
            db.activate_potion(1, "potion_small_potion", 1.5, 2)

            # 1. /profile shows Cheers and Active Buff, and ProfileView has Badges/Stats/Inventory/Settings
            evt_p = interaction(bot)
            await Profile.profile_cmd.callback(prof_cog, evt_p, None)
            p_embed = evt_p.response.send_message.await_args.kwargs["embed"]
            p_fields = {f.name: f.value for f in p_embed.fields}
            assert p_fields["📣 Cheers"] == "1"
            assert "1.5x XP" in p_fields["🧪 Active Buff"]
            p_view = evt_p.response.send_message.await_args.kwargs["view"]
            assert isinstance(p_view, ProfileView)

            evt_pb = interaction(bot)
            await p_view.badges_btn.callback(evt_pb)
            assert isinstance(evt_pb.response.edit_message.await_args.kwargs["view"], BadgesView)

            # 2. /duo attaches DuoView and refreshes in-place
            duo_uid = 1
            evt_duo = interaction(bot, duo_uid)
            await Profile.duo_cmd.callback(prof_cog, evt_duo)
            duo_view = evt_duo.followup.send.await_args.kwargs["view"]
            assert isinstance(duo_view, DuoView)
            evt_dref = interaction(bot, duo_uid)
            await duo_view.refresh_btn.callback(evt_dref)
            assert "Duo Leaderboard" in evt_dref.response.edit_message.await_args.kwargs["embed"].title

            # 3. /who attaches WhoStudyingView even when empty, and shows target/tags when active
            evt_who_empty = interaction(bot)
            await Social.who.callback(soc_cog, evt_who_empty)
            who_empty_view = evt_who_empty.followup.send.await_args.kwargs["view"]
            assert isinstance(who_empty_view, WhoStudyingView)

            db.start_session(2, "Calculus", target_minutes=45, tags="math,exam")
            evt_who = interaction(bot)
            await Social.who.callback(soc_cog, evt_who)
            who_embed = evt_who.followup.send.await_args.kwargs["embed"]
            assert "45m" in who_embed.description
            assert "#math" in who_embed.description
            who_view = evt_who.followup.send.await_args.kwargs["view"]

            # 4. WhoStudyingView.lb_btn opens LeaderboardView -> profile_btn opens ProfileView
            evt_wlb = interaction(bot)
            await who_view.lb_btn.callback(evt_wlb)
            lb_view = evt_wlb.response.edit_message.await_args.kwargs["view"]
            assert isinstance(lb_view, LeaderboardView)
            evt_lbp = interaction(bot)
            await lb_view.profile_btn.callback(evt_lbp)
            assert isinstance(evt_lbp.response.edit_message.await_args.kwargs["view"], ProfileView)
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave21_study_history_goals_no_active_session_and_pomo_subject(db):
    async def run():
        from cogs.study import (
            Study,
            NoActiveSessionView,
            StudyHistoryView,
            GoalsView,
            StreakView,
            BreakSuggestionView,
            PostSessionNavView,
        )
        from cogs.pomodoro import build_pomo_embed
        from views.forms import StartStudyModal

        bot = fake_bot(db)
        study_cog = Study(bot)
        bot.cogs["Study"] = study_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")
            db.start_session(1, subject="Biochemistry")
            db.end_session(1, notes="Reviewed glycolysis")

            # 1. /study status when idle attaches NoActiveSessionView -> history_btn opens StudyHistoryView
            evt_status = interaction(bot)
            await Study.study_status.callback(study_cog, evt_status)
            idle_view = evt_status.followup.send.await_args.kwargs["view"]
            assert isinstance(idle_view, NoActiveSessionView)

            evt_hist = interaction(bot)
            await idle_view.history_btn.callback(evt_hist)
            hist_view = evt_hist.response.edit_message.await_args.kwargs["view"]
            assert isinstance(hist_view, StudyHistoryView)

            # 2. StudyHistoryView with subject_filter pre-fills StartStudyModal default_subject
            hist_filtered = StudyHistoryView(study_cog, 1, [], subject_filter="Biochemistry")
            evt_start_mod = interaction(bot)
            await hist_filtered.start_study_btn.callback(evt_start_mod)
            sent_modal = evt_start_mod.response.send_modal.await_args.args[0]
            assert isinstance(sent_modal, StartStudyModal)
            assert sent_modal.subject.default == "Biochemistry"

            # 3. GoalsView.streak_btn navigates to StreakView
            evt_gv = interaction(bot)
            await Study.goals_view.callback(study_cog, evt_gv)
            g_view = evt_gv.followup.send.await_args.kwargs["view"]
            assert isinstance(g_view, GoalsView)
            evt_gs = interaction(bot)
            await g_view.streak_btn.callback(evt_gs)
            assert isinstance(evt_gs.response.edit_message.await_args.kwargs["view"], StreakView)

            # 4. BreakSuggestionView attaches PostSessionNavView
            bs_view = BreakSuggestionView(bot, 1, 5)
            evt_nb = interaction(bot)
            await bs_view.no_break.callback(evt_nb)
            assert isinstance(evt_nb.response.edit_message.await_args.kwargs["view"], PostSessionNavView)

            # 5. build_pomo_embed displays Subject field
            p_embed = build_pomo_embed(
                {
                    "current_phase": "work",
                    "total_cycles": 1,
                    "work_minutes": 25,
                    "break_minutes": 5,
                    "subject": "Linear Algebra",
                },
                live=False,
            )
            p_fields = {f.name: f.value for f in p_embed.fields}
            assert p_fields["📚 Subject"] == "Linear Algebra"
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave22_shop_economy_badges_checkin_and_temptation(db):
    async def run():
        from cogs.shop import Shop, ShopView, GachaResultView
        from cogs.economy import Economy, InventoryView, PrestigeRoadmapView
        from cogs.badges import Badges, BadgesView, _BadgeCategoryFilterSelect
        from cogs.checkin import Checkin, CheckinHistoryView
        from cogs.temptation import Temptation, BundleStatusView
        from cogs.profile import Profile, ProfileView
        from cogs.study import Study, StreakView

        bot = fake_bot(db)
        shop_cog = Shop(bot)
        econ_cog = Economy(bot)
        badge_cog = Badges(bot)
        checkin_cog = Checkin(bot)
        temp_cog = Temptation(bot)
        prof_cog = Profile(bot)
        study_cog = Study(bot)
        bot.cogs["Shop"] = shop_cog
        bot.cogs["Economy"] = econ_cog
        bot.cogs["Badges"] = badge_cog
        bot.cogs["Checkin"] = checkin_cog
        bot.cogs["Temptation"] = temp_cog
        bot.cogs["Profile"] = prof_cog
        bot.cogs["Study"] = study_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")
            db.add_coins(1, 20)
            db.set_cosmetics(1, suffix_title="Archmage", role_color_hex="F1C40F")

            # 1. /beacon attaches ShopView and updates shop embed with active beacon + coin cap + freezes
            evt_bcn = interaction(bot)
            await Shop.beacon_cmd.callback(shop_cog, evt_bcn)
            assert isinstance(evt_bcn.followup.send.await_args.kwargs["view"], ShopView)
            shop_embed, _ = await shop_cog._build_shop_embed(1)
            assert "/50" in shop_embed.description
            assert "freezes" in shop_embed.description
            social_val = next(f.value for f in shop_embed.fields if f.name == "📢 Social")
            assert "Server Beacon is currently LIT" in social_val

            # 2. GachaResultView tier switcher buttons work
            g_view = GachaResultView(shop_cog, 1, "bronze")
            evt_g = interaction(bot)
            await g_view.silver_btn.callback(evt_g)
            assert g_view.tier == "silver"
            assert g_view.silver_btn.style == discord.ButtonStyle.success

            # 3. /inventory shows Equipped Cosmetics and Profile button navigates to ProfileView
            inv_embed, items = await econ_cog._build_inventory_embed(1)
            inv_fields = {f.name: f.value for f in inv_embed.fields}
            assert "Archmage" in inv_fields["🎨 Equipped Cosmetics"]
            assert "#F1C40F" in inv_fields["🎨 Equipped Cosmetics"]
            inv_view = InventoryView(econ_cog, 1, items)
            evt_ip = interaction(bot)
            await inv_view.profile_btn.callback(evt_ip)
            assert isinstance(evt_ip.response.edit_message.await_args.kwargs["view"], ProfileView)

            # 4. /prestige when < Level 50 attaches PrestigeRoadmapView
            evt_pr = interaction(bot)
            await Economy.prestige.callback(econ_cog, evt_pr)
            assert isinstance(evt_pr.response.send_message.await_args.kwargs["view"], PrestigeRoadmapView)

            # 5. BadgesView category filter dropdown filters progress embed
            b_embed, u_earned, feat = await badge_cog._build_badge_progress_embed(1, category="Raid")
            assert "Raid" in b_embed.title
            assert len(b_embed.fields) == 1
            b_view = BadgesView(badge_cog, 1, u_earned, feat, active_tab="progress", category_filter="Raid")
            assert any(isinstance(c, _BadgeCategoryFilterSelect) for c in b_view.children)

            # 6. /adaptive attaches CheckinHistoryView and streak_btn opens StreakView
            evt_ad = interaction(bot)
            await Checkin.adaptive.callback(checkin_cog, evt_ad, True)
            ch_view = evt_ad.response.send_message.await_args.kwargs["view"]
            assert isinstance(ch_view, CheckinHistoryView)
            evt_str = interaction(bot)
            await ch_view.streak_btn.callback(evt_str)
            assert isinstance(evt_str.response.edit_message.await_args.kwargs["view"], StreakView)

            # 7. /bundle clear attaches BundleStatusView and toggle_dm_btn flips temptation_bundle DM setting
            evt_bc = interaction(bot)
            await Temptation.bundle_clear.callback(temp_cog, evt_bc)
            bs_view = evt_bc.response.send_message.await_args.kwargs["view"]
            assert isinstance(bs_view, BundleStatusView)
            before_dm = db.get_dm_enabled(1, "temptation_bundle")
            evt_tdm = interaction(bot)
            await bs_view.toggle_dm_btn.callback(evt_tdm)
            assert db.get_dm_enabled(1, "temptation_bundle") == (not before_dm)
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave23_tasks_projects_schedule_reminders(db):
    async def run():
        from cogs.tasks import Tasks, TaskListView, TaskHistoryView
        from cogs.projects import Projects, ProjectListView, ConfirmDeleteView
        from cogs.schedule import Schedule, ScheduleManageView
        from cogs.reminders import Reminders, ReminderListView
        from datetime import datetime, timezone, timedelta

        bot = fake_bot(db)
        tasks_cog = Tasks(bot)
        proj_cog = Projects(bot)
        sched_cog = Schedule(bot)
        rem_cog = Reminders(bot)
        bot.cogs["Tasks"] = tasks_cog
        bot.cogs["Projects"] = proj_cog
        bot.cogs["Schedule"] = sched_cog
        bot.cogs["Reminders"] = rem_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")

            # 1. /task delete attaches TaskListView, empty /task history attaches TaskHistoryView,
            #    and TaskListView reviews_btn / projects_btn work
            t_num = db.add_task(1, "Temp Task", "", 10, "medium", None)
            evt_td = interaction(bot)
            await Tasks.task_delete.callback(tasks_cog, evt_td, t_num)
            tl_view = evt_td.response.send_message.await_args.kwargs["view"]
            assert isinstance(tl_view, TaskListView)

            evt_rev = interaction(bot)
            await tl_view.reviews_btn.callback(evt_rev)
            rev_view = evt_rev.response.edit_message.await_args.kwargs["view"]
            assert isinstance(rev_view, TaskListView)
            assert rev_view.reviews_only is True
            assert rev_view.reviews_btn.label == "All Tasks"

            evt_proj_nav = interaction(bot)
            await rev_view.projects_btn.callback(evt_proj_nav)
            assert isinstance(evt_proj_nav.response.edit_message.await_args.kwargs["view"], ProjectListView)

            evt_th = interaction(bot)
            await Tasks.task_history.callback(tasks_cog, evt_th)
            th_view = evt_th.response.send_message.await_args.kwargs["view"]
            assert isinstance(th_view, TaskHistoryView)
            assert hasattr(th_view, "add_btn")

            # 2. /project done is ephemeral and attaches ProjectListView, and ProjectListView.tasks_btn opens TaskListView
            pid = db.add_project(1, "Bio Project", "", None)
            evt_pd = interaction(bot)
            await Projects.project_done.callback(proj_cog, evt_pd, pid)
            assert evt_pd.response.send_message.await_args.kwargs["ephemeral"] is True
            pl_view = evt_pd.response.send_message.await_args.kwargs["view"]
            assert isinstance(pl_view, ProjectListView)

            evt_pt = interaction(bot)
            await pl_view.tasks_btn.callback(evt_pt)
            assert isinstance(evt_pt.response.edit_message.await_args.kwargs["view"], TaskListView)

            pid2 = db.add_project(1, "Chem Project", "", None)
            cd_view = ConfirmDeleteView(bot, pid2, 1, "Chem Project")
            evt_cd = interaction(bot)
            await cd_view.confirm.callback(evt_cd)
            assert isinstance(evt_cd.response.edit_message.await_args.kwargs["view"], ProjectListView)

            # 3. /schedule delete attaches ScheduleManageView, and clear_all_btn + reminders_btn work
            bid1 = db.add_schedule_block(1, "Math", "monday", 9, 0, 60)
            bid2 = db.add_schedule_block(1, "Physics", "tuesday", 10, 0, 60)
            evt_sd = interaction(bot)
            await Schedule.schedule_delete.callback(sched_cog, evt_sd, bid1)
            sm_view = evt_sd.response.send_message.await_args.kwargs["view"]
            assert isinstance(sm_view, ScheduleManageView)
            assert sm_view.clear_all_btn.disabled is False

            evt_sc = interaction(bot)
            await sm_view.clear_all_btn.callback(evt_sc)
            assert len(db.get_user_schedule(1)) == 0
            sm_after = evt_sc.response.edit_message.await_args.kwargs["view"]
            assert sm_after.clear_all_btn.disabled is True

            evt_sr = interaction(bot)
            await sm_after.reminders_btn.callback(evt_sr)
            assert isinstance(evt_sr.response.edit_message.await_args.kwargs["view"], ReminderListView)

            # 4. /remind delete attaches ReminderListView, and schedule_btn opens ScheduleManageView
            rid = db.add_reminder(1, "Review notes", datetime.now(timezone.utc) + timedelta(hours=1))
            evt_rd = interaction(bot)
            await Reminders.remind_delete.callback(rem_cog, evt_rd, rid)
            rl_view = evt_rd.response.send_message.await_args.kwargs["view"]
            assert isinstance(rl_view, ReminderListView)

            evt_rs = interaction(bot)
            await rl_view.schedule_btn.callback(evt_rs)
            assert isinstance(evt_rs.response.edit_message.await_args.kwargs["view"], ScheduleManageView)
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave24_help_tutorial_checkin_onboarding_planning_export(db):
    async def run():
        import zipfile
        from datetime import datetime, timezone, timedelta
        from bot import HelpNavView, CheckinView
        from cogs.tutorial import TutorialNavView
        from cogs.checkin import Checkin, CheckinHistoryView, CheckinNoteModal
        from cogs.tasks import Tasks
        from cogs.reminders import Reminders, AddReminderModal
        from cogs.planning import StudyEventCreatedView
        from cogs.export import Export
        from views.onboarding import OnboardingView
        from views.forms import StartStudyModal, TaskModal

        bot = fake_bot(db)
        checkin_cog = Checkin(bot)
        tasks_cog = Tasks(bot)
        rem_cog = Reminders(bot)
        export_cog = Export(bot)
        bot.cogs["Checkin"] = checkin_cog
        bot.cogs["Tasks"] = tasks_cog
        bot.cogs["Reminders"] = rem_cog
        bot.cogs["Export"] = export_cog
        bot.get_cog = lambda name: bot.cogs.get(name)

        try:
            db.ensure_user(1, "Tester")

            # 1. HelpNavView Prev/Next & TutorialNavView Compact /help cross-navigation
            h_view = HelpNavView(is_lite=False, topic_index=0)
            assert h_view.prev_btn.disabled is True
            assert h_view.next_btn.disabled is False
            evt_hn = interaction(bot)
            await h_view.next_btn.callback(evt_hn)
            h_view_1 = evt_hn.response.edit_message.await_args.kwargs["view"]
            assert isinstance(h_view_1, HelpNavView)
            assert h_view_1.topic_index == 1

            t_view = TutorialNavView(is_lite=False, current_idx=2)
            evt_th = interaction(bot)
            await t_view.help_btn.callback(evt_th)
            assert isinstance(evt_th.response.edit_message.await_args.kwargs["view"], HelpNavView)

            # 2. CheckinView yes/no attaches CheckinHistoryView and note_btn opens CheckinNoteModal
            cv = CheckinView(bot, 1, "2026-10-11")
            evt_cn = interaction(bot)
            await cv.note_btn.callback(evt_cn)
            assert isinstance(evt_cn.response.send_modal.await_args.args[0], CheckinNoteModal)

            evt_cy = interaction(bot)
            await cv.yes.callback(evt_cy)
            assert isinstance(evt_cy.response.edit_message.await_args.kwargs["view"], CheckinHistoryView)

            # 3. OnboardingView create_task opens TaskModal
            ob_view = OnboardingView(bot, 1)
            evt_ob = interaction(bot)
            await ob_view.create_task.callback(evt_ob)
            assert isinstance(evt_ob.response.send_modal.await_args.args[0], TaskModal)

            # 4. StudyEventCreatedView start_solo_study_btn & remind_event_btn
            ev_view = StudyEventCreatedView(bot, 1, "Organic Chemistry", duration=60)
            evt_solo = interaction(bot)
            await ev_view.start_solo_study_btn.callback(evt_solo)
            solo_modal = evt_solo.response.send_modal.await_args.args[0]
            assert isinstance(solo_modal, StartStudyModal)
            assert solo_modal.subject.default == "Organic Chemistry"

            evt_rem = interaction(bot)
            await ev_view.remind_event_btn.callback(evt_rem)
            rem_modal = evt_rem.response.send_modal.await_args.args[0]
            assert isinstance(rem_modal, AddReminderModal)
            assert "Organic Chemistry" in rem_modal.message_input.default

            # 5. /export includes reminders CSV and Reminders summary field
            db.add_reminder(1, "Submit lab report", datetime.now(timezone.utc) + timedelta(hours=2))
            evt_exp = interaction(bot)
            await Export.export.callback(export_cog, evt_exp)
            exp_kwargs = evt_exp.followup.send.await_args.kwargs
            exp_embed = exp_kwargs["embed"]
            exp_fields = {f.name: f.value for f in exp_embed.fields}
            assert exp_fields["⏰ Reminders"] == "1"
            zf_file = exp_kwargs["file"]
            zf_file.fp.seek(0)
            with zipfile.ZipFile(zf_file.fp, "r") as zf:
                names = zf.namelist()
                rem_csv_name = next(n for n in names if n.startswith("reminders_"))
                rem_csv_text = zf.read(rem_csv_name).decode("utf-8")
                assert "Submit lab report" in rem_csv_text
        finally:
            bot.db_worker.close()
    asyncio.run(run())



def test_wave25_study_pomo_rewards_export_tasks_social_shop_help_navigation(db):
    async def run():
        from bot import HelpNavView
        from cogs.tutorial import TutorialNavView
        from cogs.study import (
            Study,
            StudySessionControlsView,
            StudyHistoryView,
            NoActiveSessionView,
            StreakView,
            GoalsView,
            SessionNoteModal,
            SessionSwitchModal,
        )
        from cogs.pomodoro import Pomodoro, PomodoroSoloView, NoActivePomodoroView, QuickPomoModal
        from cogs.rewards import (
            Rewards,
            RewardShopView,
            RewardHistoryView,
            PointsView,
            EditRewardModal,
            _QuickEditRewardSelect,
        )
        from cogs.export import Export, ExportCompleteView
        from cogs.tasks import Tasks, UndoTaskView, UndoBatchTaskView, TaskListView
        from cogs.social import Social, CheerSentView, WhoStudyingView
        from cogs.economy import Economy, PrestigeRoadmapView
        from cogs.shop import Shop, ShopView
        from cogs.stats import Stats, StatsDashboardView
        from cogs.profile import Profile, ProfileView, LeaderboardView
        from views.forms import StartStudyModal, PreferencesView

        bot = fake_bot(db)
        study_cog = Study(bot)
        pomo_cog = Pomodoro(bot)
        rewards_cog = Rewards(bot)
        export_cog = Export(bot)
        tasks_cog = Tasks(bot)
        social_cog = Social(bot)
        economy_cog = Economy(bot)
        shop_cog = Shop(bot)
        stats_cog = Stats(bot)
        profile_cog = Profile(bot)
        bot.cogs["Study"] = study_cog
        bot.cogs["Pomodoro"] = pomo_cog
        bot.cogs["Rewards"] = rewards_cog
        bot.cogs["Export"] = export_cog
        bot.cogs["Tasks"] = tasks_cog
        bot.cogs["Social"] = social_cog
        bot.cogs["Economy"] = economy_cog
        bot.cogs["Shop"] = shop_cog
        bot.cogs["Stats"] = stats_cog
        bot.cogs["Profile"] = profile_cog
        db.ensure_user(1, "Tester")

        try:
            # 1. /study start while active + /study switch, /study note, /study extend attach StudySessionControlsView
            db.start_session(1, "Physics", target_minutes=45)
            evt_start_dup = interaction(bot)
            await Study.study_start.callback(study_cog, evt_start_dup, subject="Chemistry")
            dup_kwargs = evt_start_dup.followup.send.await_args.kwargs
            assert isinstance(dup_kwargs["view"], StudySessionControlsView)
            assert any(f.name == "Status" for f in dup_kwargs["embed"].fields)

            evt_switch = interaction(bot)
            await Study.study_switch.callback(study_cog, evt_switch, subject="Linear Algebra")
            assert isinstance(evt_switch.followup.send.await_args.kwargs["view"], StudySessionControlsView)

            evt_note = interaction(bot)
            await Study.study_note.callback(study_cog, evt_note, text="Solved eigenvalues")
            assert isinstance(evt_note.response.send_message.await_args.kwargs["view"], StudySessionControlsView)

            evt_ext = interaction(bot)
            await Study.study_extend.callback(study_cog, evt_ext, minutes=15)
            assert isinstance(evt_ext.response.send_message.await_args.kwargs["view"], StudySessionControlsView)
            db.end_session(1)

            # 2. StudyHistoryView, NoActiveSessionView, and StreakView cross-navigation
            sh_view = StudyHistoryView(study_cog, 1, [], page=0, total_pages=1)
            evt_sh_streak = interaction(bot)
            await sh_view.streak_btn.callback(evt_sh_streak)
            assert isinstance(evt_sh_streak.response.edit_message.await_args.kwargs["view"], StreakView)

            evt_sh_goal = interaction(bot)
            await sh_view.goal_btn.callback(evt_sh_goal)
            assert isinstance(evt_sh_goal.response.edit_message.await_args.kwargs["view"], GoalsView)

            nas_view = NoActiveSessionView(study_cog, 1)
            evt_nas_pomo = interaction(bot)
            await nas_view.start_pomo_btn.callback(evt_nas_pomo)
            assert isinstance(evt_nas_pomo.response.send_modal.await_args.args[0], QuickPomoModal)

            evt_nas_streak = interaction(bot)
            await nas_view.streak_btn.callback(evt_nas_streak)
            assert isinstance(evt_nas_streak.response.edit_message.await_args.kwargs["view"], StreakView)

            st_view = StreakView(study_cog, 1)
            evt_st_start = interaction(bot)
            await st_view.start_study_btn.callback(evt_st_start)
            assert isinstance(evt_st_start.response.send_modal.await_args.args[0], StartStudyModal)

            evt_st_hist = interaction(bot)
            await st_view.history_btn.callback(evt_st_hist)
            assert isinstance(evt_st_hist.response.edit_message.await_args.kwargs["view"], StudyHistoryView)

            # 3. PomodoroSoloView note/switch modals & NoActivePomodoroView on /pomodoro status
            evt_pomo_idle = interaction(bot)
            await Pomodoro.pomo_status.callback(pomo_cog, evt_pomo_idle)
            idle_view = evt_pomo_idle.response.send_message.await_args.kwargs["view"]
            assert isinstance(idle_view, NoActivePomodoroView)

            evt_idle_pomo = interaction(bot)
            await idle_view.start_pomo_btn.callback(evt_idle_pomo)
            assert isinstance(evt_idle_pomo.response.send_modal.await_args.args[0], QuickPomoModal)

            evt_idle_study = interaction(bot)
            await idle_view.start_study_btn.callback(evt_idle_study)
            assert isinstance(evt_idle_study.response.send_modal.await_args.args[0], StartStudyModal)

            evt_idle_hist = interaction(bot)
            await idle_view.history_btn.callback(evt_idle_hist)
            assert isinstance(evt_idle_hist.response.edit_message.await_args.kwargs["view"], StudyHistoryView)

            pomo_solo = PomodoroSoloView(pomo_cog)
            evt_pnote_nosess = interaction(bot)
            await pomo_solo.note_btn.callback(evt_pnote_nosess)
            assert "No linked study session" in evt_pnote_nosess.response.send_message.await_args.args[0]

            db.start_session(1, "Calculus")
            evt_pnote = interaction(bot)
            await pomo_solo.note_btn.callback(evt_pnote)
            assert isinstance(evt_pnote.response.send_modal.await_args.args[0], SessionNoteModal)

            evt_pswitch = interaction(bot)
            await pomo_solo.switch_btn.callback(evt_pswitch)
            assert isinstance(evt_pswitch.response.send_modal.await_args.args[0], SessionSwitchModal)
            db.end_session(1)

            qp_modal = QuickPomoModal(bot, default_subject="Algorithms")
            qp_modal.work_input._value = "999"
            evt_qp_bad = interaction(bot)
            await qp_modal.on_submit(evt_qp_bad)
            assert "valid integers" in evt_qp_bad.response.send_message.await_args.args[0]

            db.start_pomodoro(1, 25, 5, 15, 0)
            evt_pomo_dup = interaction(bot)
            await Pomodoro.pomo_start.callback(pomo_cog, evt_pomo_dup, subject="Physics")
            assert isinstance(evt_pomo_dup.followup.send.await_args.kwargs["view"], PomodoroSoloView)
            assert evt_pomo_dup.followup.send.await_args.kwargs["embed"] is not None
            db.end_pomodoro(1)

            # 4. Rewards: _QuickEditRewardSelect, EditRewardModal delete, points_btn, empty /reward history view
            evt_rh_empty = interaction(bot)
            await Rewards.reward_history.callback(rewards_cog, evt_rh_empty)
            rh_empty_view = evt_rh_empty.response.send_message.await_args.kwargs["view"]
            assert isinstance(rh_empty_view, RewardHistoryView)

            evt_rh_pts = interaction(bot)
            await rh_empty_view.points_btn.callback(evt_rh_pts)
            assert isinstance(evt_rh_pts.response.edit_message.await_args.kwargs["view"], PointsView)

            rid = db.add_reward(1, "Boba Tea", "", 150)
            rewards_list = db.get_rewards(1)
            r_shop = RewardShopView(rewards_cog, 1, rewards_list, 500)
            edit_sel = next(c for c in r_shop.children if isinstance(c, _QuickEditRewardSelect))
            edit_sel._values = [str(rid)]
            evt_esel = interaction(bot)
            await edit_sel.callback(evt_esel)
            edit_modal = evt_esel.response.send_modal.await_args.args[0]
            assert isinstance(edit_modal, EditRewardModal)

            # Deleting via EditRewardModal with cost='delete'
            edit_modal.name_input._value = "Boba Tea"
            edit_modal.cost_input._value = "delete"
            evt_edel = interaction(bot)
            await edit_modal.on_submit(evt_edel)
            assert db.get_reward(rid, 1) is None
            assert isinstance(evt_edel.response.send_message.await_args.kwargs["view"], RewardShopView)

            evt_rs_pts = interaction(bot)
            await r_shop.points_btn.callback(evt_rs_pts)
            assert isinstance(evt_rs_pts.response.edit_message.await_args.kwargs["view"], PointsView)

            # 5. /export includes Gacha Pulls summary field and attaches ExportCompleteView
            evt_exp = interaction(bot)
            await Export.export.callback(export_cog, evt_exp)
            exp_kwargs = evt_exp.followup.send.await_args.kwargs
            exp_fields = {f.name: f.value for f in exp_kwargs["embed"].fields}
            assert "🎰 Gacha Pulls" in exp_fields
            exp_view = exp_kwargs["view"]
            assert isinstance(exp_view, ExportCompleteView)

            evt_ex_stats = interaction(bot)
            await exp_view.stats_btn.callback(evt_ex_stats)
            assert isinstance(evt_ex_stats.response.send_message.await_args.kwargs["view"], StatsDashboardView)

            evt_ex_hist = interaction(bot)
            await exp_view.history_btn.callback(evt_ex_hist)
            assert isinstance(evt_ex_hist.response.send_message.await_args.kwargs["view"], StudyHistoryView)

            evt_ex_prof = interaction(bot)
            await exp_view.profile_btn.callback(evt_ex_prof)
            assert isinstance(evt_ex_prof.response.send_message.await_args.kwargs["view"], ProfileView)

            # 6. UndoTaskView & UndoBatchTaskView attach TaskListView on undo
            tid = db.add_task(1, "Write unit tests", "", 10, "medium", None)
            db.complete_task(tid, 1)
            undo_v = UndoTaskView(bot, 1, tid, points=10, is_review=False)
            evt_undo = interaction(bot)
            await undo_v.undo.callback(evt_undo)
            assert isinstance(evt_undo.response.edit_message.await_args.kwargs["view"], TaskListView)

            db.complete_task(tid, 1)
            undo_bv = UndoBatchTaskView(bot, 1, [{"task_id": tid, "pts_earned": 10, "is_review": False}])
            evt_undob = interaction(bot)
            await undo_bv.undo.callback(evt_undob)
            assert isinstance(evt_undob.response.edit_message.await_args.kwargs["view"], TaskListView)

            # 7. CheerSentView and WhoStudyingView navigation
            cs_view = CheerSentView(social_cog, 1)
            evt_cs_lb = interaction(bot)
            await cs_view.lb_btn.callback(evt_cs_lb)
            assert isinstance(evt_cs_lb.response.edit_message.await_args.kwargs["view"], LeaderboardView)

            evt_cs_prof = interaction(bot)
            await cs_view.profile_btn.callback(evt_cs_prof)
            assert isinstance(evt_cs_prof.response.edit_message.await_args.kwargs["view"], ProfileView)

            ws_view = WhoStudyingView(social_cog, 1, [])
            evt_ws_pomo = interaction(bot)
            await ws_view.start_pomo_btn.callback(evt_ws_pomo)
            assert isinstance(evt_ws_pomo.response.send_modal.await_args.args[0], QuickPomoModal)

            evt_ws_prof = interaction(bot)
            await ws_view.profile_btn.callback(evt_ws_prof)
            assert isinstance(evt_ws_prof.response.edit_message.await_args.kwargs["view"], ProfileView)

            # 8. PrestigeRoadmapView & ShopView cross-navigation
            pr_view = PrestigeRoadmapView(economy_cog, 1)
            evt_pr_shop = interaction(bot)
            await pr_view.shop_btn.callback(evt_pr_shop)
            assert isinstance(evt_pr_shop.response.edit_message.await_args.kwargs["view"], ShopView)

            evt_pr_pts = interaction(bot)
            await pr_view.points_btn.callback(evt_pr_pts)
            assert isinstance(evt_pr_pts.response.edit_message.await_args.kwargs["view"], PointsView)

            shop_v = ShopView(shop_cog, 1, perks=[])
            evt_sh_pts = interaction(bot)
            await shop_v.points_btn.callback(evt_sh_pts)
            assert isinstance(evt_sh_pts.response.edit_message.await_args.kwargs["view"], PointsView)

            evt_sh_pr = interaction(bot)
            await shop_v.prestige_btn.callback(evt_sh_pr)
            assert isinstance(evt_sh_pr.response.edit_message.await_args.kwargs["view"], PrestigeRoadmapView)

            # 9. TutorialNavView & HelpNavView quick-launch row=2 buttons
            for nav_view in (TutorialNavView(is_lite=False, current_idx=0, bot=bot), HelpNavView(is_lite=False, topic_index=0, bot=bot)):
                evt_ns = interaction(bot)
                await nav_view.start_study_btn.callback(evt_ns)
                assert isinstance(evt_ns.response.send_modal.await_args.args[0], StartStudyModal)

                evt_nst = interaction(bot)
                await nav_view.stats_btn.callback(evt_nst)
                assert isinstance(evt_nst.response.edit_message.await_args.kwargs["view"], StatsDashboardView)

                evt_ncfg = interaction(bot)
                await nav_view.settings_btn.callback(evt_ncfg)
                assert isinstance(evt_ncfg.response.edit_message.await_args.kwargs["view"], PreferencesView)
        finally:
            study_cog.cog_unload()
            pomo_cog.cog_unload()
            bot.db_worker.close()
    asyncio.run(run())



def test_post_wave_review_fixes(db):
    async def run():
        from cogs.tasks import Tasks, EditTaskModal
        from cogs.projects import Projects, EditProjectModal, ConfirmDeleteView
        from cogs.rewards import Rewards, PointsView, AddRewardModal, EditRewardModal
        from cogs.study import Study
        from cogs.stats import Stats
        from cogs.temptation import Temptation, BundleEditModal
        from cogs.shop import Shop, ShopView
        from cogs.economy import Economy, PrestigeConfirmView
        from cogs.admin import Admin
        from views.forms import (
            PreferencesModal,
            PreferencesView,
            ScheduleModal,
            build_settings_embed,
            _QuickDmToggleSelect,
        )
        from views.today import DashboardAction, QuickPomoModal

        bot = fake_bot(db)
        tasks_cog = Tasks(bot)
        proj_cog = Projects(bot)
        rewards_cog = Rewards(bot)
        study_cog = Study(bot)
        stats_cog = Stats(bot)
        temp_cog = Temptation(bot)
        shop_cog = Shop(bot)
        econ_cog = Economy(bot)
        admin_cog = Admin(bot)
        bot.cogs.update({
            "Tasks": tasks_cog,
            "Projects": proj_cog,
            "Rewards": rewards_cog,
            "Study": study_cog,
            "Stats": stats_cog,
            "Temptation": temp_cog,
            "Shop": shop_cog,
            "Economy": econ_cog,
            "Admin": admin_cog,
        })
        bot.get_cog = lambda name: bot.cogs.get(name)
        db.ensure_user(1, "Tester")
        db.ensure_user(2, "LiteTester")

        try:
            # 1. /task add and /project add respond ephemerally
            evt_ta = interaction(bot)
            await Tasks.task_add.callback(tasks_cog, evt_ta, title="Private Task", points=15)
            evt_ta.response.defer.assert_awaited_once_with(ephemeral=True)
            assert evt_ta.followup.send.await_args.kwargs["ephemeral"] is True

            evt_pa = interaction(bot)
            await Projects.project_add.callback(proj_cog, evt_pa, name="Private Project")
            assert evt_pa.response.send_message.await_args.kwargs["ephemeral"] is True

            # 2. Database.deduct_points & redeem_reward increment total_points_spent and record transactions
            db.add_points(1, 500, "grant")
            before_spent = db.get_user(1)["total_points_spent"]
            assert db.deduct_points(1, 100, "Custom deduction") is True
            rid = db.add_reward(1, "Coffee", "", 150)
            assert db.redeem_reward(1, rid) is True
            after_user = db.get_user(1)
            assert after_user["total_points_spent"] == before_spent + 250
            txs = db.get_point_history(1, limit=5)
            reasons = [tx["reason"] for tx in txs]
            assert "Custom deduction" in reasons
            assert any("Coffee" in r for r in reasons)

            # 3. Lite mode gating & display in Rewards, Study, Settings, and Stats
            bot.is_lite_user = lambda uid: uid == 2
            pts_embed, _, _ = await rewards_cog._build_points_embed(2, SimpleNamespace(display_avatar=None), page=0)
            pts_field_names = [f.name for f in pts_embed.fields]
            assert "Coins" not in pts_field_names
            assert "Total XP" not in pts_field_names
            pts_view_lite = PointsView(rewards_cog, 2, page=0, total_pages=1)
            assert all(getattr(c, "label", "") != "Convert 1 Coin" for c in pts_view_lite.children)

            sid_lite = db.start_session(2, "Biology", target_minutes=30, tags="bio,lab")
            with db._conn() as conn:
                old_start = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(tzinfo=None).isoformat(timespec="seconds")
                conn.execute("UPDATE study_sessions SET started_at = ? WHERE id = ?", (old_start, sid_lite))
                conn.execute("UPDATE study_session_segments SET started_at = ? WHERE session_id = ?", (old_start, sid_lite))
                conn.execute("UPDATE users SET seasonal_minutes = 120 WHERE user_id = 2")
            evt_stop_lite = interaction(bot, uid=2)
            await study_cog._stop_session(evt_stop_lite, notes="Done")
            stop_embed = evt_stop_lite.followup.send.await_args.kwargs["embed"]
            stop_field_names = [f.name for f in stop_embed.fields]
            assert "⏱️ Duration" in stop_field_names
            for hidden in ("⭐ XP Earned", "💎 Points", "🪙 Coins", "🏅 Bonuses", "🎁 Lucky loot (this session)"):
                assert hidden not in stop_field_names

            settings_embed_lite = await build_settings_embed(bot, 2, "LiteTester")
            s_field_names = [f.name for f in settings_embed_lite.fields]
            assert "👻 Ghost Mode" not in s_field_names
            assert "📣 Cheers" not in s_field_names
            dm_field_val = next(f.value for f in settings_embed_lite.fields if f.name.startswith("📬 DM Notifications"))
            assert "Raid Announcements" not in dm_field_val
            assert "Quest Completion" not in dm_field_val
            assert "Schedule Reminders" in dm_field_val

            pref_view_lite = PreferencesView(bot, 2)
            assert all(getattr(c, "label", "") not in ("Toggle Ghost", "Toggle Cheers") for c in pref_view_lite.children)
            dm_sel_lite = next(c for c in pref_view_lite.children if isinstance(c, _QuickDmToggleSelect))
            assert all(opt.value not in ("raid_announcements", "quest_completion") for opt in dm_sel_lite.options)

            pref_modal_lite = PreferencesModal(bot, 2, db.get_user(2), {})
            assert pref_modal_lite.ghost is None and pref_modal_lite.cheers is None
            assert len(pref_modal_lite.to_components()) <= 5

            stats_embed_lite = await stats_cog._build_stats_embed(interaction(bot, uid=2), 2)
            assert all(f.name != "🏅 Season" for f in stats_embed_lite.fields)

            evt_tags_lite = interaction(bot, uid=2)
            await stats_cog._render_tags_breakdown(evt_tags_lite, user_id=2, range_key="week", days=7, edit=False)
            tags_embed_lite = evt_tags_lite.response.send_message.await_args.kwargs["embed"]
            assert all("XP" not in f.value for f in tags_embed_lite.fields)

            evt_subj_lite = interaction(bot, uid=2)
            await stats_cog._render_subjects_breakdown(evt_subj_lite, user_id=2, range_key="week", days=7, edit=False)
            subj_embed_lite = evt_subj_lite.response.send_message.await_args.kwargs["embed"]
            assert all("XP" not in f.value for f in subj_embed_lite.fields)
            bot.is_lite_user = lambda uid: False

            # 4. Modals update existing card in-place when interaction.message is present
            proj = db.get_projects(1)[0]
            ep_modal = EditProjectModal(proj_cog, proj)
            ep_modal.name_input._value = "Updated Project"
            ep_modal.due_input._value = ""
            ep_modal.desc_input._value = "Desc"
            evt_ep = interaction(bot)
            evt_ep.message = SimpleNamespace(id=101)
            await ep_modal.on_submit(evt_ep)
            evt_ep.response.edit_message.assert_awaited_once()

            ar_modal = AddRewardModal(rewards_cog, 1)
            ar_modal.name_input._value = "Matcha"
            ar_modal.cost_input._value = "75"
            ar_modal.desc_input._value = ""
            evt_ar = interaction(bot)
            evt_ar.message = SimpleNamespace(id=102)
            await ar_modal.on_submit(evt_ar)
            evt_ar.response.edit_message.assert_awaited_once()

            be_modal = BundleEditModal(temp_cog, 1, None)
            be_modal.label_input._value = "1 episode"
            be_modal.rule_input._value = "any"
            be_modal.mins_input._value = "25"
            be_modal.url_input._value = ""
            evt_be = interaction(bot)
            evt_be.message = SimpleNamespace(id=103)
            await be_modal.on_submit(evt_be)
            evt_be.response.edit_message.assert_awaited_once()

            sc_modal = ScheduleModal(bot, 1, "America/New_York")
            sc_modal.subject._value = "History"
            sc_modal.days._values = ["monday"]
            sc_modal.time._value = "14:00"
            sc_modal.duration._value = "45"
            evt_sc = interaction(bot)
            evt_sc.message = SimpleNamespace(id=104)
            await sc_modal.on_submit(evt_sc)
            evt_sc.response.edit_message.assert_awaited_once()

            task_row = db.get_user_tasks(1, include_done=False)[0]
            et_modal = EditTaskModal(tasks_cog, 1, task_row)
            et_modal.title_input._value = "Edited Task"
            et_modal.points_input._value = "25"
            et_modal.priority_input._value = "high"
            et_modal.due_input._value = ""
            et_modal.description_input._value = ""
            evt_et = interaction(bot)
            evt_et.message = SimpleNamespace(id=105)
            await et_modal.on_submit(evt_et)
            evt_et.response.edit_message.assert_awaited_once()

            # 5. DashboardAction("pomo") opens QuickPomoModal
            dash_btn = DashboardAction(SimpleNamespace(bot=bot), "pomo", "Start Pomodoro")
            evt_dp = interaction(bot)
            await dash_btn.callback(evt_dp)
            assert isinstance(evt_dp.response.send_modal.await_args.args[0], QuickPomoModal)

            # 6. ShopView.select_item("the_beacon") posts guild Beacon announcement
            db.add_coins(1, 20)
            db.set_channel(99, "beacon", 777)
            beacon_ch = SimpleNamespace(send=AsyncMock())
            bot.get_channel = Mock(return_value=beacon_ch)
            sv = ShopView(shop_cog, 1, perks=set())
            sv.select_item._values = ["the_beacon"]
            evt_sb = interaction(bot)
            await sv.select_item.callback(evt_sb)
            beacon_ch.send.assert_awaited_once()

            # 7. ConfirmDeleteView and PrestigeConfirmView.cancel enforce user ownership
            cdv = ConfirmDeleteView(bot, proj["id"], 1, proj["name"])
            evt_wrong_cd = interaction(bot, uid=2)
            assert await cdv.interaction_check(evt_wrong_cd) is False
            evt_wrong_cd.response.send_message.assert_awaited_once()

            pcv = PrestigeConfirmView(bot, 1)
            evt_wrong_pc = interaction(bot, uid=2)
            await pcv.cancel.callback(evt_wrong_pc)
            evt_wrong_pc.response.send_message.assert_awaited_once()
            evt_wrong_pc.response.edit_message.assert_not_awaited()

            # 8. Admin status/usage embeds work via bot.db._conn()
            status_emb = await admin_cog._build_status_embed()
            usage_emb = await admin_cog._build_usage_embed()
            assert "Admin status" in status_emb.title
            assert "Usage report" in usage_emb.title

            # 9. DashboardAction("schedule") and ("settings") open modals with edit_in_place=False
            from cogs.schedule import Schedule
            from cogs.profile import Profile, ProfileView
            from cogs.social import Social, CheerSentView, WhoStudyingView
            from cogs.raid import Raid, RaidView
            from cogs.quests import Quests, QuestsView
            from cogs.admin import _DestructiveConfirmView
            from cogs.economy import CosmeticsModal
            sched_cog = Schedule(bot)
            prof_cog = Profile(bot)
            soc_cog = Social(bot)
            raid_cog = Raid(bot)
            quests_cog = Quests(bot)
            bot.cogs["Schedule"] = sched_cog
            bot.cogs["Profile"] = prof_cog
            bot.cogs["Social"] = soc_cog
            bot.cogs["Raid"] = raid_cog
            bot.cogs["Quests"] = quests_cog

            dash_sched_btn = DashboardAction(SimpleNamespace(bot=bot), "schedule", "Add study block")
            evt_ds = interaction(bot)
            await dash_sched_btn.callback(evt_ds)
            opened_sc_modal = evt_ds.response.send_modal.await_args.args[0]
            assert isinstance(opened_sc_modal, ScheduleModal)
            assert opened_sc_modal.edit_in_place is False
            opened_sc_modal.subject._value = "Biology"
            opened_sc_modal.days._values = ["tuesday"]
            opened_sc_modal.time._value = "10:00"
            opened_sc_modal.duration._value = "30"
            evt_ds_sub = interaction(bot)
            evt_ds_sub.message = SimpleNamespace(id=999)  # simulates TodayView message
            await opened_sc_modal.on_submit(evt_ds_sub)
            evt_ds_sub.response.edit_message.assert_not_awaited()
            evt_ds_sub.response.defer.assert_awaited_once_with(ephemeral=True)

            dash_set_btn = DashboardAction(SimpleNamespace(bot=bot), "settings", "Preferences")
            evt_dset = interaction(bot)
            await dash_set_btn.callback(evt_dset)
            opened_pref_modal = evt_dset.response.send_modal.await_args.args[0]
            assert isinstance(opened_pref_modal, PreferencesModal)
            assert opened_pref_modal.edit_in_place is False

            # 10. ConfirmDeleteView.cancel restores project detail embed, and _DestructiveConfirmView.cancel / CosmeticsModal enforce ownership
            evt_cd_cancel = interaction(bot)
            await cdv.cancel.callback(evt_cd_cancel)
            assert evt_cd_cancel.response.edit_message.await_args.kwargs.get("embed") is not None

            dcv = _DestructiveConfirmView(bot, 1, "reset_tasks")
            evt_wrong_dcv = interaction(bot, uid=2)
            await dcv.cancel.callback(evt_wrong_dcv)
            evt_wrong_dcv.response.send_message.assert_awaited_once()
            evt_wrong_dcv.response.edit_message.assert_not_awaited()

            cm = CosmeticsModal(econ_cog, 1, has_suffix=True, has_color=False, cur_suffix="", cur_color="")
            cm.suffix_input._value = "the Tester"
            evt_wrong_cm = interaction(bot, uid=2)
            await cm.on_submit(evt_wrong_cm)
            evt_wrong_cm.response.send_message.assert_awaited_once()
            evt_wrong_cm.response.edit_message.assert_not_awaited()

            # 11. WhoStudyingView.start_pomo_btn passes viewer_id to QuickPomoModal
            wsv = WhoStudyingView(soc_cog, 1, [])
            evt_wsp = interaction(bot)
            await wsv.start_pomo_btn.callback(evt_wsp)
            wsp_modal = evt_wsp.response.send_modal.await_args.args[0]
            assert isinstance(wsp_modal, QuickPomoModal)
            assert wsp_modal.user_id == 1

            # 12. Mid-session Lite mode switch blocks stale ProfileView / CheerSentView / RaidView / QuestsView buttons
            #     and Lite mode hides Season/Badges on /profile, XP on /study history, and XP on /task complete
            pv_stale = ProfileView(prof_cog, 1, SimpleNamespace(id=1, bot=False, display_name="Tester"))
            csv_stale = CheerSentView(soc_cog, 1)
            rv_stale = RaidView(raid_cog, 1)
            qv_stale = QuestsView(quests_cog, 1, [])
            bot.is_lite_user = lambda _uid: True

            evt_pv_b = interaction(bot)
            await pv_stale.badges_btn.callback(evt_pv_b)
            assert "Lite Mode" in evt_pv_b.response.send_message.await_args.args[0]
            evt_pv_b.response.edit_message.assert_not_awaited()

            evt_pv_i = interaction(bot)
            await pv_stale.inventory_btn.callback(evt_pv_i)
            assert "Lite Mode" in evt_pv_i.response.send_message.await_args.args[0]
            evt_pv_i.response.edit_message.assert_not_awaited()

            evt_csv_lb = interaction(bot)
            await csv_stale.lb_btn.callback(evt_csv_lb)
            assert "Lite Mode" in evt_csv_lb.response.send_message.await_args.args[0]

            evt_rv_check = interaction(bot)
            assert await rv_stale.interaction_check(evt_rv_check) is False
            assert "Lite Mode" in evt_rv_check.response.send_message.await_args.args[0]

            evt_qv_check = interaction(bot)
            assert await qv_stale.interaction_check(evt_qv_check) is False
            assert "Lite Mode" in evt_qv_check.response.send_message.await_args.args[0]

            prof_lite_emb = await prof_cog._build_profile_embed(SimpleNamespace(id=1, display_name="Tester", display_avatar=None))
            prof_lite_fields = {f.name for f in prof_lite_emb.fields}
            assert "🏅 Season" not in prof_lite_fields
            assert "🏅 Badges" not in prof_lite_fields

            hist_lite_emb, _, _, _ = await study_cog._build_study_history_embed(1, page=0)
            for f in hist_lite_emb.fields:
                assert "XP" not in f.value

            streak_lite_emb = await study_cog._build_streak_embed(1, SimpleNamespace(display_name="Tester", display_avatar=None))
            streak_lite_fields = {f.name for f in streak_lite_emb.fields}
            assert "Total XP" not in streak_lite_fields
            assert "🪙 Coins" not in streak_lite_fields

            lite_task_num = db.add_task(1, "Lite Task", "", 15, "medium", None)
            evt_tc_lite = interaction(bot)
            await tasks_cog._task_complete_inner(evt_tc_lite, lite_task_num)
            tc_lite_emb = evt_tc_lite.followup.send.await_args.kwargs["embed"]
            tc_lite_fields = {f.name: f.value for f in tc_lite_emb.fields}
            assert "Total XP" not in tc_lite_fields
            assert "XP" not in tc_lite_fields.get("Earned", "")
        finally:
            study_cog.cog_unload()
            bot.db_worker.close()
    asyncio.run(run())
