# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord.ext import commands
from discord import app_commands
import logging
import random
from datetime import datetime

from constants import (
    EST, POTION_CATALOG, GACHA_TIERS, COSMETIC_COSTS,
    COLOR_ORANGE, COLOR_SUCCESS, COLOR_ERROR, COLOR_GOLD,
)

log = logging.getLogger("StudyBot.Shop")


class Shop(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def notify_economy_badges(self, user_id: int):
        cog = self.bot.cogs.get("Badges")
        if cog:
            await cog.check_economy_badges(user_id)

    async def _get_potion_params(self, user_id: int, potion_key: str) -> dict:
        """Apply prestige modifiers to a potion."""
        base = POTION_CATALOG[potion_key].copy()
        perks = (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(user_id)))
        if "time_lord" in perks:
            base["hours"] *= 2
        if "master_alchemist" in perks:
            base["mult"] = 2.0
        return base

    async def _build_shop_embed(self, uid: int) -> tuple[discord.Embed, set]:
        def _snap():
            db = self.bot.db
            u = db.get_user(uid)
            p = db.get_prestige_perks(uid)
            cap = db.get_coin_cap(uid)
            fr = db.get_freezes(uid)
            bcn = db.get_active_beacons()
            return u, p, cap, fr, bcn

        user, perks, coin_cap, freezes, active_beacon = await self.bot.db_worker.run(_snap)

        embed = discord.Embed(title="🛒 StudyBot Shop", color=0xE67E22)
        embed.description = (
            f"💎 **{user['points']:,}** pts  •  🪙 **{user['coins']}/{coin_cap}** coins  •  "
            f"🛡️ **{freezes.get('count', 0)}/2** freezes"
        )

        potion_lines = []
        for key, p in POTION_CATALOG.items():
            mod = (await self._get_potion_params(uid, key))
            cost = f"{p['cost_pts']:,} pts" if p["cost_pts"] else f"{p['cost_coins']}c"
            potion_lines.append(f"**{mod['name']}** — {cost} — {mod['mult']}x XP / {mod['hours']}h")
        potion_lines.append(
            "_Same potion again **extends** your current timer (one active buff per potion type)._"
        )
        embed.add_field(name="🧪 Potions", value="\n".join(potion_lines), inline=False)

        es_cost = 2 if "resilient" in perks else 3
        embed.add_field(name="🛡️ Emergency Save", value=f"**{es_cost}c** — +1 Streak Freeze (Mon-Fri, bank must be 0)", inline=False)

        gacha_lines = []
        for tier, g in GACHA_TIERS.items():
            extra = " (5% Jackpot: 50,000 pts!)" if tier == "gold" else ""
            gacha_lines.append(f"**{tier.title()}** — {g['cost']}c{extra}")
        gacha_lines.append("*Use the buttons below or `/gacha <tier>` to pull*")
        embed.add_field(name="🎰 Gacha", value="\n".join(gacha_lines), inline=False)

        beacon_dur = 4 if "time_lord" in perks else 2
        beacon_status = "\n└ 🔥 **Server Beacon is currently LIT!**" if active_beacon else ""
        embed.add_field(
            name="📢 Social",
            value="**Study Bounty** — 5c — Place a pending bounty (activates when they `/study start`)\n"
                  "└ 2h **2.0x XP** window for both + a **points payout** on the target's session end\n"
                  "└ Use `/bounty @user`\n"
                  f"**The Beacon** — 10c — 1.5x raid dmg + 200 pts/hr for {beacon_dur}h\n"
                  f"└ Select in dropdown below or use `/beacon`{beacon_status}",
            inline=False,
        )

        embed.add_field(
            name="🎨 Cosmetics",
            value="**Leaderboard Icon** — 10c — custom thumbnail on **`/profile`** (your Discord avatar)\n"
                  "**Suffix Title** — 15c — customize via `/inventory` → **Customize Cosmetics**\n"
                  "**Role Color** — 25c — customize via `/inventory` → **Customize Cosmetics**",
            inline=False,
        )
        return embed, perks

    @app_commands.command(name="shop", description="Browse the StudyBot shop")
    async def shop_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG/economy features are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))
        embed, perks = await self._build_shop_embed(uid)
        view = ShopView(self, uid, perks=perks)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def _execute_gacha_pull(self, uid: int, display_name: str, tier: str) -> tuple[discord.Embed | None, str | None]:
        async with self.bot.user_locks[uid]:
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, display_name)))
            g = GACHA_TIERS[tier]
            if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, g["cost"]))):
                return None, f"Not enough coins! You need **{g['cost']}c** for a {tier} pull."

            roll = random.randint(1, 100)
            is_jackpot = False
            if roll <= g["loss_pct"]:
                result = random.randint(*g["loss_range"])
                outcome = "loss"
            elif g["jackpot_pct"] > 0 and roll > 100 - g["jackpot_pct"]:
                result = g["jackpot"]
                outcome = "jackpot"
                is_jackpot = True
            else:
                result = random.randint(*g["profit_range"])
                outcome = "profit"

            (await self.bot.db_worker.run(lambda: self.bot.db.add_points(uid, result, reason=f"Gacha {tier}", track_earned=False)))
            (await self.bot.db_worker.run(lambda: self.bot.db.record_gacha(uid, tier, g["cost"], result, is_jackpot)))

            badge_cog = self.bot.cogs.get("Badges")
            if badge_cog:
                await badge_cog.check_deg_gambler_badge(uid)
                await badge_cog.check_economy_badges(uid)

            if outcome == "jackpot":
                embed = discord.Embed(title="🎰💰 JACKPOT! 💰🎰", color=0xF1C40F)
                embed.description = f"You hit the **Gold Jackpot**!\n\n🎉 **+{result:,} points!**"
            elif outcome == "profit":
                embed = discord.Embed(title="🎰 Nice Pull!", color=0x57F287)
                embed.description = f"**{tier.title()} Gacha** — You won **+{result:,} pts**!"
            else:
                embed = discord.Embed(title="🎰 Better Luck Next Time", color=0xE74C3C)
                embed.description = f"**{tier.title()} Gacha** — You got **+{result:,} pts** (cost: {g['cost']}c)"

            user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
            embed.add_field(name="Balance", value=f"💎 {user['points']:,} pts  •  🪙 {user['coins']}c", inline=False)
            await self.notify_economy_badges(uid)
            if badge_cog and user and int(user.get("coins") or 0) == 0:
                await badge_cog.check_calculated_risk_badge(uid)
            return embed, None

    @app_commands.command(name="gacha", description="Try your luck with the gacha!")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.describe(tier="bronze (1c), silver (5c), or gold (15c)")
    @app_commands.choices(tier=[
        app_commands.Choice(name="Bronze (1c)", value="bronze"),
        app_commands.Choice(name="Silver (5c)", value="silver"),
        app_commands.Choice(name="Gold (15c)", value="gold"),
    ])
    async def gacha_cmd(self, interaction: discord.Interaction, tier: str):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG/economy features are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        await interaction.response.defer(ephemeral=True)
        embed, err = await self._execute_gacha_pull(uid, interaction.user.display_name, tier)
        if err:
            await interaction.followup.send(err, ephemeral=True)
            return
        view = GachaResultView(self, uid, tier)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="bounty", description="Send a Study Bounty to a friend (5c)")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.describe(target="The user to send the bounty to")
    async def bounty_cmd(self, interaction: discord.Interaction, target: discord.User):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG/economy features are disabled for your account.", ephemeral=True)
            return
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(target.id):
            await interaction.response.send_message("You can’t place a bounty on that account.", ephemeral=True)
            return
        uid = interaction.user.id
        await interaction.response.defer(ephemeral=True)
        async with self.bot.user_locks[uid]:
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))
            if target.id == uid:
                await interaction.followup.send("You can't bounty yourself!", ephemeral=True)
                return
            target_data = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(target.id)))
            if target_data and target_data.get("ghost_mode"):
                await interaction.followup.send("That user has Ghost Mode enabled.", ephemeral=True)
                return
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(target.id, target.display_name)))
            # Target can only have one active bounty at a time (pending or active buff window)
            if (await self.bot.db_worker.run(lambda: self.bot.db.get_active_bounty(target.id))):
                await interaction.followup.send("That user already has an active bounty. No coins were spent.", ephemeral=True)
                return
            if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, 5))):
                await interaction.followup.send("Not enough coins (5c required).", ephemeral=True)
                return
            bounty_id = (await self.bot.db_worker.run(lambda: self.bot.db.create_bounty(uid, target.id, cost_coins=5)))
            perks = (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid)))

            embed = discord.Embed(
                title="📢 Study Bounty Sent!",
                description=(
                    f"A bounty is now **pending** on {target.mention}.\n"
                    f"It activates when they run **`/study start`**.\n"
                    f"If they don’t start within **12 hours**, your **5c** is refunded automatically."
                ),
                color=0xE67E22
            )
            await interaction.followup.send(embed=embed, view=ShopView(self, uid, perks=perks), ephemeral=True)

            badge_cog = self.bot.cogs.get("Badges")
            if badge_cog:
                await badge_cog.check_sponsor_badge(uid)
                await badge_cog.check_economy_badges(uid)
                u2 = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
                if u2 and int(u2.get("coins") or 0) == 0:
                    await badge_cog.check_calculated_risk_badge(uid)

            if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(target.id, "bounty_activated"))):
                (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                    target_type="user",
                    target_id=target.id,
                    kind="bounty_pending",
                    dedupe_key=f"bounty_pending:{bounty_id}:{target.id}",
                    settings_key="bounty_activated",
                    embed={
                        "title": "📢 You've Received a Study Bounty!",
                        "description": (
                            f"**{interaction.user.display_name}** placed a **pending bounty** on you.\n"
                            f"It activates when you run **`/study start`** (2 hour 2.0× XP window)."
                        ),
                        "color": 0xE67E22,
                    },
                )))

    @app_commands.command(name="beacon", description="Activate The Beacon (10c) — 1.5x raid dmg + 200 pts/hr for 2h")
    @app_commands.checks.cooldown(1, 10.0)
    async def beacon_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG/economy features are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        await interaction.response.defer(ephemeral=True)
        async with self.bot.user_locks[uid]:
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))
            perks = (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid)))
            duration = 4 if "time_lord" in perks else 2

            if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, 10))):
                await interaction.followup.send("Not enough coins (10c required).", ephemeral=True)
                return

            channel_id = getattr(interaction, "channel_id", 0) or 0
            (await self.bot.db_worker.run(lambda: self.bot.db.create_beacon(uid, channel_id, duration)))

            embed = discord.Embed(
                title="🔥 The Beacon is Lit!",
                description=f"**1.5x raid damage** and **+200 pts/hr** for **{duration} hours**!",
                color=0xF1C40F
            )
            await interaction.followup.send(embed=embed, view=ShopView(self, uid, perks=perks), ephemeral=True)

        await self._announce_beacon(interaction, duration)

        badge_cog = self.bot.cogs.get("Badges")
        if badge_cog:
            await badge_cog.check_beacon_badge(uid)
            await badge_cog.check_economy_badges(uid)
            u2 = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
            if u2 and int(u2.get("coins") or 0) == 0:
                await badge_cog.check_calculated_risk_badge(uid)

    async def _announce_beacon(self, interaction: discord.Interaction, duration: int):
        try:
            if getattr(interaction, "guild_id", None):
                announce_ch_id = (await self.bot.db_worker.run(lambda: self.bot.db.get_channel(interaction.guild_id, "beacon")))
                if announce_ch_id:
                    ch = self.bot.get_channel(announce_ch_id)
                    if ch:
                        ann = discord.Embed(
                            title="🔥 The Beacon is Lit!",
                            description=(
                                f"**{interaction.user.display_name}** activated **The Beacon**.\n"
                                f"**1.5x raid damage** and **+200 pts/hr** for **{duration} hours**."
                            ),
                            color=0xF1C40F,
                        )
                        from constants import SB_PING_ROLE_ID
                        await ch.send(
                            content=f"<@&{SB_PING_ROLE_ID}>",
                            embed=ann,
                            allowed_mentions=discord.AllowedMentions(roles=True),
                        )
        except Exception:
            pass


class GachaResultView(discord.ui.View):
    def __init__(self, shop: "Shop", user_id: int, tier: str):
        super().__init__(timeout=120)
        self.shop = shop
        self.user_id = user_id
        self.tier = tier
        self._sync_tier_buttons()

    def _sync_tier_buttons(self):
        cost = GACHA_TIERS.get(self.tier, {}).get("cost", 1)
        self.pull_again_btn.label = f"Pull {self.tier.title()} Again ({cost}c)"
        self.bronze_btn.style = discord.ButtonStyle.success if self.tier == "bronze" else discord.ButtonStyle.secondary
        self.silver_btn.style = discord.ButtonStyle.success if self.tier == "silver" else discord.ButtonStyle.secondary
        self.gold_btn.style = discord.ButtonStyle.success if self.tier == "gold" else discord.ButtonStyle.secondary

    async def _pull_tier(self, interaction: discord.Interaction, tier: str):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your gacha.", ephemeral=True)
            return
        embed, err = await self.shop._execute_gacha_pull(self.user_id, interaction.user.display_name, tier)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        self.tier = tier
        self._sync_tier_buttons()
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Pull Again", style=discord.ButtonStyle.primary, emoji="🔁", row=0)
    async def pull_again_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_tier(interaction, self.tier)

    @discord.ui.button(label="Open Shop", style=discord.ButtonStyle.secondary, emoji="🛒", row=0)
    async def open_shop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your gacha.", ephemeral=True)
            return
        embed, perks = await self.shop._build_shop_embed(self.user_id)
        view = ShopView(self.shop, self.user_id, perks=perks)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Bronze (1c)", style=discord.ButtonStyle.secondary, emoji="🎰", row=1)
    async def bronze_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_tier(interaction, "bronze")

    @discord.ui.button(label="Silver (5c)", style=discord.ButtonStyle.secondary, emoji="🎰", row=1)
    async def silver_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_tier(interaction, "silver")

    @discord.ui.button(label="Gold (15c)", style=discord.ButtonStyle.secondary, emoji="🎰", row=1)
    async def gold_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_tier(interaction, "gold")


class ShopView(discord.ui.View):
    def __init__(self, shop: "Shop", user_id: int, *, perks: set | None = None):
        super().__init__(timeout=180)
        self.shop = shop
        self.bot = shop.bot
        self.user_id = user_id
        es_cost = 2 if (perks and "resilient" in perks) else 3
        for opt in self.select_item.options:
            if opt.value == "emergency_save":
                opt.label = f"Emergency Save ({es_cost}c)"

    @discord.ui.select(
        placeholder="Choose an item to buy...",
        options=[
            discord.SelectOption(label="Small Potion (800 pts)", value="small_potion", emoji="🧪"),
            discord.SelectOption(label="Large Potion (1,500 pts)", value="large_potion", emoji="🧪"),
            discord.SelectOption(label="Mega Potion (4c)", value="mega_potion", emoji="🧪"),
            discord.SelectOption(label="Emergency Save (3c)", value="emergency_save", emoji="🛡️"),
            discord.SelectOption(label="The Beacon (10c)", value="the_beacon", emoji="🔥"),
            discord.SelectOption(label="Leaderboard Icon (10c)", value="lb_icon", emoji="🎨"),
            discord.SelectOption(label="Suffix Title (15c)", value="suffix_title", emoji="🏷️"),
            discord.SelectOption(label="Role Color (25c)", value="role_color", emoji="🎨"),
        ],
        row=0,
    )
    async def select_item(self, interaction: discord.Interaction, select: discord.ui.Select):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your shop.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        uid = self.user_id
        choice = select.values[0]

        async with self.bot.user_locks[uid]:
            user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
            perks = (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige_perks(uid)))
            shop_cog = self.shop

            if choice in POTION_CATALOG:
                cat = POTION_CATALOG[choice]
                params = (await shop_cog._get_potion_params(uid, choice)) if shop_cog else cat

                if cat["cost_pts"] > 0:
                    if not (await self.bot.db_worker.run(lambda: self.bot.db.deduct_points(uid, cat["cost_pts"]))):
                        await interaction.followup.send("Not enough points!", ephemeral=True)
                        return
                elif cat["cost_coins"] > 0:
                    if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, cat["cost_coins"]))):
                        await interaction.followup.send("Not enough coins!", ephemeral=True)
                        return

                _, extended = (await self.bot.db_worker.run(lambda: self.bot.db.activate_potion(uid, f"potion_{choice}", params["mult"], params["hours"])))
                verb = "Time extended!" if extended else "Activated!"
                embed = discord.Embed(
                    title=f"🧪 {params['name']} — {verb}",
                    description=f"**{params['mult']}x XP** — **+{params['hours']}h** added to this buff.",
                    color=0x57F287
                )
                await interaction.edit_original_response(embed=embed, view=ShopView(shop_cog, uid, perks=perks))
                await shop_cog.notify_economy_badges(uid)
                u2 = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
                if u2 and int(u2.get("coins") or 0) == 0:
                    badge_cog = self.bot.cogs.get("Badges")
                    if badge_cog:
                        await badge_cog.check_calculated_risk_badge(uid)

            elif choice == "emergency_save":
                now = datetime.now(EST)
                if now.weekday() >= 5:
                    await interaction.followup.send("Emergency Save can only be used Mon-Fri.", ephemeral=True)
                    return
                freezes = (await self.bot.db_worker.run(lambda: self.bot.db.get_freezes(uid)))
                if freezes["count"] > 0:
                    await interaction.followup.send("Your freeze bank must be 0 to buy this.", ephemeral=True)
                    return
                cost = 2 if "resilient" in perks else 3
                if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, cost))):
                    await interaction.followup.send(f"Not enough coins ({cost}c required).", ephemeral=True)
                    return
                (await self.bot.db_worker.run(lambda: self.bot.db.add_freeze(uid)))
                embed = discord.Embed(
                    title="🛡️ Emergency Save Purchased!",
                    description="**+1 Streak Freeze** added to your bank.",
                    color=0x57F287
                )
                await interaction.edit_original_response(embed=embed, view=ShopView(shop_cog, uid, perks=perks))
                await shop_cog.notify_economy_badges(uid)
                u2 = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
                if u2 and int(u2.get("coins") or 0) == 0:
                    badge_cog = self.bot.cogs.get("Badges")
                    if badge_cog:
                        await badge_cog.check_calculated_risk_badge(uid)

            elif choice == "the_beacon":
                duration = 4 if "time_lord" in perks else 2
                if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, 10))):
                    await interaction.followup.send("Not enough coins (10c required).", ephemeral=True)
                    return
                channel_id = getattr(interaction, "channel_id", 0) or 0
                (await self.bot.db_worker.run(lambda: self.bot.db.create_beacon(uid, channel_id, duration)))
                embed = discord.Embed(
                    title="🔥 The Beacon is Lit!",
                    description=f"**1.5x raid damage** and **+200 pts/hr** for **{duration} hours**!",
                    color=0xF1C40F,
                )
                await interaction.edit_original_response(embed=embed, view=ShopView(shop_cog, uid, perks=perks))
                if shop_cog:
                    await shop_cog._announce_beacon(interaction, duration)
                badge_cog = self.bot.cogs.get("Badges")
                if badge_cog:
                    await badge_cog.check_beacon_badge(uid)
                await shop_cog.notify_economy_badges(uid)
                u2 = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
                if u2 and int(u2.get("coins") or 0) == 0:
                    if badge_cog:
                        await badge_cog.check_calculated_risk_badge(uid)

            elif choice in COSMETIC_COSTS:
                cost = COSMETIC_COSTS[choice]
                if not (await self.bot.db_worker.run(lambda: self.bot.db.remove_coins(uid, cost))):
                    await interaction.followup.send(f"Not enough coins ({cost}c required).", ephemeral=True)
                    return
                (await self.bot.db_worker.run(lambda: self.bot.db.add_inventory_item(uid, "cosmetic", choice)))
                desc = f"**{choice.replace('_', ' ').title()}** added to your inventory!"
                if choice == "lb_icon":
                    desc += "\n\nUse **`/profile`** — your Discord avatar shows as the card thumbnail."
                elif choice in ("suffix_title", "role_color"):
                    desc += "\n\nOpen **`/inventory`** and click **🎨 Customize Cosmetics** to set your new style!"
                embed = discord.Embed(
                    title="🎨 Cosmetic Purchased!",
                    description=desc,
                    color=0x57F287
                )
                await interaction.edit_original_response(embed=embed, view=ShopView(shop_cog, uid, perks=perks))
                await shop_cog.notify_economy_badges(uid)
                u2 = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
                if u2 and int(u2.get("coins") or 0) == 0:
                    badge_cog = self.bot.cogs.get("Badges")
                    if badge_cog:
                        await badge_cog.check_calculated_risk_badge(uid)

    async def _pull_gacha_from_shop(self, interaction: discord.Interaction, tier: str):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your shop.", ephemeral=True)
            return
        embed, err = await self.shop._execute_gacha_pull(self.user_id, interaction.user.display_name, tier)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        await interaction.response.edit_message(embed=embed, view=GachaResultView(self.shop, self.user_id, tier))

    @discord.ui.button(label="Bronze (1c)", style=discord.ButtonStyle.secondary, emoji="🎰", row=1)
    async def gacha_bronze_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_gacha_from_shop(interaction, "bronze")

    @discord.ui.button(label="Silver (5c)", style=discord.ButtonStyle.primary, emoji="🎰", row=1)
    async def gacha_silver_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_gacha_from_shop(interaction, "silver")

    @discord.ui.button(label="Gold (15c)", style=discord.ButtonStyle.success, emoji="🎰", row=1)
    async def gacha_gold_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._pull_gacha_from_shop(interaction, "gold")

    @discord.ui.button(label="Shop Home", style=discord.ButtonStyle.secondary, emoji="🛒", row=1)
    async def refresh_shop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your shop.", ephemeral=True)
            return
        embed, perks = await self.shop._build_shop_embed(self.user_id)
        await interaction.response.edit_message(embed=embed, view=ShopView(self.shop, self.user_id, perks=perks))

    @discord.ui.button(label="Inventory", style=discord.ButtonStyle.secondary, emoji="🎒", row=1)
    async def inventory_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your shop.", ephemeral=True)
            return
        econ_cog = self.bot.cogs.get("Economy")
        if not econ_cog:
            await interaction.response.send_message("Inventory is unavailable right now.", ephemeral=True)
            return
        from cogs.economy import InventoryView
        embed, items = await econ_cog._build_inventory_embed(self.user_id)
        await interaction.response.edit_message(embed=embed, view=InventoryView(econ_cog, self.user_id, items))

    @discord.ui.button(label="Points / Convert", style=discord.ButtonStyle.secondary, emoji="💎", row=2)
    async def points_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your shop.", ephemeral=True)
            return
        rewards_cog = self.bot.cogs.get("Rewards")
        if not rewards_cog or not hasattr(rewards_cog, "_build_points_embed"):
            await interaction.response.send_message("Rewards module is unavailable right now.", ephemeral=True)
            return
        from cogs.rewards import PointsView
        embed, page, total_pages = await rewards_cog._build_points_embed(self.user_id, interaction.user, page=0)
        await interaction.response.edit_message(
            embed=embed,
            view=PointsView(rewards_cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Prestige Perks", style=discord.ButtonStyle.secondary, emoji="🎖️", row=2)
    async def prestige_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your shop.", ephemeral=True)
            return
        econ_cog = self.bot.cogs.get("Economy")
        if not econ_cog or not hasattr(econ_cog, "_build_prestige_roadmap_embed"):
            await interaction.response.send_message("Economy module is unavailable right now.", ephemeral=True)
            return
        from cogs.economy import PrestigeRoadmapView
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(self.user_id))) or {}
        embed = econ_cog._build_prestige_roadmap_embed(user)
        await interaction.response.edit_message(
            embed=embed,
            view=PrestigeRoadmapView(econ_cog, self.user_id),
        )


async def setup(bot):
    await bot.add_cog(Shop(bot))
