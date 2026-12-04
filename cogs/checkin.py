# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime, timedelta
import logging

from constants import EST, COLOR_PRIMARY, COLOR_SUCCESS, COLOR_WARNING, COLOR_MUTED
from utils import fmt_date_us

log = logging.getLogger("StudyBot.Checkin")


class Checkin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    checkin = app_commands.Group(name="checkin", description="Evening accountability check-in settings")

    @checkin.command(name="settings", description="Configure your evening check-in")
    @app_commands.describe(
        enabled="Turn evening check-ins on or off",
        hour="Hour to receive check-in DM (deployment timezone, 0-23). Default 20 = 8pm."
    )
    async def checkin_settings(
        self,
        interaction: discord.Interaction,
        enabled: bool,
        hour: app_commands.Range[int, 0, 23] = 20
    ):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_checkin_settings(interaction.user.id, enabled, hour)))

        # Format hour nicely
        ampm_hour = hour % 12 or 12
        ampm = "AM" if hour < 12 else "PM"
        time_str = f"{ampm_hour}:00 {ampm} {EST.key}"

        if enabled:
            embed = discord.Embed(
                title="✅ Evening Check-in Enabled",
                description=f"I'll DM you at **{time_str}** each day to check if you studied.",
                color=COLOR_SUCCESS
            )
            embed.add_field(
                name="How it works",
                value=(
                    "• If you've already studied today, it auto-records ✅ silently.\n"
                    "• If not, I'll ask with ✅/❌ buttons.\n"
                    "• Saying ❌ won't break your streak — only missing a session does."
                ),
                inline=False
            )
        else:
            embed = discord.Embed(
                title="❌ Evening Check-in Disabled",
                description="No more nightly DMs.",
                color=COLOR_MUTED
            )
        view = CheckinHistoryView(self, interaction.user.id, active_days=14)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def _build_checkin_history_embed(self, user_id: int, days: int = 14) -> discord.Embed:
        entries = await self.bot.db_worker.run(
            lambda: self.bot.db.get_checkin_history_with_study(user_id, days=days)
        )

        embed = discord.Embed(title=f"📋 Check-in History ({days} days)", color=COLOR_PRIMARY)
        lines = []
        studied_count = 0
        total_mins = 0
        for e in entries:
            day = datetime.strptime(e["date"], "%Y-%m-%d")
            day_str = f"{day.strftime('%a')} {fmt_date_us(day.date())}"
            if e["studied"]:
                icon = "✅"
                studied_count += 1
            elif e["is_today"]:
                icon = "📅"
            else:
                icon = "⬜"
            total_mins += int(e.get("minutes") or 0)
            mins_str = f" ({e['minutes']}m)" if e["minutes"] > 0 else ""
            note_raw = (e.get("note") or "").strip()
            note_str = f" — 📝 _{note_raw[:45] + ('…' if len(note_raw) > 45 else '')}_" if note_raw else ""
            lines.append(f"`{day_str}` {icon}{mins_str}{note_str}")

        desc = "\n".join(lines)
        if len(desc) > 3800:
            desc = "\n".join(lines[:30]) + f"\n_…and {len(lines) - 30} earlier days_"
        embed.description = desc
        embed.add_field(name="Studied", value=f"{studied_count}/{days} days", inline=True)
        embed.add_field(name="Rate", value=f"{int(studied_count / max(days, 1) * 100)}%", inline=True)
        embed.add_field(name="Total Time", value=f"{total_mins // 60}h {total_mins % 60}m", inline=True)

        user_data = await self.bot.db_worker.run(lambda: self.bot.db.get_user(user_id))
        if user_data and user_data.get("checkin_enabled"):
            hour = user_data.get("checkin_hour", 20)
            ampm_hour = hour % 12 or 12
            ampm = "AM" if hour < 12 else "PM"
            embed.set_footer(text=f"Check-in at {ampm_hour}:00 {ampm} {EST.key} • ✅=studied ⬜=no data 📅=today")
        else:
            embed.set_footer(text="Check-ins off. Enable with /checkin settings • ✅=studied ⬜=no data")

        return embed

    @checkin.command(name="history", description="View your check-in history (last 14 days)")
    async def checkin_history(self, interaction: discord.Interaction):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        embed = await self._build_checkin_history_embed(interaction.user.id, days=14)
        view = CheckinHistoryView(self, interaction.user.id, active_days=14)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @checkin.command(name="now", description="Log today's check-in manually")
    @app_commands.describe(studied="Did you study today?", note="Optional note")
    async def checkin_now(self, interaction: discord.Interaction, studied: bool, note: str = ""):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        today = datetime.now(EST).date().isoformat()
        (await self.bot.db_worker.run(lambda: self.bot.db.record_checkin(interaction.user.id, today, studied, note, restore_streak=studied)))
        user_data = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id)))

        if studied:
            embed = discord.Embed(title="✅ Check-in logged!", description="Marked as studied today.", color=COLOR_SUCCESS)
            embed.add_field(name="🔥 Streak", value=f"{user_data['streak']} days")
        else:
            embed = discord.Embed(title="❌ Check-in logged", description="No study today — tomorrow's a fresh start!", color=COLOR_WARNING)
        if note:
            embed.add_field(name="Note", value=note, inline=False)
        view = CheckinHistoryView(self, interaction.user.id, active_days=14)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="adaptive", description="Toggle adaptive goal suggestions on or off")
    @app_commands.describe(enabled="On = bot suggests goal adjustments weekly")
    async def adaptive(self, interaction: discord.Interaction, enabled: bool):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_adaptive_goals(interaction.user.id, enabled)))
        status = "✅ enabled" if enabled else "❌ disabled"
        embed = discord.Embed(
            title=f"🎯 Adaptive Goals {status}",
            description=(
                "Each week after daily reset, I'll analyze your goal hit rate and suggest adjustments.\n"
                "• 6+/7 days hit → suggest increasing your goal\n"
                "• 2/7 or fewer → suggest scaling back"
            ) if enabled else "You won't receive adaptive goal suggestions.",
            color=COLOR_SUCCESS if enabled else COLOR_MUTED
        )
        view = CheckinHistoryView(self, interaction.user.id, active_days=14)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class CheckinNoteModal(discord.ui.Modal, title="Log Today's Check-in"):
    def __init__(self, cog: Checkin, user_id: int, active_days: int = 14):
        super().__init__(title="Log Today's Check-in")
        self.cog = cog
        self.user_id = user_id
        self.active_days = active_days
        self.studied_input = discord.ui.TextInput(
            label="Did you study today? (yes / no)",
            default="yes",
            max_length=10,
            required=True,
        )
        self.note_input = discord.ui.TextInput(
            label="Reflection Note (optional)",
            placeholder="e.g. Finished Ch. 4 problem set",
            style=discord.TextStyle.paragraph,
            max_length=250,
            required=False,
        )
        self.add_item(self.studied_input)
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This check-in belongs to another user.", ephemeral=True)
            return
        raw_s = (self.studied_input.value or "yes").strip().lower()
        studied = raw_s not in ("no", "n", "false", "0")
        note = (self.note_input.value or "").strip()
        today = datetime.now(EST).date().isoformat()
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.record_checkin(self.user_id, today, studied, note, restore_streak=studied)
        )
        embed = await self.cog._build_checkin_history_embed(self.user_id, days=self.active_days)
        view = CheckinHistoryView(self.cog, self.user_id, active_days=self.active_days)
        status = "✅ **Logged today as studied!**" if studied else "📝 **Logged today's check-in.**"
        await interaction.response.edit_message(content=status, embed=embed, view=view)


class CheckinHistoryView(discord.ui.View):
    def __init__(self, cog: Checkin, user_id: int, active_days: int = 14):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.active_days = active_days
        self._sync_styles()

    def _sync_styles(self):
        self.b14.style = discord.ButtonStyle.success if self.active_days == 14 else discord.ButtonStyle.secondary
        self.b30.style = discord.ButtonStyle.success if self.active_days == 30 else discord.ButtonStyle.secondary
        self.b60.style = discord.ButtonStyle.success if self.active_days == 60 else discord.ButtonStyle.secondary

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This check-in history belongs to another user.", ephemeral=True)
            return False
        return True

    async def _set_days(self, interaction: discord.Interaction, days: int):
        self.active_days = days
        self._sync_styles()
        embed = await self.cog._build_checkin_history_embed(self.user_id, days=days)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="14d", style=discord.ButtonStyle.success, row=0)
    async def b14(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_days(interaction, 14)

    @discord.ui.button(label="30d", style=discord.ButtonStyle.secondary, row=0)
    async def b30(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_days(interaction, 30)

    @discord.ui.button(label="60d", style=discord.ButtonStyle.secondary, row=0)
    async def b60(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_days(interaction, 60)

    @discord.ui.button(label="Studied Today", emoji="✅", style=discord.ButtonStyle.primary, row=1)
    async def studied_today_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        today = datetime.now(EST).date().isoformat()
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.record_checkin(self.user_id, today, True, "", restore_streak=True)
        )
        embed = await self.cog._build_checkin_history_embed(self.user_id, days=self.active_days)
        await interaction.response.edit_message(
            content="✅ **Logged today as studied!**",
            embed=embed,
            view=self,
        )

    @discord.ui.button(label="Log Note", emoji="📝", style=discord.ButtonStyle.secondary, row=1)
    async def log_note_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CheckinNoteModal(self.cog, self.user_id, active_days=self.active_days))

    @discord.ui.button(label="Toggle Nightly DM", emoji="⚙️", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_dm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        user_data = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
        cur_enabled = bool(user_data and user_data.get("checkin_enabled"))
        cur_hour = int(user_data.get("checkin_hour", 20)) if user_data else 20
        new_enabled = not cur_enabled
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.set_checkin_settings(self.user_id, new_enabled, cur_hour)
        )
        embed = await self.cog._build_checkin_history_embed(self.user_id, days=self.active_days)
        status_msg = "✅ Evening check-in DMs **enabled**." if new_enabled else "🔕 Evening check-in DMs **disabled**."
        await interaction.response.edit_message(content=status_msg, embed=embed, view=self)

    @discord.ui.button(label="Streak", emoji="🔥", style=discord.ButtonStyle.secondary, row=1)
    async def streak_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        study_cog = self.cog.bot.cogs.get("Study")
        if not study_cog:
            await interaction.response.send_message("Streak view is unavailable right now.", ephemeral=True)
            return
        from cogs.study import StreakView
        embed = await study_cog._build_streak_embed(self.user_id, interaction.user.display_name)
        await interaction.response.edit_message(content=None, embed=embed, view=StreakView(study_cog, self.user_id))


async def setup(bot):
    await bot.add_cog(Checkin(bot))
