# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord import app_commands
from discord.ext import commands
from datetime import timezone
import logging

from constants import COLOR_GOLD, COLOR_SUCCESS, COLOR_ERROR, COLOR_MUTED
from utils import fmt_date_us_from_iso, fmt_datetime_us_est, parse_stored

log = logging.getLogger("StudyBot.Rewards")


class Rewards(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    reward = app_commands.Group(name="reward", description="Manage your personal rewards shop")

    # ── Shared autocomplete helper ────────────────────────────────────────────

    async def _autocomplete_reward_id(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        rewards = (await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(interaction.user.id)))
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id)))
        choices = []
        for r in rewards:
            can_afford = "✅" if user["points"] >= r["cost"] else "❌"
            label = f"{can_afford} #{r['id']} — {r['name']} — 💎 {r['cost']}"
            if current.lower() in r["name"].lower() or current == str(r["id"]) or current == "":
                choices.append(app_commands.Choice(name=label[:100], value=r["id"]))
        return choices[:25]

    # ── /reward add ───────────────────────────────────────────────────────────

    @reward.command(name="add", description="Add a reward to your personal shop")
    @app_commands.describe(
        name="What the reward is (e.g. '30 min gaming', 'snack break')",
        cost="How many points it costs",
        description="Optional description"
    )
    async def reward_add(
        self,
        interaction: discord.Interaction,
        name: str,
        cost: app_commands.Range[int, 1, 100000],
        description: str = ""
    ):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        rid = (await self.bot.db_worker.run(lambda: self.bot.db.add_reward(interaction.user.id, name, description, cost)))
        rewards = (await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(interaction.user.id)))
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id)))
        embed = discord.Embed(title="🏪 Reward Added!", color=COLOR_GOLD)
        embed.add_field(name="Reward", value=name, inline=True)
        embed.add_field(name="Cost", value=f"💎 {cost}", inline=True)
        if description:
            embed.add_field(name="Description", value=description, inline=False)
        embed.set_footer(text=f"Reward #{rid} • Redeem with /reward redeem {rid}")
        view = RewardShopView(self, interaction.user.id, rewards, user["points"] if user else 0)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ── /reward list ──────────────────────────────────────────────────────────

    def _build_reward_list_embed(self, rewards: list[dict], points: int) -> discord.Embed:
        embed = discord.Embed(
            title="🏪 Your Rewards Shop",
            description=f"Balance: **💎 {points} points**",
            color=COLOR_GOLD,
        )
        for r in rewards[:25]:
            can_afford = "✅" if points >= r["cost"] else "❌"
            embed.add_field(
                name=f"{can_afford} #{r['id']} — {r['name']} — 💎 {r['cost']}"[:256],
                value=(r.get("description") or "—")[:1024],
                inline=False,
            )
        embed.set_footer(text="Select a reward below to redeem, or use /reward redeem <id>")
        return embed

    @reward.command(name="list", description="Browse your rewards shop")
    async def reward_list(self, interaction: discord.Interaction):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        rewards = (await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(interaction.user.id)))
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id)))

        view = RewardShopView(self, interaction.user.id, rewards, user["points"])
        if not rewards:
            await interaction.response.send_message(
                "🏪 Your shop is empty! Add rewards with `/reward add` or the button below.\n"
                "Ideas: `30 min gaming`, `snack break`, `episode of a show`, `day off`",
                view=view,
                ephemeral=True,
            )
            return

        embed = self._build_reward_list_embed(rewards, user["points"])
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ── /reward edit ──────────────────────────────────────────────────────────

    @reward.command(name="edit", description="Edit an existing reward in your personal shop")
    @app_commands.describe(
        reward_id="Reward ID to edit (from /reward list)",
        name="New reward name (leave empty to keep current)",
        cost="New point cost (leave empty to keep current)",
        description="New description or 'clear' to remove (leave empty to keep current)",
    )
    async def reward_edit(
        self,
        interaction: discord.Interaction,
        reward_id: int,
        name: str = "",
        cost: app_commands.Range[int, 1, 100000] | None = None,
        description: str = "",
    ):
        await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user)))
        reward = await self.bot.db_worker.run(lambda: self.bot.db.get_reward(reward_id, interaction.user.id))
        if not reward:
            await interaction.response.send_message(f"❌ Reward `#{reward_id}` not found.", ephemeral=True)
            return

        if not name.strip() and cost is None and not description.strip():
            await interaction.response.send_modal(EditRewardModal(self, reward))
            return

        updates: dict = {}
        if name.strip():
            updates["name"] = name.strip()
        if cost is not None:
            updates["cost"] = cost
        if description.strip():
            raw_desc = description.strip()
            updates["description"] = "" if raw_desc.lower() in ("clear", "none", "remove") else raw_desc

        updated = await self.bot.db_worker.run(
            lambda: self.bot.db.update_reward(reward_id, interaction.user.id, **updates)
        )
        if not updated:
            await interaction.response.send_message(f"❌ Reward `#{reward_id}` could not be updated.", ephemeral=True)
            return

        rewards = await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(interaction.user.id))
        user = await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id))
        embed = discord.Embed(title="✏️ Reward Updated!", color=COLOR_GOLD)
        embed.add_field(name="Reward", value=updated["name"], inline=True)
        embed.add_field(name="Cost", value=f"💎 {updated['cost']}", inline=True)
        if updated.get("description"):
            embed.add_field(name="Description", value=updated["description"], inline=False)
        embed.set_footer(text=f"Reward #{reward_id}")
        view = RewardShopView(self, interaction.user.id, rewards, user["points"] if user else 0)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @reward_edit.autocomplete("reward_id")
    async def reward_edit_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_reward_id(interaction, current)

    # ── /reward redeem ────────────────────────────────────────────────────────

    @reward.command(name="redeem", description="Redeem a reward with your points")
    @app_commands.describe(reward_id="Reward to redeem (from /reward list)")
    async def reward_redeem(self, interaction: discord.Interaction, reward_id: int):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        reward = (await self.bot.db_worker.run(lambda: self.bot.db.get_reward(reward_id, interaction.user.id)))

        if not reward:
            await interaction.response.send_message(f"❌ Reward `#{reward_id}` not found.", ephemeral=True)
            return

        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id)))
        if user["points"] < reward["cost"]:
            short = reward["cost"] - user["points"]
            await interaction.response.send_message(
                f"❌ Need **{short} more points** to redeem **{reward['name']}**.",
                ephemeral=True,
            )
            return

        view = RedeemView(self.bot, interaction.user.id, reward, cog=self)
        embed = discord.Embed(title="🛒 Confirm Redemption?", color=COLOR_GOLD)
        embed.add_field(name="Reward", value=reward["name"], inline=True)
        embed.add_field(name="Cost", value=f"💎 {reward['cost']}", inline=True)
        embed.add_field(name="After", value=f"💎 {user['points'] - reward['cost']}", inline=True)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass

    @reward_redeem.autocomplete("reward_id")
    async def reward_redeem_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_reward_id(interaction, current)

    # ── /reward delete ────────────────────────────────────────────────────────

    @reward.command(name="delete", description="Remove a reward from your shop")
    @app_commands.describe(reward_id="Reward to delete")
    async def reward_delete(self, interaction: discord.Interaction, reward_id: int):
        if (await self.bot.db_worker.run(lambda: self.bot.db.delete_reward(reward_id, interaction.user.id))):
            rewards = (await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(interaction.user.id)))
            user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(interaction.user.id)))
            view = RewardShopView(self, interaction.user.id, rewards, user["points"] if user else 0)
            await interaction.response.send_message(f"🗑️ Reward `#{reward_id}` deleted.", view=view, ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ Reward `#{reward_id}` not found.", ephemeral=True)

    @reward_delete.autocomplete("reward_id")
    async def reward_delete_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_reward_id(interaction, current)

    # ── /reward history ───────────────────────────────────────────────────────

    async def _build_reward_history_embed(
        self, uid: int, *, page: int = 0
    ) -> tuple[discord.Embed | None, int, int]:
        history = (await self.bot.db_worker.run(lambda: self.bot.db.get_redemption_history(uid, limit=100)))
        if not history:
            return None, 0, 1
        per_page = 8
        total_pages = max(1, (len(history) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        page_rows = history[page * per_page : (page + 1) * per_page]
        total_spent = sum(int(r.get("cost") or 0) for r in history)

        embed = discord.Embed(
            title="🎁 Redemption History",
            description=f"**{len(history)}** total redemption(s) • **💎 {total_spent:,}** pts spent",
            color=COLOR_GOLD,
        )
        for r in page_rows:
            raw = r.get("redeemed_at") or ""
            try:
                rd = parse_stored(raw).replace(tzinfo=timezone.utc)
                when = fmt_datetime_us_est(rd, with_seconds=False)
            except Exception:
                when = fmt_date_us_from_iso(raw[:10]) if raw else "—"
            embed.add_field(
                name=f"🎁 {r['reward_name']} — 💎 {r['cost']}",
                value=when,
                inline=False,
            )
        embed.set_footer(text=f"Page {page + 1}/{total_pages} • {len(history)} redemptions")
        return embed, page, total_pages

    @reward.command(name="history", description="View your redemption history")
    async def reward_history(self, interaction: discord.Interaction):
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        embed, page, total_pages = await self._build_reward_history_embed(uid, page=0)
        view = RewardHistoryView(self, uid, page=page, total_pages=total_pages)
        if not embed:
            await interaction.response.send_message("No redemptions yet!", view=view, ephemeral=True)
            return
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ── /points ───────────────────────────────────────────────────────────────

    async def _build_points_embed(
        self, uid: int, author, *, page: int = 0
    ) -> tuple[discord.Embed, int, int]:
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
        history = (await self.bot.db_worker.run(lambda: self.bot.db.get_point_history(uid, limit=50)))
        per_page = 8
        total_pages = max(1, (len(history) + per_page - 1) // per_page) if history else 1
        page = max(0, min(page, total_pages - 1))
        page_rows = history[page * per_page : (page + 1) * per_page] if history else []

        embed = discord.Embed(title="💎 Points Balance", color=COLOR_GOLD)
        avatar_url = getattr(getattr(author, "display_avatar", None), "url", None)
        embed.set_author(name=str(author), icon_url=avatar_url)
        embed.add_field(name="Balance", value=f"💎 **{user['points']:,}**", inline=True)
        is_lite = getattr(self.bot, "is_lite_user", lambda _uid: False)(uid)
        if not is_lite:
            embed.add_field(name="Coins", value=f"🪙 **{user.get('coins', 0)}**", inline=True)
            embed.add_field(name="Total XP", value=f"⭐ **{user['total_xp']:,}**", inline=True)
        embed.add_field(name="Streak", value=f"🔥 **{user['streak']} days**", inline=True)

        if page_rows:
            lines = []
            for h in page_rows:
                sign = "+" if h["delta"] > 0 else ""
                raw = h.get("created_at") or ""
                try:
                    hd = parse_stored(raw).replace(tzinfo=timezone.utc)
                    dlabel = fmt_datetime_us_est(hd, with_seconds=False)
                except Exception:
                    dlabel = fmt_date_us_from_iso(raw[:10]) if raw else "—"
                lines.append(f"`{sign}{h['delta']}` {h['reason'] or '—'} _{dlabel}_")
            embed.add_field(name="Recent Transactions", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="Recent Transactions", value="_No point transactions yet._", inline=False)
        embed.set_footer(text=f"Page {page + 1}/{total_pages} • {len(history)} recent transactions")
        return embed, page, total_pages

    @app_commands.command(name="points", description="Check your points balance and history")
    async def points(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG/economy features are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        embed, page, total_pages = await self._build_points_embed(uid, interaction.user, page=0)
        view = PointsView(self, uid, page=page, total_pages=total_pages)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class RedeemView(discord.ui.View):
    def __init__(self, bot, user_id: int, reward: dict, *, cog: Rewards | None = None):
        super().__init__(timeout=30)
        self.bot = bot
        self.user_id = user_id
        self.reward = reward
        self.cog = cog
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This redemption belongs to another user.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="Timed out.", embed=None, view=None)
            except Exception:
                pass

    @discord.ui.button(label="Yes, redeem!", style=discord.ButtonStyle.success, emoji="🎁")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        ok = (await self.bot.db_worker.run(lambda: self.bot.db.redeem_reward(self.user_id, self.reward["id"])))
        if not ok:
            await interaction.response.edit_message(
                content="❌ Redemption failed — check your balance.", embed=None, view=None
            )
            self.stop()
            return

        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(self.user_id)))
        rewards = (await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(self.user_id)))
        embed = discord.Embed(
            title="🎉 Enjoy your reward!",
            description=f"**{self.reward['name']}** redeemed!",
            color=COLOR_SUCCESS
        )
        embed.add_field(name="Spent", value=f"💎 {self.reward['cost']}", inline=True)
        embed.add_field(name="Remaining", value=f"💎 {user['points']}", inline=True)
        rewards_cog = self.cog or self.bot.cogs.get("Rewards")
        shop_view = RewardShopView(rewards_cog, self.user_id, rewards, user["points"]) if rewards_cog else None
        await interaction.response.edit_message(embed=embed, view=shop_view)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        rewards_cog = self.cog or self.bot.cogs.get("Rewards")
        if rewards_cog:
            rewards = (await self.bot.db_worker.run(lambda: self.bot.db.get_rewards(self.user_id)))
            user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(self.user_id)))
            pts = user["points"] if user else 0
            shop_view = RewardShopView(rewards_cog, self.user_id, rewards, pts)
            await interaction.response.edit_message(content="Cancelled.", embed=None, view=shop_view)
        else:
            await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)
        self.stop()


class AddRewardModal(discord.ui.Modal, title="Add a Personal Reward"):
    def __init__(self, cog: Rewards, user_id: int):
        super().__init__()
        self.cog = cog
        self.user_id = user_id
        self.name_input = discord.ui.TextInput(
            label="Reward Name",
            placeholder="e.g. 30 min gaming, snack break, episode of a show",
            max_length=100,
            required=True,
        )
        self.cost_input = discord.ui.TextInput(
            label="Cost in Points (1–100000)",
            placeholder="e.g. 50",
            max_length=7,
            required=True,
        )
        self.desc_input = discord.ui.TextInput(
            label="Description (optional)",
            style=discord.TextStyle.paragraph,
            max_length=300,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.cost_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This form belongs to another user.", ephemeral=True)
            return
        try:
            cost = int((self.cost_input.value or "").strip())
        except ValueError:
            await interaction.response.send_message("❌ Cost must be a whole number between 1 and 100,000.", ephemeral=True)
            return
        if not 1 <= cost <= 100000:
            await interaction.response.send_message("❌ Cost must be between 1 and 100,000.", ephemeral=True)
            return
        name = (self.name_input.value or "").strip()
        desc = (self.desc_input.value or "").strip()
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.ensure_user(self.user_id, str(interaction.user)))
        rid = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.add_reward(self.user_id, name, desc, cost)
        )
        rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
        user = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
        embed = discord.Embed(title="🏪 Reward Added!", color=COLOR_GOLD)
        embed.add_field(name="Reward", value=name, inline=True)
        embed.add_field(name="Cost", value=f"💎 {cost}", inline=True)
        if desc:
            embed.add_field(name="Description", value=desc, inline=False)
        embed.set_footer(text=f"Reward #{rid} • Redeem with /reward redeem {rid}")
        view = RewardShopView(self.cog, self.user_id, rewards, user["points"] if user else 0)
        if getattr(interaction, "message", None) is not None:
            await interaction.response.edit_message(content=None, embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class EditRewardModal(discord.ui.Modal):
    def __init__(self, cog: Rewards, reward: dict):
        super().__init__(title=f"Edit Reward #{reward['id']}")
        self.cog = cog
        self.reward_id = reward["id"]
        self.user_id = reward["user_id"]
        self.name_input = discord.ui.TextInput(
            label="Reward Name",
            default=(reward.get("name") or "")[:100],
            max_length=100,
            required=True,
        )
        self.cost_input = discord.ui.TextInput(
            label="Cost in Points (1–100000, or 'delete')",
            default=str(reward.get("cost") or 50),
            max_length=10,
            required=True,
        )
        self.desc_input = discord.ui.TextInput(
            label="Description (optional)",
            default=(reward.get("description") or "")[:300],
            style=discord.TextStyle.paragraph,
            max_length=300,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.cost_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This form belongs to another user.", ephemeral=True)
            return
        raw_cost = (self.cost_input.value or "").strip()
        if raw_cost.lower() == "delete":
            deleted = await self.cog.bot.db_worker.run(
                lambda: self.cog.bot.db.delete_reward(self.reward_id, self.user_id)
            )
            if not deleted:
                await interaction.response.send_message("❌ Reward not found or could not be deleted.", ephemeral=True)
                return
            rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
            user = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
            pts = user["points"] if user else 0
            view = RewardShopView(self.cog, self.user_id, rewards, pts)
            embed = self.cog._build_reward_list_embed(rewards, pts) if rewards else None
            if getattr(interaction, "message", None) is not None:
                await interaction.response.edit_message(
                    content=f"🗑️ Reward `#{self.reward_id}` deleted.",
                    embed=embed,
                    view=view,
                )
            else:
                await interaction.response.send_message(
                    f"🗑️ Reward `#{self.reward_id}` deleted.",
                    embed=embed,
                    view=view,
                    ephemeral=True,
                )
            return
        try:
            cost = int(raw_cost)
        except ValueError:
            await interaction.response.send_message("❌ Cost must be a whole number between 1 and 100,000 (or `delete`).", ephemeral=True)
            return
        if not 1 <= cost <= 100000:
            await interaction.response.send_message("❌ Cost must be between 1 and 100,000.", ephemeral=True)
            return
        updated = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.update_reward(
                self.reward_id,
                self.user_id,
                name=(self.name_input.value or "").strip(),
                cost=cost,
                description=(self.desc_input.value or "").strip(),
            )
        )
        if not updated:
            await interaction.response.send_message("❌ Reward not found or could not be updated.", ephemeral=True)
            return
        rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
        user = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
        embed = discord.Embed(title="✏️ Reward Updated!", color=COLOR_GOLD)
        embed.add_field(name="Reward", value=updated["name"], inline=True)
        embed.add_field(name="Cost", value=f"💎 {updated['cost']}", inline=True)
        if updated.get("description"):
            embed.add_field(name="Description", value=updated["description"], inline=False)
        embed.set_footer(text=f"Reward #{self.reward_id}")
        view = RewardShopView(self.cog, self.user_id, rewards, user["points"] if user else 0)
        if getattr(interaction, "message", None) is not None:
            await interaction.response.edit_message(content=None, embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class _QuickRedeemSelect(discord.ui.Select):
    def __init__(self, cog: Rewards, user_id: int, rewards: list[dict], points: int):
        self.cog = cog
        self.user_id = user_id
        options = []
        for r in rewards[:25]:
            can_afford = points >= r["cost"]
            options.append(
                discord.SelectOption(
                    label=f"#{r['id']} — {r['name']}"[:100],
                    value=str(r["id"]),
                    description=f"💎 {r['cost']} pts · {'Ready to redeem' if can_afford else f'Need {r['cost'] - points} more pts'}"[:100],
                    emoji="🎁" if can_afford else "🔒",
                )
            )
        super().__init__(
            placeholder="🎁 Select a reward to redeem…",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This shop belongs to another user.", ephemeral=True)
            return
        reward_id = int(self.values[0])
        await self.cog.reward_redeem.callback(self.cog, interaction, reward_id)


class _QuickEditRewardSelect(discord.ui.Select):
    def __init__(self, cog: Rewards, user_id: int, rewards: list[dict]):
        self.cog = cog
        self.user_id = user_id
        options = [
            discord.SelectOption(
                label=f"#{r['id']} — {r['name']}"[:100],
                value=str(r["id"]),
                description=f"💎 {r['cost']} pts · Edit name, cost, or type 'delete'"[:100],
                emoji="✏️",
            )
            for r in rewards[:25]
        ]
        super().__init__(
            placeholder="✏️ Select a reward to edit or delete…",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This shop belongs to another user.", ephemeral=True)
            return
        reward_id = int(self.values[0])
        rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
        target = next((r for r in rewards if r["id"] == reward_id), None)
        if not target:
            await interaction.response.send_message("❌ Reward not found.", ephemeral=True)
            return
        await interaction.response.send_modal(EditRewardModal(self.cog, target))


class RewardShopView(discord.ui.View):
    def __init__(self, cog: Rewards, user_id: int, rewards: list[dict], points: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        if rewards:
            self.add_item(_QuickRedeemSelect(cog, user_id, rewards, points))
            self.add_item(_QuickEditRewardSelect(cog, user_id, rewards))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This shop belongs to another user.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Reward", emoji="➕", style=discord.ButtonStyle.primary, row=2)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddRewardModal(self.cog, self.user_id))

    @discord.ui.button(label="History", emoji="📜", style=discord.ButtonStyle.secondary, row=2)
    async def history_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_reward_history_embed(self.user_id, page=0)
        view = RewardHistoryView(self.cog, self.user_id, page=page, total_pages=total_pages)
        if not embed:
            await interaction.response.edit_message(content="No redemptions yet!", embed=None, view=view)
            return
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=view,
        )

    @discord.ui.button(label="Points Ledger", emoji="💎", style=discord.ButtonStyle.secondary, row=2)
    async def points_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_points_embed(self.user_id, interaction.user, page=0)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=PointsView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=2)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
        user = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
        pts = user["points"] if user else 0
        new_view = RewardShopView(self.cog, self.user_id, rewards, pts)
        if not rewards:
            await interaction.response.edit_message(
                content=(
                    "🏪 Your shop is empty! Add rewards with `/reward add` or the button below.\n"
                    "Ideas: `30 min gaming`, `snack break`, `episode of a show`, `day off`"
                ),
                embed=None,
                view=new_view,
            )
            return
        embed = self.cog._build_reward_list_embed(rewards, pts)
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)


class RewardHistoryView(discord.ui.View):
    def __init__(self, cog: Rewards, user_id: int, *, page: int = 0, total_pages: int = 1):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.page = page
        self.total_pages = total_pages
        self.prev_btn.disabled = page <= 0
        self.next_btn.disabled = page >= total_pages - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This history belongs to another user.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Prev", emoji="◀️", style=discord.ButtonStyle.secondary, row=0)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_reward_history_embed(self.user_id, page=max(0, self.page - 1))
        if not embed:
            await interaction.response.edit_message(
                content="No redemptions yet!",
                embed=None,
                view=RewardHistoryView(self.cog, self.user_id, page=0, total_pages=1),
            )
            return
        await interaction.response.edit_message(
            embed=embed,
            view=RewardHistoryView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary, row=0)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_reward_history_embed(self.user_id, page=self.page + 1)
        if not embed:
            await interaction.response.edit_message(
                content="No redemptions yet!",
                embed=None,
                view=RewardHistoryView(self.cog, self.user_id, page=0, total_pages=1),
            )
            return
        await interaction.response.edit_message(
            embed=embed,
            view=RewardHistoryView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Open Shop", emoji="🏪", style=discord.ButtonStyle.primary, row=0)
    async def shop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
        user = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
        pts = user["points"] if user else 0
        view = RewardShopView(self.cog, self.user_id, rewards, pts)
        if not rewards:
            await interaction.response.edit_message(
                content=(
                    "🏪 Your shop is empty! Add rewards with `/reward add` or the button below.\n"
                    "Ideas: `30 min gaming`, `snack break`, `episode of a show`, `day off`"
                ),
                embed=None,
                view=view,
            )
            return
        embed = self.cog._build_reward_list_embed(rewards, pts)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Points Ledger", emoji="💎", style=discord.ButtonStyle.secondary, row=0)
    async def points_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_points_embed(self.user_id, interaction.user, page=0)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=PointsView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_reward_history_embed(self.user_id, page=self.page)
        if not embed:
            await interaction.response.edit_message(
                content="No redemptions yet!",
                embed=None,
                view=RewardHistoryView(self.cog, self.user_id, page=0, total_pages=1),
            )
            return
        await interaction.response.edit_message(
            embed=embed,
            view=RewardHistoryView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )


class PointsView(discord.ui.View):
    def __init__(self, cog: Rewards, user_id: int, *, page: int = 0, total_pages: int = 1):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.page = page
        self.total_pages = total_pages
        self.prev_btn.disabled = page <= 0
        self.next_btn.disabled = page >= total_pages - 1
        if getattr(cog.bot, "is_lite_user", lambda _uid: False)(user_id):
            self.remove_item(self.convert_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This view belongs to another user.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Prev", emoji="◀️", style=discord.ButtonStyle.secondary, row=0)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_points_embed(
            self.user_id, interaction.user, page=max(0, self.page - 1)
        )
        await interaction.response.edit_message(
            embed=embed,
            view=PointsView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Next", emoji="▶️", style=discord.ButtonStyle.secondary, row=0)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_points_embed(
            self.user_id, interaction.user, page=self.page + 1
        )
        await interaction.response.edit_message(
            embed=embed,
            view=PointsView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )

    @discord.ui.button(label="Convert 1 Coin", emoji="🪙", style=discord.ButtonStyle.primary, row=0)
    async def convert_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if getattr(self.cog.bot, "is_lite_user", lambda _uid: False)(self.user_id):
            await interaction.response.send_message("Lite mode: RPG/economy features are disabled for your account.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.cog.bot.user_locks[self.user_id]:
            result = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.convert_points(self.user_id))
            if not result or "error" in result:
                err = (result or {}).get("error")
                if err == "daily_limit":
                    limit = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_convert_limit(self.user_id))
                    await interaction.followup.send(f"Daily conversion limit reached ({limit}/day).", ephemeral=True)
                elif err == "insufficient_points":
                    cost = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_convert_cost(self.user_id))
                    await interaction.followup.send(f"Not enough points (**{cost:,}** pts needed).", ephemeral=True)
                else:
                    await interaction.followup.send("Could not convert points right now.", ephemeral=True)
                return
            badge_cog = self.cog.bot.cogs.get("Badges")
            if badge_cog:
                await badge_cog.check_economy_badges(self.user_id)
        embed, page, total_pages = await self.cog._build_points_embed(self.user_id, interaction.user, page=0)
        await interaction.edit_original_response(
            embed=embed,
            view=PointsView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )
        await interaction.followup.send(f"🪙 Converted **{result['cost']:,}** pts into **1 Boss Coin**!", ephemeral=True)

    @discord.ui.button(label="Personal Shop", emoji="🏪", style=discord.ButtonStyle.secondary, row=0)
    async def shop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        rewards = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_rewards(self.user_id))
        user = await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_user(self.user_id))
        pts = user["points"] if user else 0
        view = RewardShopView(self.cog, self.user_id, rewards, pts)
        if not rewards:
            await interaction.response.edit_message(
                content=(
                    "🏪 Your shop is empty! Add rewards with `/reward add` or the button below.\n"
                    "Ideas: `30 min gaming`, `snack break`, `episode of a show`, `day off`"
                ),
                embed=None,
                view=view,
            )
            return
        embed = self.cog._build_reward_list_embed(rewards, pts)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, page, total_pages = await self.cog._build_points_embed(self.user_id, interaction.user, page=self.page)
        await interaction.response.edit_message(
            embed=embed,
            view=PointsView(self.cog, self.user_id, page=page, total_pages=total_pages),
        )


async def setup(bot):
    await bot.add_cog(Rewards(bot))
