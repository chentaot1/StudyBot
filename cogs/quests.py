# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord.ext import commands
from discord import app_commands
import logging
import random
from datetime import datetime
from quest_definitions import QUEST_POOLS, METRIC_TO_QUEST_KEYS, TIER_REWARDS, ALL_COMPLETE_BONUS_PTS, ALL_COMPLETE_BONUS_XP

from constants import EST, COLOR_PRIMARY, COLOR_SUCCESS, COLOR_GOLD, COLOR_ORANGE

log = logging.getLogger("StudyBot.Quests")

QUEST_REROLL_DATE_KEY = "quest_reroll_used_date"


class Quests(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def assign_quests_for_user(self, user_id: int):
        quests = []
        for tier in [1, 2, 3]:
            pool = QUEST_POOLS[tier]
            pick = random.choice(pool)
            quests.append({"tier": tier, "quest_key": pick["key"], "target": pick["target"]})
        (await self.bot.db_worker.run(lambda: self.bot.db.assign_daily_quests(user_id, quests)))

    async def track_quest(self, user_id: int, metric: str, amount: int = 1):
        """Called by other cogs when a trackable event happens."""
        quest_keys = METRIC_TO_QUEST_KEYS.get(metric, [])
        if not quest_keys:
            return

        newly_completed = []
        for qk in quest_keys:
            completed = (await self.bot.db_worker.run(lambda: self.bot.db.update_quest_progress(user_id, qk, amount)))
            newly_completed.extend(completed)

        for q in newly_completed:
            reward = TIER_REWARDS.get(q["tier"], 0)
            if reward > 0:
                (await self.bot.db_worker.run(lambda: self.bot.db.add_points(user_id, reward, reason=f"Quest: {q['quest_key']}")))

            if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "quest_completion"))):
                qdate = str(q.get("date") or datetime.now(EST).date().isoformat())
                qrow_id = int(q.get("id") or 0)
                (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                    target_type="user",
                    target_id=int(user_id),
                    kind="quest_complete",
                    dedupe_key=f"quest_complete:{user_id}:{qdate}:{qrow_id}",
                    settings_key="quest_completion",
                    embed={
                        "title": f"📜 Quest Complete! (Tier {q['tier']})",
                        "description": (
                            f"**{q['quest_key'].replace('_', ' ').title()}** — +{reward} pts!"
                        ),
                        "color": int(COLOR_SUCCESS),
                    },
                )))

        if newly_completed and (await self.bot.db_worker.run(lambda: self.bot.db.check_all_quests_complete(user_id))):
            (await self.bot.db_worker.run(lambda: self.bot.db.add_points(user_id, ALL_COMPLETE_BONUS_PTS, reason="All daily quests complete")))
            (await self.bot.db_worker.run(lambda: self.bot.db.add_xp(user_id, ALL_COMPLETE_BONUS_XP)))
            await self.track_quest(user_id, "all_quests_done")

            if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "quest_completion"))):
                bonus_date = datetime.now(EST).date().isoformat()
                (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                    target_type="user",
                    target_id=int(user_id),
                    kind="quest_all_complete",
                    dedupe_key=f"quest_all_complete_bonus:{user_id}:{bonus_date}",
                    settings_key="quest_completion",
                    embed={
                        "title": "🎉 All Quests Complete!",
                        "description": (
                            f"**+{ALL_COMPLETE_BONUS_PTS} pts** and **+{ALL_COMPLETE_BONUS_XP} XP** bonus!"
                        ),
                        "color": int(COLOR_GOLD),
                    },
                )))

    def _build_quests_embed(self, quests: list[dict]) -> discord.Embed:
        embed = discord.Embed(title="📜 Daily Quests", color=COLOR_PRIMARY)
        tier_labels = {1: "Easy", 2: "Medium", 3: "Hard"}
        tier_colors = {1: "🟢", 2: "🟡", 3: "🔴"}

        for q in quests:
            pool_entry = None
            for p in QUEST_POOLS.get(q["tier"], []):
                if p["key"] == q["quest_key"]:
                    pool_entry = p
                    break

            name = pool_entry["name"] if pool_entry else q["quest_key"].replace("_", " ").title()
            desc = pool_entry["desc"] if pool_entry else ""
            reward = TIER_REWARDS.get(q["tier"], 0)
            target = max(int(q.get("target") or 1), 1)
            progress = min(int(q.get("progress") or 0), target)
            pct = int(progress / target * 100)
            filled = pct // 10
            bar = "█" * filled + "░" * (10 - filled)

            if q["completed"]:
                status = f"`{bar}` ✅ Complete!"
            else:
                status = f"`{bar}` `{progress}/{target}` ({pct}%)"

            embed.add_field(
                name=f"{tier_colors[q['tier']]} T{q['tier']} ({tier_labels[q['tier']]}) — +{reward} pts",
                value=f"**{name}**: {desc}\n{status}",
                inline=False,
            )

        all_done = bool(quests) and all(q["completed"] for q in quests)
        if all_done:
            embed.set_footer(text=f"🎉 All quests complete! +{ALL_COMPLETE_BONUS_PTS} pts & +{ALL_COMPLETE_BONUS_XP} XP bonus earned!")
        else:
            remaining = sum(1 for q in quests if not q["completed"])
            embed.set_footer(text=f"{remaining} quest(s) remaining • Complete all 3 for a bonus!")
        return embed

    async def _can_reroll_today(self, uid: int) -> bool:
        perks = await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid))
        if "tactician" not in perks:
            return False
        today_est = datetime.now(EST).date().isoformat()
        used = await self.bot.db_worker.run(lambda: self.bot.db.get_setting(uid, QUEST_REROLL_DATE_KEY, ""))
        return used != today_est

    @app_commands.command(name="quests", description="View today's daily quests")
    async def quests_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (quests) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))

        quests = (await self.bot.db_worker.run(lambda: self.bot.db.get_daily_quests(uid)))
        if not quests:
            (await self.assign_quests_for_user(uid))
            quests = (await self.bot.db_worker.run(lambda: self.bot.db.get_daily_quests(uid)))

        embed = self._build_quests_embed(quests)
        can_reroll = await self._can_reroll_today(uid)
        view = QuestsView(self, uid, quests, can_reroll=can_reroll)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    quest_group = app_commands.Group(name="quest", description="Quest management")

    @quest_group.command(name="reroll", description="Reroll a quest (P2 Tactician perk)")
    @app_commands.describe(tier="Quest tier to reroll (1, 2, or 3)")
    async def reroll(self, interaction: discord.Interaction, tier: app_commands.Range[int, 1, 3]):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (quests) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        async with self.bot.user_locks[uid]:
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))
            perks = (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid)))
            if "tactician" not in perks:
                await interaction.response.send_message(
                    "You need the **Tactician** perk (Prestige 2) to reroll quests.",
                    ephemeral=True
                )
                return

            today_est = datetime.now(EST).date().isoformat()
            if (await self.bot.db_worker.run(lambda: self.bot.db.get_setting(uid, QUEST_REROLL_DATE_KEY, ""))) == today_est:
                await interaction.response.send_message(
                    "You've already used your **Tactician** reroll today (1/day). Try again tomorrow!",
                    ephemeral=True,
                )
                return

            quests = (await self.bot.db_worker.run(lambda: self.bot.db.get_daily_quests(uid)))
            current = next((q for q in quests if q["tier"] == tier), None)
            if not current:
                await interaction.response.send_message("No quest found for that tier.", ephemeral=True)
                return
            if current["completed"]:
                await interaction.response.send_message("That quest is already complete!", ephemeral=True)
                return

            pool = QUEST_POOLS[tier]
            candidates = [p for p in pool if p["key"] != current["quest_key"]]
            if not candidates:
                await interaction.response.send_message("No alternative quests available.", ephemeral=True)
                return

            new = random.choice(candidates)
            (await self.bot.db_worker.run(lambda: self.bot.db.reroll_quest(uid, tier, new["key"], new["target"])))
            (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, QUEST_REROLL_DATE_KEY, today_est)))

            updated_quests = (await self.bot.db_worker.run(lambda: self.bot.db.get_daily_quests(uid)))
            embed = discord.Embed(
                title="🔄 Quest Rerolled!",
                description=f"**T{tier}**: {current['quest_key'].replace('_', ' ').title()} → **{new['name']}**\n{new['desc']}",
                color=COLOR_ORANGE
            )
            view = QuestsView(self, uid, updated_quests, can_reroll=False)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class _RerollTierButton(discord.ui.Button):
    def __init__(self, cog: Quests, user_id: int, tier: int, *, disabled: bool = False):
        super().__init__(
            label=f"Reroll T{tier}",
            emoji="🎲",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
            row=0,
        )
        self.cog = cog
        self.user_id = user_id
        self.tier = tier

    async def callback(self, interaction: discord.Interaction):
        uid = self.user_id
        async with self.cog.bot.user_locks[uid]:
            if not await self.cog._can_reroll_today(uid):
                await interaction.response.send_message(
                    "You've already used your **Tactician** reroll today (1/day).", ephemeral=True
                )
                return
            quests = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_daily_quests(uid))
            current = next((q for q in quests if q["tier"] == self.tier), None)
            if not current or current["completed"]:
                await interaction.response.send_message("That quest cannot be rerolled.", ephemeral=True)
                return
            pool = QUEST_POOLS[self.tier]
            candidates = [p for p in pool if p["key"] != current["quest_key"]]
            if not candidates:
                await interaction.response.send_message("No alternative quests available.", ephemeral=True)
                return
            new = random.choice(candidates)
            today_est = datetime.now(EST).date().isoformat()
            await self.cog.bot.db_worker.run(
                lambda: self.cog.bot.db.reroll_quest(uid, self.tier, new["key"], new["target"])
            )
            await self.cog.bot.db_worker.run(
                lambda: self.cog.bot.db.set_setting(uid, QUEST_REROLL_DATE_KEY, today_est)
            )
            updated_quests = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_daily_quests(uid))
            embed = self.cog._build_quests_embed(updated_quests)
            new_view = QuestsView(self.cog, uid, updated_quests, can_reroll=False)
            await interaction.response.edit_message(
                content=f"🎲 **Rerolled T{self.tier}** → **{new['name']}**!",
                embed=embed,
                view=new_view,
            )


class QuestsView(discord.ui.View):
    def __init__(self, cog: Quests, user_id: int, quests: list[dict], *, can_reroll: bool = False):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        if can_reroll:
            for q in quests:
                self.add_item(
                    _RerollTierButton(cog, user_id, q["tier"], disabled=bool(q.get("completed")))
                )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("These quests belong to another user.", ephemeral=True)
            return False
        if getattr(self.cog.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Quests aren't available in Lite Mode.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Raid Boss", emoji="⚔️", style=discord.ButtonStyle.secondary, row=1)
    async def raid_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if getattr(self.cog.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("This isn't available in Lite Mode.", ephemeral=True)
            return
        raid_cog = self.cog.bot.cogs.get("Raid")
        if not raid_cog or not hasattr(raid_cog, "_build_raid_status_embed"):
            await interaction.response.send_message("Raid module is unavailable.", ephemeral=True)
            return
        boss = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_active_boss())
        if not boss:
            await interaction.response.send_message("No active raid boss right now. Check back Monday!", ephemeral=True)
            return
        from cogs.raid import RaidView
        embed = await raid_cog._build_raid_status_embed(self.user_id, boss)
        view = RaidView(raid_cog, self.user_id, mode="status")
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Points", emoji="💎", style=discord.ButtonStyle.secondary, row=1)
    async def points_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        rewards_cog = self.cog.bot.cogs.get("Rewards")
        if not rewards_cog or not hasattr(rewards_cog, "_build_points_embed"):
            await interaction.response.send_message("Rewards module is unavailable.", ephemeral=True)
            return
        from cogs.rewards import PointsView
        embed, page, total_pages = await rewards_cog._build_points_embed(self.user_id, interaction.user, page=0)
        view = PointsView(rewards_cog, self.user_id, page=page, total_pages=total_pages)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quests = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_daily_quests(self.user_id))
        if not quests:
            await self.cog.assign_quests_for_user(self.user_id)
            quests = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_daily_quests(self.user_id))
        can_reroll = await self.cog._can_reroll_today(self.user_id)
        embed = self.cog._build_quests_embed(quests)
        new_view = QuestsView(self.cog, self.user_id, quests, can_reroll=can_reroll)
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)


async def setup(bot):
    await bot.add_cog(Quests(bot))
