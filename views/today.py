# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

"""A private Components V2 dashboard over the existing study data."""
from datetime import datetime, timezone
import discord

from constants import EST, COLOR_PRIMARY
from services.scheduling import next_block
from temptation_bundle import bundle_config, rule_display
from utils import fmt_mins, parse_stored
from views.forms import StartStudyModal, reply


def plain(value, limit=120):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))[:limit]


def snapshot(bot, uid, show_rpg):
    db = bot.db
    date = datetime.now(EST).date().isoformat()
    data = {
        "date": date,
        "user": db.get_user(uid),
        "minutes": db.get_study_minutes_on_date(uid, date),
        "goal": db.get_today_goal(uid),
        "tasks": db.get_user_tasks(uid),
        "reviews": db.get_due_reviews(uid),
        "projects": db.get_projects(uid),
        "session": db.get_active_session(uid),
        "pomodoro": db.get_active_pomodoro(uid),
        "schedule": db.get_user_schedule(uid),
        "schedule_dms": db.get_dm_enabled(uid, "schedule_reminders"),
        "reminders": db.get_user_reminders(uid),
        "bundle": bundle_config(db, uid),
    }
    if show_rpg:
        data.update(boss=db.get_active_boss(), quests=db.get_daily_quests(uid), potions=db.get_active_potions(uid))
    return data


class QuickPomoModal(discord.ui.Modal, title="Start Pomodoro"):
    subject_input = discord.ui.TextInput(
        label="Subject",
        default="General",
        max_length=100,
    )
    work_input = discord.ui.TextInput(
        label="Focus duration in minutes (5–120)",
        default="25",
        max_length=3,
    )
    break_input = discord.ui.TextInput(
        label="Short break in minutes (1–60)",
        default="5",
        max_length=2,
    )
    long_break_input = discord.ui.TextInput(
        label="Long break every 4 cycles (5–60)",
        default="15",
        max_length=2,
    )
    max_cycles_input = discord.ui.TextInput(
        label="Max cycles before auto-stop (0 = unlimited)",
        default="0",
        required=False,
        max_length=2,
    )

    def __init__(self, bot, user_id: int | None = None, *, default_subject: str = "General"):
        super().__init__()
        self.bot = bot
        self.user_id = user_id
        self.subject_input.default = (default_subject or "General")[:100]

    async def on_submit(self, interaction: discord.Interaction):
        if self.user_id is not None and interaction.user.id != self.user_id:
            await reply(interaction, "This form belongs to another user.")
            return
        try:
            work = int((self.work_input.value or "25").strip())
            short_break = int((self.break_input.value or "5").strip())
            long_break = int((self.long_break_input.value or "15").strip())
            max_cycles = int((self.max_cycles_input.value or "0").strip())
            if not (5 <= work <= 120 and 1 <= short_break <= 60 and 5 <= long_break <= 60 and 0 <= max_cycles <= 20):
                raise ValueError
        except ValueError:
            await reply(
                interaction,
                "❌ Please enter valid integers: Focus 5–120m, Short break 1–60m, Long break 5–60m, Max cycles 0–20.",
            )
            return
        subj = (self.subject_input.value or "General").strip() or "General"
        pomo_cog = getattr(self.bot, "get_cog", lambda _n: None)("Pomodoro") or getattr(self.bot, "cogs", {}).get("Pomodoro")
        if not pomo_cog:
            await reply(interaction, "❌ Pomodoro cog unavailable.")
            return
        await pomo_cog.pomo_start.callback(
            pomo_cog,
            interaction,
            work=work,
            short_break=short_break,
            long_break=long_break,
            max_cycles=max_cycles,
            subject=subj,
        )


class DashboardAction(discord.ui.Button):
    def __init__(self, view, action, label, *, style=discord.ButtonStyle.secondary):
        super().__init__(label=label, style=style)
        self.dashboard, self.action = view, action

    async def callback(self, interaction):
        bot = self.dashboard.bot
        if self.action == "study":
            await interaction.response.send_modal(StartStudyModal(bot, interaction.user.id))
        elif self.action == "pomo":
            await interaction.response.send_modal(QuickPomoModal(bot, interaction.user.id))
        elif self.action == "pomo_status":
            cog = bot.get_cog("Pomodoro")
            await cog.pomo_status.callback(cog, interaction)
        elif self.action == "tasks":
            await bot.get_cog("Tasks").open_task_form(interaction)
        elif self.action == "schedule":
            await bot.get_cog("Schedule").open_schedule_form(interaction, edit_in_place=False)
        elif self.action == "stats":
            cog = bot.get_cog("Stats")
            await cog.stats.callback(cog, interaction)
        elif self.action == "settings":
            from views.forms import PreferencesModal, preference_snapshot
            user, settings = await bot.db_worker.run(preference_snapshot, bot, interaction.user.id)
            await interaction.response.send_modal(PreferencesModal(bot, interaction.user.id, user, settings, edit_in_place=False))
        elif self.action == "status":
            cog = bot.get_cog("Study")
            await cog.study_status.callback(cog, interaction)
        elif self.action == "refresh":
            await interaction.response.defer()
            view = await build_dashboard(bot, interaction)
            await interaction.edit_original_response(view=view)


class CompleteTaskSelect(discord.ui.Select):
    def __init__(self, bot, tasks):
        self.bot = bot
        options = []
        for task in tasks[:25]:
            tnum = task.get("user_task_num") or task["id"]
            desc_parts = [f"{task.get('points', 10)} pts"]
            if task.get("is_review"):
                desc_parts.append("SRS review")
            elif task.get("priority"):
                desc_parts.append(str(task["priority"]).capitalize())
            if task.get("due_date"):
                desc_parts.append(f"Due {task['due_date']}")
            options.append(
                discord.SelectOption(
                    label=f"#{tnum} · {task['title']}"[:100],
                    value=str(tnum),
                    description=" · ".join(desc_parts)[:100],
                )
            )
        super().__init__(placeholder="Complete a task or review…", options=options)

    async def callback(self, interaction):
        cog = self.bot.get_cog("Tasks")
        # Reuse existing validation, reward logic and undo behavior.
        await cog.task_complete.callback(cog, interaction, task_id=int(self.values[0]))


class TodayView(discord.ui.LayoutView):
    def __init__(self, bot, uid, data):
        super().__init__(timeout=900)
        self.bot, self.user_id = bot, uid
        goal, minutes = data["goal"], data["minutes"]
        progress = f"{fmt_mins(minutes)} / {fmt_mins(goal)} · {min(100, minutes * 100 // goal)}%" if goal else f"{fmt_mins(minutes)} studied · set a goal with /goals set"
        header = discord.ui.Container(discord.ui.TextDisplay("## Today"), discord.ui.TextDisplay(f"**Daily goal:** {progress}\n**Streak:** {data['user']['streak']} days\nStudy totals and due dates use {EST.key}."), accent_colour=COLOR_PRIMARY)
        self.add_item(header)
        session = data["session"]
        if session:
            from cogs.study import get_elapsed_and_paused
            elapsed, _ = get_elapsed_and_paused(session)
            self.add_item(discord.ui.Section(discord.ui.TextDisplay(f"### Current session\n{plain(session.get('subject') or 'General')} · {fmt_mins(elapsed // 60)} active" + (" · paused" if session.get("is_paused") else "")), accessory=DashboardAction(self, "status", "Session controls")))
        pomo = data.get("pomodoro")
        if pomo:
            phase_label = {"work": "Focus", "break": "Break", "long_break": "Long break"}.get(pomo.get("current_phase"), "Focus")
            cycle_num = int(pomo.get("cycles_done") or pomo.get("cycles_completed") or 0) + 1
            pomo_subj = pomo.get("subject") or (session.get("subject") if session else None) or "General"
            self.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(
                        f"### Current Pomodoro\n{plain(pomo_subj)} · {phase_label} · Cycle #{cycle_num} ({pomo.get('work_minutes', 25)}/{pomo.get('break_minutes', 5)}m)"
                    ),
                    accessory=DashboardAction(self, "pomo_status", "Pomodoro controls"),
                )
            )
        tasks = data["tasks"]
        if tasks:
            date = data["date"]
            due = [task for task in tasks if task.get("due_date") and task["due_date"] <= date]
            reviews = data["reviews"]
            projects = data.get("projects") or []
            proj_suffix = f" · {len(projects)} active project{'s' if len(projects) != 1 else ''}" if projects else ""
            lines = [f"{len(tasks)} pending · {len(due)} due/overdue · {len(reviews)} reviews ready{proj_suffix}"]
            for task in (due + [t for t in tasks if t not in due])[:5]:
                source = f" · [source]({task['source_message_url']})" if task.get("source_message_url") else ""
                lines.append(f"• #{task.get('user_task_num') or task['id']} {plain(task['title'])}{source}")
            self.add_item(discord.ui.TextDisplay("### Tasks and reviews\n" + "\n".join(lines)))
            self.add_item(discord.ui.ActionRow(CompleteTaskSelect(bot, tasks)))
        upcoming = next_block(data["schedule"], datetime.now(timezone.utc))
        if upcoming:
            block, start = upcoming
            self.add_item(discord.ui.TextDisplay(f"### Next study block\n**{plain(block['subject'])}** · {discord.utils.format_dt(start)} ({discord.utils.format_dt(start, 'R')}) · {block['duration_minutes']} min" + ("\nSchedule reminders are off in /settings." if not data["schedule_dms"] else "")))
        extra_lines = []
        reminders = data.get("reminders") or []
        if reminders:
            first_rem = reminders[0]
            try:
                fire_dt = parse_stored(first_rem["fire_at"]).replace(tzinfo=timezone.utc)
                when_str = f" · {discord.utils.format_dt(fire_dt, 'R')}"
            except Exception:
                when_str = ""
            extra_lines.append(
                f"**Reminders ({len(reminders)}):** {plain(first_rem.get('message', ''), 80)}{when_str} · /remind list"
            )
        bundle = data.get("bundle")
        if bundle:
            extra_lines.append(
                f"**Temptation bundle:** {plain(bundle['label'], 80)} ({rule_display(bundle['rule'])}) · /bundle status"
            )
        if extra_lines:
            self.add_item(discord.ui.TextDisplay("### Reminders and bundle\n" + "\n".join(extra_lines)))
        boss = data.get("boss")
        quests = data.get("quests") or []
        rpg_lines = []
        if boss and boss.get("hp_remaining", 0) > 0:
            rpg_lines.append(f"**Raid:** {boss['hp_remaining']:,} / {boss['hp']:,} HP · /raid")
        if quests:
            rpg_lines.append("**Quests:** " + " · ".join(f"{plain(q['quest_key'].replace('_', ' '), 40)} {q['progress']}/{q['target']}" for q in quests[:3]))
        if data.get("potions"):
            rpg_lines.append(f"**Active potions:** {len(data['potions'])} · /inventory")
        if rpg_lines:
            self.add_item(discord.ui.TextDisplay("### Quests and raid\n" + "\n".join(rpg_lines)))
        self.add_item(discord.ui.Separator())
        self.add_item(discord.ui.ActionRow(DashboardAction(self, "study", "Start study", style=discord.ButtonStyle.primary), DashboardAction(self, "pomo", "Start Pomodoro"), DashboardAction(self, "refresh", "Refresh")))
        self.add_item(discord.ui.ActionRow(DashboardAction(self, "tasks", "Create task"), DashboardAction(self, "schedule", "Add study block"), DashboardAction(self, "stats", "Stats"), DashboardAction(self, "settings", "Preferences")))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await reply(interaction, "This dashboard belongs to another user.")
            return False
        return await self.bot.tree.interaction_check(interaction)

    async def on_error(self, interaction, error, item):
        import logging
        logging.getLogger("StudyBot.Today").error("Dashboard action failed", exc_info=error)
        await reply(interaction, "That action couldn't finish. Reopen /today and try again.")


async def build_dashboard(bot, interaction):
    uid = interaction.user.id
    allowed = not bot.allowed_guild_ids or interaction.guild_id in bot.allowed_guild_ids
    show_rpg = interaction.guild_id is not None and allowed and not bot.is_lite_user(uid)
    data = await bot.db_worker.run(snapshot, bot, uid, show_rpg)
    return TodayView(bot, uid, data)
