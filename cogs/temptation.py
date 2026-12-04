# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

"""Temptation bundling — pair a treat with study/Pomodoro (contingent access)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from constants import COLOR_MUTED, COLOR_WARNING
from temptation_bundle import (
    RULE_POMO_BREAK,
    RULE_POMO_WORK,
    RULE_STUDY_MIN,
    ALL_RULES,
    bundle_config,
    rule_display,
)

if TYPE_CHECKING:
    from bot import StudyBot

log = logging.getLogger(__name__)

_RULE_ALIASES = {
    "pomo_work": RULE_POMO_WORK,
    "pomo_work_complete": RULE_POMO_WORK,
    "work": RULE_POMO_WORK,
    "pomo_break": RULE_POMO_BREAK,
    "pomo_break_only": RULE_POMO_BREAK,
    "break": RULE_POMO_BREAK,
    "study_min": RULE_STUDY_MIN,
    "study_minutes": RULE_STUDY_MIN,
    "study": RULE_STUDY_MIN,
}


def _resolve_rule(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    if val in ALL_RULES:
        return val
    return _RULE_ALIASES.get(val, RULE_POMO_WORK)


class Temptation(commands.Cog):
    """Configure treat links tied to study completion."""

    def __init__(self, bot: StudyBot):
        self.bot = bot

    async def _build_bundle_embed(self, uid: int) -> tuple[discord.Embed, dict | None]:
        c = await self.bot.db_worker.run(lambda: bundle_config(self.bot.db, uid))
        dm_on = await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(uid, "temptation_bundle"))
        dm_status = "✅ Enabled" if dm_on else "⚠️ Disabled in `/settings` (enable to receive treat DMs!)"
        if not c:
            embed = discord.Embed(
                title="🎁 Temptation Bundling — Inactive",
                description=(
                    "No active bundle. Pair a **specific** treat (e.g. one YouTube video, 15m podcast) "
                    "with **when** you earn it so the bot DMs you the treat only after work."
                ),
                color=COLOR_MUTED,
            )
            embed.add_field(name="🔔 Bundle DMs", value=dm_status, inline=False)
            return embed, None

        embed = discord.Embed(
            title="🎁 Temptation Bundling — Active",
            description="_Keep the treat off-screen until the DM arrives — that's the point._",
            color=COLOR_WARNING,
        )
        embed.add_field(name="🎁 Treat", value=f"**{c['label']}**", inline=False)
        embed.add_field(name="⏱️ Trigger Rule", value=rule_display(c["rule"]), inline=True)
        if c["rule"] == RULE_STUDY_MIN:
            embed.add_field(name="📏 Min Focus", value=f"**{c['study_mins']}m**", inline=True)
        embed.add_field(name="🔔 Bundle DMs", value=dm_status, inline=True)
        if c.get("url"):
            embed.add_field(name="🔗 Treat Link", value=c["url"][:1024], inline=False)
        return embed, c

    bundle = app_commands.Group(name="bundle", description="Temptation bundling — treat after work, not during")

    @bundle.command(name="set", description="Enable bundle: label + when you earn the DM")
    @app_commands.describe(
        label="What you're earning (e.g. 'one YouTube video')",
        rule="When the bot DMs you the treat",
        study_minutes="For 'study minutes' rule: minimum focused minutes before /study stop",
        url="Optional link (playlist, bookmark, etc.)",
    )
    @app_commands.choices(
        rule=[
            app_commands.Choice(name="After each Pomodoro work block", value=RULE_POMO_WORK),
            app_commands.Choice(name="When a Pomodoro break starts", value=RULE_POMO_BREAK),
            app_commands.Choice(name="When /study stop (enough focus minutes)", value=RULE_STUDY_MIN),
        ]
    )
    async def bundle_set(
        self,
        interaction: discord.Interaction,
        label: str,
        rule: str,
        study_minutes: app_commands.Range[int, 5, 480] = 25,
        url: str | None = None,
    ):
        uid = interaction.user.id
        norm_rule = _resolve_rule(rule)
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_enabled", "1")))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_label", label.strip()[:500])))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_rule", norm_rule)))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_study_minutes", str(int(study_minutes)))))
        if url and url.strip():
            (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_url", url.strip()[:500])))
        else:
            (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_url", "")))
        embed, c = await self._build_bundle_embed(uid)
        view = BundleStatusView(self, uid, has_bundle=True, current_rule=c["rule"] if c else norm_rule)
        await interaction.response.send_message(
            f"✅ **Bundle on.** Treat: **{label.strip()[:200]}**\n"
            f"**When:** {rule_display(norm_rule)}\n"
            "_Keep the treat off-screen until the DM — that's the point._",
            embed=embed,
            view=view,
            ephemeral=True,
        )

    @bundle.command(name="clear", description="Disable temptation bundling")
    async def bundle_clear(self, interaction: discord.Interaction):
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(uid, "temptation_bundle_enabled", "0")))
        embed, _ = await self._build_bundle_embed(uid)
        view = BundleStatusView(self, uid, has_bundle=False, current_rule=None)
        await interaction.response.send_message("Bundle cleared.", embed=embed, view=view, ephemeral=True)

    @bundle.command(name="status", description="Show your bundle settings")
    async def bundle_status(self, interaction: discord.Interaction):
        uid = interaction.user.id
        embed, c = await self._build_bundle_embed(uid)
        view = BundleStatusView(self, uid, has_bundle=bool(c), current_rule=c["rule"] if c else None)
        if not c:
            await interaction.response.send_message(
                "No active bundle. Use `/bundle set` or the button below — pair a **specific** treat with **when** you earn it.",
                embed=embed,
                view=view,
                ephemeral=True,
            )
            return
        url_part = f"\n**Link:** {c['url']}" if c.get("url") else ""
        extra = ""
        if c["rule"] == RULE_STUDY_MIN:
            extra = f"\n**Min minutes:** {c['study_mins']}"
        await interaction.response.send_message(
            f"**Treat:** {c['label']}\n**When:** {rule_display(c['rule'])}{extra}{url_part}",
            embed=embed,
            view=view,
            ephemeral=True,
        )

    async def _enqueue_bundle_dm(
        self,
        user_id: int,
        *,
        dedupe_key: str,
        title: str,
        body: str,
        url: str | None = None,
    ) -> None:
        if not (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "temptation_bundle"))):
            return
        embed: dict = {"title": title, "description": body, "color": int(0xF1C40F)}
        if url:
            embed["fields"] = [{"name": "Link", "value": url[:1024], "inline": False}]
        (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
            target_type="user",
            target_id=int(user_id),
            kind="temptation_bundle",
            dedupe_key=dedupe_key,
            settings_key="temptation_bundle",
            embed=embed,
        )))

    async def on_pomodoro_work_complete(self, user_id: int, *, work_segment_key: str) -> None:
        c = await self.bot.db_worker.run(lambda: bundle_config(self.bot.db, user_id))
        if not c or c["rule"] != RULE_POMO_WORK:
            return
        lab = c["label"]
        u = c.get("url") or ""
        (await self._enqueue_bundle_dm(
            user_id,
            dedupe_key=f"temptation_bundle:{user_id}:pomo_work:{work_segment_key}",
            title="🎁 Work block done — treat earned",
            body=(
                f"**{lab}**\n_Open this only now — keep it closed during the next focus block._"
            ),
            url=u or None,
        ))

    async def on_pomodoro_break_started(
        self, user_id: int, break_minutes: int, *, break_segment_key: str
    ) -> None:
        c = await self.bot.db_worker.run(lambda: bundle_config(self.bot.db, user_id))
        if not c or c["rule"] != RULE_POMO_BREAK:
            return
        lab = c["label"]
        u = c.get("url") or ""
        (await self._enqueue_bundle_dm(
            user_id,
            dedupe_key=f"temptation_bundle:{user_id}:pomo_break:{break_segment_key}",
            title="☕ Break started — treat window",
            body=(
                f"**{lab}**\n_This break is ~{break_minutes} min — enjoy the treat **only** during the break, "
                "then close it._"
            ),
            url=u or None,
        ))

    async def on_study_session_end(self, user_id: int, duration_minutes: int, *, session_id: int) -> None:
        c = await self.bot.db_worker.run(lambda: bundle_config(self.bot.db, user_id))
        need = int(c.get("study_mins", 25)) if c else 0
        if not c or c["rule"] != RULE_STUDY_MIN:
            return
        if duration_minutes < need:
            return
        if session_id <= 0:
            return
        lab = c["label"]
        u = c.get("url") or ""
        (await self._enqueue_bundle_dm(
            user_id,
            dedupe_key=f"temptation_bundle:{user_id}:study_end:{session_id}",
            title="🎁 Study session complete — treat earned",
            body=(
                f"**{lab}**\n_You hit **{duration_minutes}** min focused (≥{need}). Enjoy mindfully._"
            ),
            url=u or None,
        ))


class BundleEditModal(discord.ui.Modal, title="Configure Temptation Bundle"):
    def __init__(self, cog: Temptation, user_id: int, current: dict | None = None):
        super().__init__()
        self.cog = cog
        self.user_id = user_id
        current = current or {}
        self.label_input = discord.ui.TextInput(
            label="Treat Label",
            default=(current.get("label") or "")[:200],
            placeholder="e.g. One YouTube video, 15m podcast",
            max_length=200,
            required=True,
        )
        self.rule_input = discord.ui.TextInput(
            label="Rule (pomo_work, pomo_break, or study_min)",
            default=(current.get("rule") or RULE_POMO_WORK),
            placeholder="pomo_work | pomo_break | study_min",
            max_length=30,
            required=True,
        )
        self.mins_input = discord.ui.TextInput(
            label="Min Study Minutes (for study_min rule)",
            default=str(current.get("study_mins") or 25),
            max_length=4,
            required=False,
        )
        self.url_input = discord.ui.TextInput(
            label="Optional Link (URL)",
            default=(current.get("url") or "")[:300],
            max_length=300,
            required=False,
        )
        self.add_item(self.label_input)
        self.add_item(self.rule_input)
        self.add_item(self.mins_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This form belongs to another user.", ephemeral=True)
            return
        rule = _resolve_rule(self.rule_input.value)
        try:
            study_mins = max(5, min(int((self.mins_input.value or "25").strip()), 480))
        except ValueError:
            study_mins = 25
        label = (self.label_input.value or "").strip()[:200]
        url = (self.url_input.value or "").strip()[:500]
        uid = self.user_id
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.set_setting(uid, "temptation_bundle_enabled", "1") if hasattr(self.cog.bot, "set_setting") else self.cog.bot.db.set_setting(uid, "temptation_bundle_enabled", "1"))
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_setting(uid, "temptation_bundle_label", label))
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_setting(uid, "temptation_bundle_rule", rule))
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_setting(uid, "temptation_bundle_study_minutes", str(study_mins)))
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_setting(uid, "temptation_bundle_url", url))
        embed, c = await self.cog._build_bundle_embed(uid)
        view = BundleStatusView(self.cog, uid, has_bundle=True, current_rule=c["rule"] if c else rule)
        msg = f"✅ **Bundle on.** Treat: **{label}**\n**When:** {rule_display(rule)}"
        if getattr(interaction, "message", None) is not None:
            await interaction.response.edit_message(content=msg, embed=embed, view=view)
        else:
            await interaction.response.send_message(
                msg,
                embed=embed,
                view=view,
                ephemeral=True,
            )


class BundleStatusView(discord.ui.View):
    def __init__(self, cog: Temptation, user_id: int, *, has_bundle: bool, current_rule: str | None = None):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self._sync_state(has_bundle, current_rule)

    def _sync_state(self, has_bundle: bool, current_rule: str | None) -> None:
        self.clear_btn.disabled = not has_bundle
        for btn, rule_val in (
            (self.rule_pomo_work_btn, RULE_POMO_WORK),
            (self.rule_pomo_break_btn, RULE_POMO_BREAK),
            (self.rule_study_min_btn, RULE_STUDY_MIN),
        ):
            btn.disabled = not has_bundle
            btn.style = (
                discord.ButtonStyle.success
                if (has_bundle and current_rule == rule_val)
                else discord.ButtonStyle.secondary
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This bundle belongs to another user.", ephemeral=True)
            return False
        return True

    async def _switch_rule(self, interaction: discord.Interaction, new_rule: str) -> None:
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.set_setting(self.user_id, "temptation_bundle_rule", new_rule)
        )
        embed, c = await self.cog._build_bundle_embed(self.user_id)
        self._sync_state(bool(c), c["rule"] if c else None)
        await interaction.response.edit_message(
            content=f"✅ Switched trigger rule to **{rule_display(new_rule)}**.",
            embed=embed,
            view=self,
        )

    @discord.ui.button(label="Configure Bundle", emoji="✏️", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur = await self.cog.bot.db_worker.run(lambda: bundle_config(self.cog.bot.db, self.user_id))
        await interaction.response.send_modal(BundleEditModal(self.cog, self.user_id, cur))

    @discord.ui.button(label="Clear Bundle", emoji="🗑️", style=discord.ButtonStyle.danger, row=0)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.set_setting(self.user_id, "temptation_bundle_enabled", "0")
        )
        embed, _ = await self.cog._build_bundle_embed(self.user_id)
        self._sync_state(False, None)
        await interaction.response.edit_message(content="🔕 Bundle cleared.", embed=embed, view=self)

    @discord.ui.button(label="Toggle DM", emoji="🔔", style=discord.ButtonStyle.secondary, row=0)
    async def toggle_dm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur_dm = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.get_dm_enabled(self.user_id, "temptation_bundle")
        )
        new_dm = not cur_dm
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.set_dm_enabled(self.user_id, "temptation_bundle", new_dm)
        )
        embed, c = await self.cog._build_bundle_embed(self.user_id)
        self._sync_state(bool(c), c["rule"] if c else None)
        status = "✅ Treat DMs **enabled**." if new_dm else "🔕 Treat DMs **disabled**."
        await interaction.response.edit_message(content=status, embed=embed, view=self)

    @discord.ui.button(label="Pomo Work", emoji="🍅", style=discord.ButtonStyle.secondary, row=1)
    async def rule_pomo_work_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch_rule(interaction, RULE_POMO_WORK)

    @discord.ui.button(label="Pomo Break", emoji="☕", style=discord.ButtonStyle.secondary, row=1)
    async def rule_pomo_break_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch_rule(interaction, RULE_POMO_BREAK)

    @discord.ui.button(label="Study Mins", emoji="⏱️", style=discord.ButtonStyle.secondary, row=1)
    async def rule_study_min_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._switch_rule(interaction, RULE_STUDY_MIN)


async def setup(bot: StudyBot):
    await bot.add_cog(Temptation(bot))
