# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord.ext import commands
from discord import app_commands
import logging
from datetime import datetime, timezone

from utils import fmt_mins, parse_stored
from constants import EST, COLOR_PRIMARY, COLOR_SUCCESS

log = logging.getLogger("StudyBot.Social")


class Social(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _send_cheer_to_user(self, sender_id: int, sender_name: str, target_id: int, target_name: str) -> tuple[bool, str]:
        if target_id == sender_id:
            return False, "You can't cheer yourself! (But we appreciate the energy.)"

        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(sender_id, sender_name)))
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(target_id, target_name)))

        target_data = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(target_id)))
        if target_data and (target_data.get("ghost_mode") or target_data.get("block_cheers")):
            return False, "That user has blocked cheers."

        ok = (await self.bot.db_worker.run(lambda: self.bot.db.send_cheer(sender_id, target_id)))
        if not ok:
            return False, "You've already cheered that person **today (EST)**. Try again tomorrow!"

        quest_cog = self.bot.cogs.get("Quests")
        if quest_cog:
            await quest_cog.track_quest(sender_id, "cheer_sent")

        badge_cog = self.bot.cogs.get("Badges")
        if badge_cog:
            await badge_cog.check_social_badges(sender_id)

        if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(target_id, "cheer_received"))):
            today_est = datetime.now(EST).date().isoformat()
            (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                target_type="user",
                target_id=int(target_id),
                kind="cheer_received",
                settings_key="cheer_received",
                dedupe_key=f"cheer_received:{sender_id}:{target_id}:{today_est}",
                embed={
                    "title": "📣 You got a Cheer!",
                    "description": f"**{sender_name}** is cheering you on! Keep studying!",
                    "color": int(COLOR_SUCCESS),
                },
            )))
        return True, f"📣 Cheer sent to **{target_name}**! Keep spreading the good vibes!"

    @app_commands.command(name="cheer", description="Send encouragement to a fellow studier!")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.describe(target="The user to cheer on")
    async def cheer(self, interaction: discord.Interaction, target: discord.User):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: social/RPG features are disabled for your account.", ephemeral=True)
            return
        ok, msg = await self._send_cheer_to_user(
            interaction.user.id, interaction.user.display_name, target.id, target.display_name
        )
        if not ok:
            await interaction.response.send_message(msg, ephemeral=True)
            return
        embed = discord.Embed(
            title=f"📣 Cheer sent to {target.display_name}!",
            description="Keep spreading the good vibes!",
            color=COLOR_SUCCESS,
        )
        view = CheerSentView(self, interaction.user.id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def _build_who_embed(self, viewer_id: int) -> tuple[discord.Embed | None, list[dict], str | None]:
        sessions = (await self.bot.db_worker.run(lambda: self.bot.db.get_all_active_sessions()))
        if not sessions:
            return None, [], "Nobody is studying right now. Be the first! 📚"

        user_ids = [s["user_id"] for s in sessions]
        users_batch = (await self.bot.db_worker.run(lambda: self.bot.db.get_users_batch(user_ids)))

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        lines = []
        cheerable: list[dict] = []
        for s in sessions:
            user_data = users_batch.get(s["user_id"])
            if not user_data or user_data.get("ghost_mode"):
                continue
            if getattr(self.bot, "is_lite_user", lambda _uid: False)(s["user_id"]):
                continue

            name = user_data.get("username") or f"User {s['user_id']}"
            subject = s.get("subject") or "General"
            started = parse_stored(s["started_at"])
            elapsed_mins = int((now - started).total_seconds() / 60)
            target_mins = int(s.get("target_minutes") or 0)
            time_str = f"{fmt_mins(elapsed_mins)} / {fmt_mins(target_mins)}" if target_mins > 0 else fmt_mins(elapsed_mins)
            raw_tags = (s.get("tags") or "").strip()
            tag_pills = " ".join(f"`#{t.strip()}`" for t in raw_tags.split(",") if t.strip())
            tag_suffix = f" • 🏷️ {tag_pills}" if tag_pills else ""
            paused = "⏸️" if s.get("is_paused") else "📚"
            lines.append(f"{paused} **{name}** — {subject} ({time_str}){tag_suffix}")
            if s["user_id"] != viewer_id and not user_data.get("block_cheers"):
                cheerable.append({"user_id": s["user_id"], "username": name, "subject": subject})

        if not lines:
            return None, [], "Nobody is studying right now (or everyone's in Ghost Mode)."

        embed = discord.Embed(
            title=f"📚 Currently Studying ({len(lines)})",
            description="\n".join(lines[:20]),
            color=COLOR_PRIMARY,
        )
        if len(lines) > 20:
            embed.set_footer(text=f"...and {len(lines) - 20} more")
        return embed, cheerable, None

    @app_commands.command(name="who", description="See who's currently studying")
    @app_commands.checks.cooldown(1, 5.0)
    async def who(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: social/RPG features are disabled for your account.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        embed, cheerable, err = await self._build_who_embed(interaction.user.id)
        view = WhoStudyingView(self, interaction.user.id, cheerable)
        if err:
            await interaction.followup.send(err, view=view, ephemeral=True)
            return
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


class CheerSentView(discord.ui.View):
    def __init__(self, cog: Social, viewer_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.viewer_id = viewer_id

    @discord.ui.button(label="Who's Studying", style=discord.ButtonStyle.secondary, emoji="📚", row=0)
    async def who_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return
        embed, cheerable, err = await self.cog._build_who_embed(self.viewer_id)
        view = WhoStudyingView(self.cog, self.viewer_id, cheerable)
        if err:
            await interaction.response.edit_message(content=err, embed=None, view=view)
            return
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=view,
        )

    @discord.ui.button(label="Leaderboard", style=discord.ButtonStyle.secondary, emoji="🏆", row=0)
    async def lb_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return
        if getattr(self.cog.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Leaderboards aren't available in Lite Mode.", ephemeral=True)
            return
        prof_cog = self.cog.bot.cogs.get("Profile")
        if not prof_cog or not hasattr(prof_cog, "_build_leaderboard_embed"):
            await interaction.response.send_message("Profile module is unavailable.", ephemeral=True)
            return
        from cogs.profile import LeaderboardView
        embed, err = await prof_cog._build_leaderboard_embed("minutes")
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        view = LeaderboardView(prof_cog, self.viewer_id, category="minutes")
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="My Profile", style=discord.ButtonStyle.secondary, emoji="👤", row=0)
    async def profile_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return
        prof_cog = self.cog.bot.cogs.get("Profile")
        if not prof_cog or not hasattr(prof_cog, "_build_profile_embed"):
            await interaction.response.send_message("Profile module is unavailable.", ephemeral=True)
            return
        from cogs.profile import ProfileView
        embed = await prof_cog._build_profile_embed(interaction.user)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=ProfileView(prof_cog, self.viewer_id, interaction.user),
        )


class _QuickCheerSelect(discord.ui.Select):
    def __init__(self, cog: Social, viewer_id: int, cheerable: list[dict]):
        self.cog = cog
        self.viewer_id = viewer_id
        self.targets = {str(t["user_id"]): t for t in cheerable[:25]}
        options = [
            discord.SelectOption(
                label=f"Cheer {t['username']}"[:100],
                value=str(t["user_id"]),
                description=f"Studying {t['subject']}"[:100],
                emoji="📣",
            )
            for t in cheerable[:25]
        ]
        super().__init__(
            placeholder="📣 Send a quick cheer to an active studier...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return
        target_info = self.targets.get(self.values[0])
        if not target_info:
            await interaction.response.send_message("Studier not found.", ephemeral=True)
            return
        ok, msg = await self.cog._send_cheer_to_user(
            interaction.user.id,
            interaction.user.display_name,
            int(target_info["user_id"]),
            target_info["username"],
        )
        embed, cheerable, err = await self.cog._build_who_embed(self.viewer_id)
        if err or not embed:
            await interaction.response.send_message(msg, ephemeral=True)
            return
        new_view = WhoStudyingView(self.cog, self.viewer_id, cheerable)
        await interaction.response.edit_message(content=msg, embed=embed, view=new_view)


class WhoStudyingView(discord.ui.View):
    def __init__(self, cog: Social, viewer_id: int, cheerable: list[dict]):
        super().__init__(timeout=180)
        self.cog = cog
        self.viewer_id = viewer_id
        if cheerable:
            self.add_item(_QuickCheerSelect(cog, viewer_id, cheerable))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Start Studying", style=discord.ButtonStyle.success, emoji="▶️", row=1)
    async def start_study_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import StartStudyModal
        await interaction.response.send_modal(StartStudyModal(self.cog.bot, self.viewer_id))

    @discord.ui.button(label="Start Pomodoro", style=discord.ButtonStyle.primary, emoji="🍅", row=1)
    async def start_pomo_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.today import QuickPomoModal
        await interaction.response.send_modal(QuickPomoModal(self.cog.bot, self.viewer_id))

    @discord.ui.button(label="Leaderboard", style=discord.ButtonStyle.secondary, emoji="🏆", row=1)
    async def lb_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if getattr(self.cog.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Leaderboards aren't available in Lite Mode.", ephemeral=True)
            return
        prof_cog = self.cog.bot.cogs.get("Profile")
        if not prof_cog or not hasattr(prof_cog, "_build_leaderboard_embed"):
            await interaction.response.send_message("Profile module is unavailable.", ephemeral=True)
            return
        from cogs.profile import LeaderboardView
        embed, err = await prof_cog._build_leaderboard_embed("minutes")
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        view = LeaderboardView(prof_cog, self.viewer_id, category="minutes")
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="My Profile", style=discord.ButtonStyle.secondary, emoji="👤", row=1)
    async def profile_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        prof_cog = self.cog.bot.cogs.get("Profile")
        if not prof_cog or not hasattr(prof_cog, "_build_profile_embed"):
            await interaction.response.send_message("Profile module is unavailable.", ephemeral=True)
            return
        from cogs.profile import ProfileView
        embed = await prof_cog._build_profile_embed(interaction.user)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=ProfileView(prof_cog, self.viewer_id, interaction.user),
        )

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄", row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, cheerable, err = await self.cog._build_who_embed(self.viewer_id)
        new_view = WhoStudyingView(self.cog, self.viewer_id, cheerable)
        if err:
            await interaction.response.edit_message(content=err, embed=None, view=new_view)
            return
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)


async def setup(bot):
    await bot.add_cog(Social(bot))
