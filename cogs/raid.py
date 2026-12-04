# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import asyncio
import discord
from discord.ext import commands
from discord import app_commands
import logging
import random
from datetime import datetime

from utils import fmt_hp, parse_stored, utcnow_naive
from constants import (
    SEED_HP,
    COLOR_PRIMARY,
    COLOR_SUCCESS,
    COLOR_ERROR,
    COLOR_RAID,
    COLOR_GOLD,
)

log = logging.getLogger("StudyBot.Raid")


class Raid(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def handle_boss_cycle(self):
        """Called every Monday at midnight by the scheduler."""
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_boss()))

        if boss:
            ends = parse_stored(boss["ends_at"])
            now = utcnow_naive()
            if now >= ends:
                await self._resolve_boss(boss)
            else:
                return

        last_boss = (await self._get_last_boss())
        if last_boss:
            next_hp = (await self.bot.db_worker.run(lambda: self.bot.db.calculate_next_boss_hp(last_boss)))
        else:
            next_hp = SEED_HP

        (await self._spawn_new_boss(next_hp))

    async def _get_last_boss(self):
        return (await self.bot.db_worker.run(lambda: self.bot.db.get_last_ended_boss()))

    async def _spawn_new_boss(self, hp: int):
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.spawn_boss(hp)))
        log.info(f"Spawned raid boss #{boss['id']} with {hp} HP")
        asyncio.create_task(self._announce_boss(boss))

    async def broadcast_daily_progress(self):
        """Post current boss HP to each guild's raid (or general) channel — scheduled once daily."""
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_boss()))
        if not boss:
            return

        ends = parse_stored(boss["ends_at"])
        now = utcnow_naive()
        remaining = ends - now
        if remaining.total_seconds() <= 0:
            return

        days_left = max(remaining.days, 0)
        hours_left = max(remaining.seconds // 3600, 0)
        embed = discord.Embed(
            title="⚔️ Raid boss — server update",
            color=COLOR_RAID,
            description="Study to deal damage! **1 min studied = 1 damage** (Beacon can boost raid damage).",
        )
        embed.add_field(name="Boss HP", value=fmt_hp(boss["hp_remaining"], boss["hp"]), inline=False)
        embed.add_field(name="⏳ Time left", value=f"{days_left}d {hours_left}h", inline=True)
        embed.set_footer(text="Use /raid for your stats • /raid_leaderboard for rankings")

        for guild in self.bot.guilds:
            channel_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(guild.id, "raid")))
            if not channel_id:
                channel_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(guild.id, "general")))
            if not channel_id:
                continue
            channel = self.bot.get_channel(channel_id)
            if channel:
                try:
                    from constants import SB_PING_ROLE_ID
                    await channel.send(
                        content=f"<@&{SB_PING_ROLE_ID}>",
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(roles=True),
                    )
                except Exception as e:
                    log.debug("Raid daily digest send failed (guild=%s, channel=%s): %s", guild.id, channel_id, e)

    async def _announce_boss(self, boss: dict):
        for guild in self.bot.guilds:
            channel_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(guild.id, "raid")))
            if not channel_id:
                channel_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(guild.id, "general")))
            if not channel_id:
                continue
            channel = self.bot.get_channel(channel_id)
            if not channel:
                continue
            embed = discord.Embed(
                title="⚔️ A New Raid Boss Has Appeared!",
                description=f"**HP:** {boss['hp']:,}\n"
                            f"Deal damage by studying! (1 min = 1 damage)\n\n"
                            f"The boss escapes in **14 days**. Can you defeat it?",
                color=COLOR_RAID
            )
            embed.set_footer(text="Use /raid to check status • Study to deal damage!")
            try:
                from constants import SB_PING_ROLE_ID
                await channel.send(
                    content=f"<@&{SB_PING_ROLE_ID}>",
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(roles=True),
                )
            except Exception as e:
                log.debug("Raid boss announce failed (guild=%s, channel=%s): %s", guild.id, channel_id, e)

    async def _resolve_boss(self, boss: dict):
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.end_boss(boss["id"])))
        if not boss:
            return

        killed = boss["killed"]
        lb = (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_leaderboard(boss["id"], limit=20)))
        participants = (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_participants(boss["id"], min_damage=60)))

        # Podium rewards
        podium_rewards = [
            (0, 5, 2000, "🥇 1st — Raid champion"),
            (1, 3, 1000, "🥈 2nd Place"),
            (2, 1, 500,  "🥉 3rd Place"),
        ]

        awarded = []
        for idx, coins, xp, label in podium_rewards:
            if idx < len(lb):
                entry = lb[idx]
                uid = entry["user_id"]
                (await self.bot.db_worker.run(lambda: self.bot.db.add_coins(uid, coins)))
                (await self.bot.db_worker.run(lambda: self.bot.db.add_xp(uid, xp)))
                awarded.append(f"{label}: <@{uid}> ({entry['raw_damage']:,} dmg) — +{coins}c +{xp:,} XP")

        if not killed and lb:
            mvp = lb[0]
            (await self.bot.db_worker.run(lambda: self.bot.db.add_coins(mvp["user_id"], 1)))
            awarded.append(f"🏅 MVP (Pity): <@{mvp['user_id']}> — +1c")
            badge_cog = self.bot.cogs.get("Badges")
            if badge_cog:
                await badge_cog.check_valiant_pity_badge(mvp["user_id"])

        top3_ids = {lb[i]["user_id"] for i in range(min(3, len(lb)))}
        participant_uids = {p["user_id"] for p in participants}

        for p in participants:
            uid = p["user_id"]
            scav = "scavenger" in (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid)))
            if uid in top3_ids:
                if scav:
                    (await self._roll_participation(uid, boss, rolls=1))
            else:
                (await self._roll_participation(uid, boss, rolls=2 if scav else 1))

        # P2 Scavenger: podium + <60 dmg edge case — still get 1 participation roll
        for i in range(min(3, len(lb))):
            uid = lb[i]["user_id"]
            if uid in participant_uids:
                continue
            if "scavenger" not in (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid))):
                continue
            (await self._roll_participation(uid, boss, rolls=1))

        badge_cog = self.bot.cogs.get("Badges")
        if badge_cog:
            for i in range(min(3, len(lb))):
                await badge_cog.check_mvp_podium_finish(lb[i]["user_id"])
            if killed:
                for uid in (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_damage_user_ids(boss["id"]))):
                    await badge_cog.check_raid_badges(uid, {"killed": True})

        await self._announce_result(boss, awarded, lb[:5])

    async def _roll_participation(self, user_id: int, boss: dict, rolls: int = 1):
        for _ in range(rolls):
            roll = random.randint(1, 100)
            if roll <= 50:
                (await self.bot.db_worker.run(lambda: self.bot.db.add_xp(user_id, 300)))
            elif roll <= 85:
                (await self.bot.db_worker.run(lambda: self.bot.db.add_points(user_id, 500, reason="Raid participation")))
            else:
                (await self.bot.db_worker.run(lambda: self.bot.db.add_coins(user_id, 1)))

    async def _announce_result(self, boss: dict, awarded: list, top5: list):
        killed = boss["killed"]
        title = "⚔️ Raid Boss Defeated!" if killed else "⚔️ Raid Boss Escaped!"
        color = COLOR_SUCCESS if killed else COLOR_ERROR

        embed = discord.Embed(title=title, color=color)
        desc = f"**HP:** {boss['hp_remaining']:,}/{boss['hp']:,}\n"
        if killed:
            desc += "The boss has been **slain**! 🎉"
        else:
            desc += "The boss **escaped**. Better luck next time."
        embed.description = desc

        if awarded:
            embed.add_field(name="🏆 Rewards", value="\n".join(awarded), inline=False)

        if top5:
            lines = []
            for i, entry in enumerate(top5):
                medal = ["🥇", "🥈", "🥉"][i] if i < 3 else f"#{i+1}"
                lines.append(f"{medal} <@{entry['user_id']}> — {entry['raw_damage']:,} dmg")
            embed.add_field(name="📊 Top Damage", value="\n".join(lines), inline=False)

        for guild in self.bot.guilds:
            channel_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(guild.id, "raid")))
            if not channel_id:
                channel_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(guild.id, "general")))
            if not channel_id:
                continue
            channel = self.bot.get_channel(channel_id)
            if channel:
                try:
                    from constants import SB_PING_ROLE_ID
                    await channel.send(
                        content=f"<@&{SB_PING_ROLE_ID}>",
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(roles=True),
                    )
                except Exception as e:
                    log.debug("Raid resolution send failed (guild=%s, channel=%s): %s", guild.id, channel_id, e)

    async def _build_raid_status_embed(self, uid: int, boss: dict) -> discord.Embed:
        ends = parse_stored(boss["ends_at"])
        now = utcnow_naive()
        remaining = ends - now
        days_left = max(remaining.days, 0)
        hours_left = max(remaining.seconds // 3600, 0)

        user_dmg = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_raid_damage(uid, boss["id"])))
        lb = (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_leaderboard(boss["id"], limit=100)))
        user_rank = next((idx + 1 for idx, row in enumerate(lb) if row["user_id"] == uid), None)
        rank_label = f"#{user_rank} of {len(lb)}" if user_rank else ("Unranked" if lb else "No raiders yet")
        loot_label = "✅ Qualified (60+ dmg)" if user_dmg >= 60 else f"⏳ {60 - user_dmg} more dmg needed"

        embed = discord.Embed(title="⚔️ Raid Boss", color=COLOR_RAID)
        embed.add_field(name="HP", value=fmt_hp(boss["hp_remaining"], boss["hp"]), inline=False)
        embed.add_field(name="⏳ Time Left", value=f"{days_left}d {hours_left}h", inline=True)
        embed.add_field(name="⚔️ Your Damage", value=f"{user_dmg:,}", inline=True)
        embed.add_field(name="📊 Your Rank", value=rank_label, inline=True)
        embed.add_field(name="🎁 Participation Loot", value=loot_label, inline=False)
        embed.set_footer(text="Study to deal damage! 1 min = 1 dmg • 60+ dmg qualifies for end-of-cycle loot")
        return embed

    async def _build_raid_lb_embed(self, boss: dict, lb: list[dict]) -> discord.Embed:
        lines = []
        for i, entry in enumerate(lb):
            medal = ["🥇", "🥈", "🥉"][i] if i < 3 else f"`#{i+1}`"
            name = entry.get("username") or f"User {entry['user_id']}"
            lines.append(f"{medal} **{name}** — {entry['raw_damage']:,} dmg")

        embed = discord.Embed(title="⚔️ Raid Leaderboard", color=COLOR_RAID)
        embed.description = "\n".join(lines) if lines else "_No damage dealt yet!_"
        embed.add_field(
            name="Boss HP",
            value=fmt_hp(boss["hp_remaining"], boss["hp"]),
            inline=False,
        )
        return embed

    @app_commands.command(
        name="raid",
        description="Boss HP, time left, and your damage — study minutes add damage each session",
    )
    async def raid_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (raids) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        await interaction.response.defer(ephemeral=True)
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_boss()))

        if not boss:
            await interaction.followup.send("No active raid boss right now. Check back Monday!", ephemeral=True)
            return

        embed = await self._build_raid_status_embed(uid, boss)
        view = RaidView(self, uid, mode="status")
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @app_commands.command(
        name="raid_leaderboard",
        description="Top damage dealers for the current boss — podium rewards when the cycle ends",
    )
    async def raid_lb_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (raids) are disabled for your account.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_boss()))
        if not boss:
            await interaction.followup.send("No active raid boss.", ephemeral=True)
            return

        lb = (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_leaderboard(boss["id"], limit=15)))
        embed = await self._build_raid_lb_embed(boss, lb)
        view = RaidView(self, interaction.user.id, mode="leaderboard")
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


class RaidView(discord.ui.View):
    def __init__(self, cog: Raid, user_id: int, mode: str = "status"):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.mode = mode
        self._sync_styles()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return False
        if getattr(self.cog.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("This isn't available in Lite Mode.", ephemeral=True)
            return False
        return True

    def _sync_styles(self):
        self.status_btn.style = discord.ButtonStyle.success if self.mode == "status" else discord.ButtonStyle.secondary
        self.lb_btn.style = discord.ButtonStyle.success if self.mode == "leaderboard" else discord.ButtonStyle.secondary

    async def _render(self, interaction: discord.Interaction):
        boss = (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_active_boss()))
        if not boss:
            await interaction.response.edit_message(content="No active raid boss right now.", embed=None, view=None)
            return
        self._sync_styles()
        if self.mode == "leaderboard":
            lb = (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_raid_leaderboard(boss["id"], limit=15)))
            embed = await self.cog._build_raid_lb_embed(boss, lb)
        else:
            embed = await self.cog._build_raid_status_embed(self.user_id, boss)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Boss Status", style=discord.ButtonStyle.secondary, emoji="⚔️", row=0)
    async def status_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.mode = "status"
        await self._render(interaction)

    @discord.ui.button(label="Leaderboard", style=discord.ButtonStyle.secondary, emoji="🏆", row=0)
    async def lb_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.mode = "leaderboard"
        await self._render(interaction)

    @discord.ui.button(label="Quests", style=discord.ButtonStyle.secondary, emoji="📜", row=0)
    async def quests_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quests_cog = self.cog.bot.cogs.get("Quests")
        if not quests_cog or not hasattr(quests_cog, "_build_quests_embed"):
            await interaction.response.send_message("Quests module is unavailable.", ephemeral=True)
            return
        from cogs.quests import QuestsView
        uid = self.user_id
        quests = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_daily_quests(uid))
        if not quests:
            await quests_cog.assign_quests_for_user(uid)
            quests = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_daily_quests(uid))
        can_reroll = await quests_cog._can_reroll_today(uid)
        embed = quests_cog._build_quests_embed(quests)
        view = QuestsView(quests_cog, uid, quests, can_reroll=can_reroll)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Shop", style=discord.ButtonStyle.secondary, emoji="🛒", row=0)
    async def shop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        shop_cog = self.cog.bot.cogs.get("Shop")
        if not shop_cog or not hasattr(shop_cog, "_build_shop_embed"):
            await interaction.response.send_message("Shop module is unavailable.", ephemeral=True)
            return
        from cogs.shop import ShopView
        embed, perks = await shop_cog._build_shop_embed(self.user_id)
        view = ShopView(shop_cog, self.user_id, perks=perks)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary, emoji="🔄", row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._render(interaction)


async def setup(bot):
    await bot.add_cog(Raid(bot))
