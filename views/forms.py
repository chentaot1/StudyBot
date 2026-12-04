# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

"""User-owned forms. All writes happen on explicit submission."""
import logging
import discord

from constants import COLOR_PRIMARY
from services.scheduling import DEFAULT_TIMEZONE, DAYS, valid_timezone

log = logging.getLogger("StudyBot.Forms")


async def reply(interaction, content, **kwargs):
    if interaction.response.is_done():
        return await interaction.followup.send(content, ephemeral=True, **kwargs)
    return await interaction.response.send_message(content, ephemeral=True, **kwargs)


class OwnedModal(discord.ui.Modal):
    def __init__(self, bot, user_id, *, title):
        super().__init__(title=title, timeout=300)
        self.bot, self.user_id = bot, user_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await reply(interaction, "This form belongs to another user.")
            return False
        return await self.bot.tree.interaction_check(interaction)

    async def on_error(self, interaction, error):
        log.error("Form submission failed", exc_info=error)
        await reply(interaction, "The form couldn't be saved. Please reopen it and try again.")

    def field(self, text, component, description=None):
        self.add_item(discord.ui.Label(text=text, component=component, description=description))
        return component


_LITE_EXCLUDED_DM_KEYS = frozenset({
    "raid_announcements",
    "quest_completion",
    "badge_unlocks",
    "cheer_received",
    "bounty_activated",
    "bounty_payout",
    "group_pomo",
    "lucky_loot",
})


def _dm_toggles_for_user(bot, user_id: int) -> dict[str, str]:
    from cogs.profile import DM_TOGGLES

    if getattr(bot, "is_lite_user", lambda _uid: False)(user_id):
        return {k: v for k, v in DM_TOGGLES.items() if k not in _LITE_EXCLUDED_DM_KEYS}
    return dict(DM_TOGGLES)


class ScheduleModal(OwnedModal):
    def __init__(self, bot, user_id, timezone_name, *, edit_in_place: bool = True):
        super().__init__(bot, user_id, title="Add study block")
        self.zone = timezone_name
        self.edit_in_place = edit_in_place
        self.subject = self.field("Subject", discord.ui.TextInput(max_length=100))
        self.days = self.field("Study days", discord.ui.CheckboxGroup(options=[discord.CheckboxGroupOption(label=d.title(), value=d) for d in DAYS], min_values=1, max_values=7))
        self.time = self.field(f"Start time in {timezone_name}"[:45], discord.ui.TextInput(placeholder="09:00", max_length=5), "24-hour HH:MM")
        self.duration = self.field("Duration in minutes", discord.ui.TextInput(default="60", max_length=3))

    async def on_submit(self, interaction):
        try:
            hour, minute = map(int, self.time.value.split(":"))
            duration = int(self.duration.value)
            if not 0 <= hour <= 23 or not 0 <= minute <= 59 or not 15 <= duration <= 480:
                raise ValueError
        except ValueError:
            await reply(interaction, "Use a time such as 09:00 and a duration from 15 to 480 minutes.")
            return
        has_msg = self.edit_in_place and getattr(interaction, "message", None) is not None
        if not has_msg:
            await interaction.response.defer(ephemeral=True)
        try:
            async with self.bot.user_locks[self.user_id]:
                await self.bot.db_worker.run(self.bot.db.ensure_user, self.user_id, str(interaction.user))
                block_id = await self.bot.db_worker.run(self.bot.db.add_schedule_block, self.user_id, self.subject.value.strip() or "Study", ",".join(self.days.values), hour, minute, duration, timezone_name=self.zone)
        except ValueError as exc:
            await reply(interaction, str(exc))
            return
        sched_cog = (getattr(self.bot, "get_cog", lambda _n: None)("Schedule") or getattr(self.bot, "cogs", {}).get("Schedule"))
        sched_view = None
        sched_embeds = None
        if sched_cog is not None:
            from cogs.schedule import ScheduleManageView
            updated_blocks = await self.bot.db_worker.run(self.bot.db.get_user_schedule, self.user_id)
            sched_view = ScheduleManageView(sched_cog, self.user_id, updated_blocks)
            if updated_blocks and hasattr(sched_cog, "_build_schedule_embeds"):
                sched_embeds = sched_cog._build_schedule_embeds(updated_blocks)
        msg = f"Saved block #{block_id}: {self.subject.value} at {hour:02d}:{minute:02d} in {self.zone}. Schedule reminders follow /settings."
        if has_msg:
            edit_kwargs = {"content": msg, "view": sched_view}
            if sched_embeds:
                edit_kwargs["embed"] = sched_embeds[0]
            await interaction.response.edit_message(**edit_kwargs)
            return
        kwargs = {"view": sched_view} if sched_view is not None else {}
        await reply(
            interaction,
            msg,
            **kwargs,
        )


def preference_snapshot(bot, user_id, display_name: str | None = None):
    bot.db.ensure_user(user_id, display_name)
    return bot.db.get_user(user_id), bot.db.get_all_settings(user_id)


async def build_settings_embed(bot, user_id: int, display_name: str | None = None) -> discord.Embed:
    user, settings = await bot.db_worker.run(preference_snapshot, bot, user_id, display_name)
    user = user or {}
    settings = settings or {}
    is_lite = getattr(bot, "is_lite_user", lambda _uid: False)(user_id)
    toggles = _dm_toggles_for_user(bot, user_id)

    embed = discord.Embed(title="⚙️ Settings", color=COLOR_PRIMARY)
    zone = settings.get("timezone", DEFAULT_TIMEZONE)
    if not is_lite:
        ghost = "🟢 ON" if user.get("ghost_mode") else "🔴 OFF"
        cheers = "🔴 Blocked" if user.get("block_cheers") else "🟢 Allowed"
        embed.add_field(name="👻 Ghost Mode", value=ghost, inline=True)
        embed.add_field(name="📣 Cheers", value=cheers, inline=True)
    embed.add_field(name="🌍 Timezone", value=zone, inline=True)

    dm_lines = []
    enabled_count = 0
    for key, label in toggles.items():
        enabled = settings.get(f"dm_{key}", "1") == "1"
        if enabled:
            enabled_count += 1
        status = "✅" if enabled else "❌"
        dm_lines.append(f"{status} {label}")
    embed.add_field(
        name=f"📬 DM Notifications ({enabled_count}/{len(toggles)} enabled)",
        value="\n".join(dm_lines),
        inline=False,
    )
    return embed


class PreferencesModal(OwnedModal):
    def __init__(self, bot, user_id, user, settings, *, edit_in_place: bool = True):
        super().__init__(bot, user_id, title="Save preferences")
        user = user or {}
        settings = settings or {}
        self.edit_in_place = edit_in_place
        self.is_lite = getattr(bot, "is_lite_user", lambda _uid: False)(user_id)
        self._initial_ghost = bool(user.get("ghost_mode"))
        self._initial_cheers = bool(user.get("block_cheers"))
        toggles = _dm_toggles_for_user(bot, user_id)
        entries = list(toggles.items())
        if self.is_lite:
            self.categories = (entries[:8],)
            labels = ("Study and planning notifications",)
        else:
            self.categories = (entries[:8], entries[8:])
            labels = ("Study and planning notifications", "Other notifications")
        self.notifications = []
        for label, cat_entries in zip(labels, self.categories):
            if not cat_entries:
                continue
            self.notifications.append(
                self.field(
                    label,
                    discord.ui.CheckboxGroup(
                        required=False,
                        min_values=0,
                        max_values=len(cat_entries),
                        options=[
                            discord.CheckboxGroupOption(
                                label=name,
                                value=key,
                                default=settings.get(f"dm_{key}", "1") == "1",
                            )
                            for key, name in cat_entries
                        ],
                    ),
                )
            )
        if not self.is_lite:
            self.ghost = self.field("Ghost mode (hide public activity)", discord.ui.Checkbox(default=self._initial_ghost))
            self.cheers = self.field("Block cheers", discord.ui.Checkbox(default=self._initial_cheers))
        else:
            self.ghost = None
            self.cheers = None
        self.zone = self.field("Timezone for new schedules and reminders", discord.ui.TextInput(default=settings.get("timezone", DEFAULT_TIMEZONE), max_length=100), "Example: Europe/London or Asia/Tokyo. Existing blocks keep their timezone.")

    async def on_submit(self, interaction):
        try:
            zone = valid_timezone(self.zone.value)
        except ValueError as exc:
            await reply(interaction, str(exc))
            return
        settings = {"timezone": zone}
        for entries, control in zip(self.categories, self.notifications):
            selected = set(control.values)
            settings.update({f"dm_{key}": "1" if key in selected else "0" for key, _ in entries})
        ghost_val = self.ghost.value if self.ghost is not None else self._initial_ghost
        cheers_val = self.cheers.value if self.cheers is not None else self._initial_cheers
        has_msg = self.edit_in_place and getattr(interaction, "message", None) is not None
        if not has_msg:
            await interaction.response.defer(ephemeral=True)
        async with self.bot.user_locks[self.user_id]:
            await self.bot.db_worker.run(self.bot.db.save_preferences, self.user_id, ghost=ghost_val, block_cheers=cheers_val, settings=settings)
        embed = await build_settings_embed(self.bot, self.user_id, getattr(interaction.user, "display_name", None))
        view = PreferencesView(self.bot, self.user_id)
        msg = f"Preferences saved. New schedules and wall-clock reminders use {zone}."
        if has_msg:
            await interaction.response.edit_message(content=msg, embed=embed, view=view)
        else:
            await reply(
                interaction,
                msg,
                embed=embed,
                view=view,
            )


class _QuickDmToggleSelect(discord.ui.Select):
    def __init__(self, bot, user_id: int):
        self.bot = bot
        self.user_id = user_id
        toggles = _dm_toggles_for_user(bot, user_id)
        options = [
            discord.SelectOption(label=label[:100], value=key, emoji="📬")
            for key, label in list(toggles.items())[:25]
        ]
        super().__init__(
            placeholder="📬 Quick-toggle a DM notification…",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        from cogs.profile import DM_TOGGLES

        key = self.values[0]
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(self.user_id) and key in _LITE_EXCLUDED_DM_KEYS:
            await reply(interaction, "Lite mode: RPG/social notification toggles are disabled for your account.")
            return
        async with self.bot.user_locks[self.user_id]:
            current = await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(self.user_id, key))
            new_val = "0" if current else "1"
            await self.bot.db_worker.run(lambda: self.bot.db.set_setting(self.user_id, f"dm_{key}", new_val))
        label = DM_TOGGLES.get(key, key)
        status = "enabled" if new_val == "1" else "disabled"
        embed = await build_settings_embed(self.bot, self.user_id, getattr(interaction.user, "display_name", None))
        await interaction.response.edit_message(
            content=f"📬 **{label}** notifications **{status}**.",
            embed=embed,
            view=PreferencesView(self.bot, self.user_id),
        )


class PreferencesView(discord.ui.View):
    def __init__(self, bot, user_id):
        super().__init__(timeout=300)
        self.bot, self.user_id = bot, user_id
        if getattr(bot, "is_lite_user", lambda _uid: False)(user_id):
            self.remove_item(self.ghost_btn)
            self.remove_item(self.cheers_btn)
        self.add_item(_QuickDmToggleSelect(bot, user_id))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await reply(interaction, "These settings belong to another user.")
            return False
        return await self.bot.tree.interaction_check(interaction)

    @discord.ui.button(label="Edit preferences", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def edit(self, interaction, button):
        user, settings = await self.bot.db_worker.run(preference_snapshot, self.bot, self.user_id)
        await interaction.response.send_modal(PreferencesModal(self.bot, self.user_id, user, settings))

    @discord.ui.button(label="Toggle Ghost", emoji="👻", style=discord.ButtonStyle.secondary, row=0)
    async def ghost_btn(self, interaction, button):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(self.user_id):
            await reply(interaction, "Lite mode: Ghost Mode is not applicable.")
            return
        async with self.bot.user_locks[self.user_id]:
            user = await self.bot.db_worker.run(lambda: self.bot.db.get_user(self.user_id))
            new_val = not bool((user or {}).get("ghost_mode"))
            await self.bot.db_worker.run(lambda: self.bot.db.set_ghost_mode(self.user_id, new_val))
        embed = await build_settings_embed(self.bot, self.user_id, getattr(interaction.user, "display_name", None))
        status = "enabled" if new_val else "disabled"
        await interaction.response.edit_message(
            content=f"👻 Ghost Mode **{status}**.",
            embed=embed,
            view=PreferencesView(self.bot, self.user_id),
        )

    @discord.ui.button(label="Toggle Cheers", emoji="📣", style=discord.ButtonStyle.secondary, row=0)
    async def cheers_btn(self, interaction, button):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(self.user_id):
            await reply(interaction, "Lite mode: Cheers are disabled for your account.")
            return
        async with self.bot.user_locks[self.user_id]:
            user = await self.bot.db_worker.run(lambda: self.bot.db.get_user(self.user_id))
            new_val = not bool((user or {}).get("block_cheers"))
            await self.bot.db_worker.run(lambda: self.bot.db.set_block_cheers(self.user_id, new_val))
        embed = await build_settings_embed(self.bot, self.user_id, getattr(interaction.user, "display_name", None))
        status = "blocked" if new_val else "allowed"
        await interaction.response.edit_message(
            content=f"📣 Cheers now **{status}**.",
            embed=embed,
            view=PreferencesView(self.bot, self.user_id),
        )

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction, button):
        embed = await build_settings_embed(self.bot, self.user_id, getattr(interaction.user, "display_name", None))
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=PreferencesView(self.bot, self.user_id),
        )


class TaskModal(OwnedModal):
    def __init__(self, bot, user_id, projects, *, title="", description="", source_url=None):
        super().__init__(bot, user_id, title="Create task · 1 of 2")
        self.source_url = source_url
        self.name = self.field("Task", discord.ui.TextInput(default=title[:100] or None, max_length=100))
        self.description = self.field("Notes", discord.ui.TextInput(default=description[:500] or None, style=discord.TextStyle.paragraph, required=False, max_length=500))
        self.priority = self.field("Priority", discord.ui.RadioGroup(options=[discord.RadioGroupOption(label=label.title(), value=label, default=label == "medium") for label in ("high", "medium", "low")]))
        self.project = self.field("Project", discord.ui.Select(placeholder="No project", required=False, min_values=0, max_values=1, options=[discord.SelectOption(label="No project", value="none")] + [discord.SelectOption(label=p["name"][:100], value=str(p["id"])) for p in projects[:24]]))
        self.review = self.field("Repeat as a spaced-repetition review", discord.ui.Checkbox(default=False))

    async def on_submit(self, interaction):
        data = {"title": self.name.value.strip(), "description": self.description.value, "priority": self.priority.value, "project_id": int(self.project.values[0]) if self.project.values and self.project.values[0] != "none" else None, "review": self.review.value, "source_url": self.source_url}
        if not data["title"]:
            await reply(interaction, "Give the task a title.")
            return
        await interaction.response.send_message("Task details are ready. Continue to set the due date and save; nothing has been saved yet.", view=TaskDraftView(self.bot, self.user_id, data), ephemeral=True)


async def _finalize_task_draft(
    bot,
    user_id: int,
    draft: "TaskDraftView",
    interaction: discord.Interaction,
    *,
    points: int = 10,
    due: str | None = None,
    interval: int = 1,
    use_edit_message: bool = False,
):
    data = draft.data
    async with bot.user_locks[user_id]:
        if draft.saved:
            await reply(interaction, "This draft was already saved or cancelled.")
            return

        def save():
            bot.db.ensure_user(user_id, str(interaction.user))
            project = data["project_id"]
            if project and not bot.db.get_project(project, user_id):
                raise ValueError("That project no longer exists. Reopen /task create.")
            number = bot.db.add_task(
                user_id,
                data["title"],
                data["description"],
                points,
                data["priority"],
                due,
                project_id=project,
                is_review=data["review"],
                review_interval=interval,
                source_message_url=data["source_url"],
            )
            return number

        try:
            number = await bot.db_worker.run(save)
        except ValueError as exc:
            await reply(interaction, str(exc))
            return
        draft.saved = True
        draft.stop()

    embed = discord.Embed(title="Task saved", description=f"#{number} · {data['title']}", color=COLOR_PRIMARY)
    embed.add_field(name="Priority", value=str(data["priority"]).title(), inline=True)
    embed.add_field(name="Points", value=f"+{points} pts", inline=True)
    if due:
        embed.add_field(name="Due", value=str(due), inline=True)
    if data["source_url"]:
        embed.add_field(name="Source", value=f"[Open original message]({data['source_url']})", inline=False)

    tasks_cog = getattr(bot, "get_cog", lambda _n: None)("Tasks") or getattr(bot, "cogs", {}).get("Tasks")
    task_view = None
    if tasks_cog is not None:
        from cogs.tasks import TaskListView
        pending = await bot.db_worker.run(lambda: bot.db.get_user_tasks(user_id, include_done=False))
        task_view = TaskListView(tasks_cog, user_id, pending)

    if use_edit_message:
        await interaction.response.edit_message(content=None, embed=embed, view=task_view)
    else:
        kwargs = {"embed": embed, "ephemeral": True}
        if task_view is not None:
            kwargs["view"] = task_view
        await interaction.followup.send(**kwargs)

    quests = getattr(bot, "get_cog", lambda _n: None)("Quests") or getattr(bot, "cogs", {}).get("Quests")
    if quests:
        await quests.track_quest(user_id, "task_added")


class TaskDraftView(discord.ui.View):
    def __init__(self, bot, user_id, data):
        super().__init__(timeout=300)
        self.bot, self.user_id, self.data = bot, user_id, data
        self.saved = False

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id or self.saved:
            await reply(interaction, "This task draft is no longer available.")
            return False
        return await self.bot.tree.interaction_check(interaction)

    @discord.ui.button(label="Quick save (10 pts)", emoji="⚡", style=discord.ButtonStyle.success)
    async def quick_save(self, interaction, button):
        await _finalize_task_draft(
            self.bot,
            self.user_id,
            self,
            interaction,
            points=10,
            due=None,
            interval=1,
            use_edit_message=True,
        )

    @discord.ui.button(label="Due date and save", style=discord.ButtonStyle.primary)
    async def finish(self, interaction, button):
        await interaction.response.send_modal(TaskDetailsModal(self))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.saved = True
        self.stop()
        await interaction.response.edit_message(content="Task draft cancelled.", view=None)


class TaskDetailsModal(OwnedModal):
    def __init__(self, draft):
        super().__init__(draft.bot, draft.user_id, title="Save task · 2 of 2")
        self.draft = draft
        self.due = self.field("Due date (optional)", discord.ui.TextInput(required=False, placeholder="MM/DD/YYYY", max_length=20))
        self.points = self.field("Points on completion (1–500)", discord.ui.TextInput(default="10", max_length=3))
        self.interval = self.field("Review interval in days (1–60)", discord.ui.TextInput(default="1", max_length=2))

    async def on_submit(self, interaction):
        from cogs.tasks import parse_due_date
        try:
            points, interval = int(self.points.value), int(self.interval.value)
            if not 1 <= points <= 500 or not 1 <= interval <= 60:
                raise ValueError
        except ValueError:
            await reply(interaction, "Points must be 1–500 and the review interval must be 1–60 days.")
            return
        due = parse_due_date(self.due.value) if self.due.value else None
        if self.due.value and due is None:
            await reply(interaction, "Use a due date such as 10/31/2026.")
            return
        await interaction.response.defer(ephemeral=True)
        await _finalize_task_draft(
            self.bot,
            self.user_id,
            self.draft,
            interaction,
            points=points,
            due=due,
            interval=interval,
            use_edit_message=False,
        )


class StartStudyModal(OwnedModal):
    def __init__(self, bot, user_id, *, default_subject: str = "General"):
        super().__init__(bot, user_id, title="Start studying")
        self.subject = self.field("Subject", discord.ui.TextInput(default=(default_subject or "General")[:100], max_length=100))
        self.target = self.field("Goal in minutes (optional)", discord.ui.TextInput(required=False, max_length=3))
        self.tags = self.field("Tags (optional)", discord.ui.TextInput(required=False, max_length=100))

    async def on_submit(self, interaction):
        try:
            target = int(self.target.value) if self.target.value else None
            if target is not None and not 1 <= target <= 480:
                raise ValueError
        except ValueError:
            await reply(interaction, "Choose a goal from 1 to 480 minutes, or leave it blank.")
            return
        cog = getattr(self.bot, "get_cog", lambda _n: None)("Study") or getattr(self.bot, "cogs", {}).get("Study")
        await cog.study_start.callback(cog, interaction, subject=self.subject.value, target=target, tags=self.tags.value)
