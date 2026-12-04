# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime, timezone, timedelta
from typing import Optional
from typing import Literal
import asyncio
import time
import random
import logging

from constants import (
    EST, MOTIVATIONAL_QUOTES, STAR_LABELS, LUCKY_LOOT_TABLE,
    LUCKY_LOOT_MIN_MINUTES, LITE_USER_IDS,
    COLOR_PRIMARY, COLOR_SUCCESS, COLOR_WARNING, COLOR_ERROR, COLOR_GOLD,
    USER_NAV_FOOTER,
)
from utils import fmt_date_us_from_iso, fmt_mins, fmt_secs, fmt_weekday_datetime_us_est, parse_stored
from temptation_bundle import bundle_live_line_for_study_session
from services.rewards_engine import calc_xp_bonus_breakdown
from views.persistent import bind_buttons

log = logging.getLogger("StudyBot.Study")


class SessionNoteModal(discord.ui.Modal, title="Session note"):
    text = discord.ui.TextInput(
        label="Note",
        style=discord.TextStyle.paragraph,
        placeholder="What did you cover?",
        max_length=900,
        required=True,
    )

    def __init__(self, cog: "Study", user_id: int, session_id: int):
        super().__init__()
        self.cog = cog
        self.user_id = user_id
        self.session_id = session_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This note is for the session owner only.", ephemeral=True)
            return
        if not await self.cog.bot.tree.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        session = await self.cog.bot.db_worker.run(self.cog.bot.db.get_active_session, self.user_id)
        if not session or session["id"] != self.session_id:
            await interaction.followup.send("This session has ended. Open /study status.", ephemeral=True)
            return
        if not (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.add_session_note(self.user_id, self.text.value, expected_session_id=self.session_id))):
            await interaction.followup.send("❌ No active session.", ephemeral=True)
            return
        session = (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_active_session(self.user_id)))
        if session:
            await self.cog._edit_live_session_message(self.user_id, session=session)
        await interaction.followup.send("📝 Note saved.", ephemeral=True)
        quest_cog = self.cog.bot.cogs.get("Quests")
        if quest_cog:
            await quest_cog.track_quest(self.user_id, "session_note")


class StopSessionModal(discord.ui.Modal, title="Stop session (optional note)"):
    text = discord.ui.TextInput(
        label="Note (optional)",
        style=discord.TextStyle.paragraph,
        placeholder="What did you cover?",
        max_length=900,
        required=False,
    )

    def __init__(self, cog: "Study", user_id: int, session_id: int):
        super().__init__()
        self.cog = cog
        self.user_id = user_id
        self.session_id = session_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This action is for the session owner only.", ephemeral=True)
            return
        if not await self.cog.bot.tree.interaction_check(interaction):
            return
        await self.cog._stop_session(interaction, notes=self.text.value or "", expected_session_id=self.session_id)


class SessionSwitchModal(discord.ui.Modal, title="Switch Subject / Topic"):
    subject = discord.ui.TextInput(
        label="New Subject",
        placeholder="e.g. Organic Chemistry, LeetCode, Anki",
        max_length=200,
        required=True,
    )
    tags = discord.ui.TextInput(
        label="Tags (optional, comma-separated)",
        placeholder="e.g. exam-prep, flashcards",
        max_length=200,
        required=False,
    )

    def __init__(self, cog: "Study", user_id: int, session_id: int):
        super().__init__()
        self.cog = cog
        self.user_id = user_id
        self.session_id = session_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This action is for the session owner only.", ephemeral=True)
            return
        if not await self.cog.bot.tree.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        new_subj = (self.subject.value or "").strip()[:200] or "General"
        new_tags = (self.tags.value or "").strip()
        async with self.cog.bot.user_locks[self.user_id]:
            session = await self.cog.bot.db_worker.run(self.cog.bot.db.get_active_session, self.user_id)
            if not session or session["id"] != self.session_id:
                await interaction.followup.send("This session has ended. Open /study status.", ephemeral=True)
                return
            if session.get("is_paused"):
                await interaction.followup.send("⏸️ You’re paused. Resume first, then switch subjects.", ephemeral=True)
                return
            ok = await self.cog.bot.db_worker.run(
                lambda: self.cog.bot.db.switch_active_session_segment(
                    self.user_id, subject=new_subj, tags=new_tags, expected_session_id=self.session_id
                )
            )
            if not ok:
                await interaction.followup.send("❌ Couldn’t switch subjects. Try again.", ephemeral=True)
                return
            session = await self.cog.bot.db_worker.run(self.cog.bot.db.get_active_session, self.user_id)
            if session:
                await self.cog._edit_live_session_message(self.user_id, session=session)
        await interaction.followup.send(f"🔀 Switched to **{new_subj}**.", ephemeral=True)


class SessionExtendModal(discord.ui.Modal, title="Extend Session Target"):
    minutes = discord.ui.TextInput(
        label="Extra Minutes (5–480)",
        placeholder="e.g. 30",
        max_length=4,
        required=True,
    )

    def __init__(self, cog: "Study", user_id: int, session_id: int):
        super().__init__()
        self.cog = cog
        self.user_id = user_id
        self.session_id = session_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This action is for the session owner only.", ephemeral=True)
            return
        if not await self.cog.bot.tree.interaction_check(interaction):
            return
        raw = (self.minutes.value or "").strip()
        try:
            extra = int(raw)
        except ValueError:
            await interaction.response.send_message("❌ Please enter a whole number between 5 and 480.", ephemeral=True)
            return
        if extra < 5 or extra > 480:
            await interaction.response.send_message("❌ Extra minutes must be between 5 and 480.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.cog.bot.user_locks[self.user_id]:
            new_target = await self.cog.bot.db_worker.run(
                lambda: self.cog.bot.db.extend_session_target(
                    self.user_id, extra, expected_session_id=self.session_id
                )
            )
            if new_target is None:
                await interaction.followup.send("This session has ended. Open /study status.", ephemeral=True)
                return
            if new_target >= 10:
                self.cog._ensure_motivation_task(self.user_id)
            session = await self.cog.bot.db_worker.run(self.cog.bot.db.get_active_session, self.user_id)
            if session:
                await self.cog._edit_live_session_message(self.user_id, session=session)
        await interaction.followup.send(f"⏱️ Target extended! New target: **{fmt_mins(new_target)}**", ephemeral=True)


class StudySessionControlsView(discord.ui.View):
    """On the live session card: pause / resume / note / refresh / switch / extend / stop (slash still works)."""

    def __init__(self, cog: "Study", user_id: int, session_id: int, *, is_paused: bool | None = None):
        super().__init__(timeout=None)
        self.cog = cog
        self.user_id = user_id
        self.session_id = session_id
        self.sync_state(is_paused)
        bind_buttons(self, f"sb:study:{user_id}:{session_id}")

    def sync_state(self, is_paused: bool | None) -> None:
        if is_paused is None:
            return
        paused = bool(is_paused)
        self.pause_btn.disabled = paused
        self.resume_btn.disabled = not paused
        self.switch_btn.disabled = paused

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "These controls are only for the person in this study session.", ephemeral=True
            )
            return False
        if not await self.cog.bot.tree.interaction_check(interaction):
            return False
        session = await self.cog.bot.db_worker.run(self.cog.bot.db.get_active_session, self.user_id)
        if not session or session["id"] != self.session_id:
            await interaction.response.send_message("This session has ended. Open /study status for current controls.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pause", style=discord.ButtonStyle.primary, emoji="⏸️", row=0)
    async def pause_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._set_paused(interaction, True, expected_session_id=self.session_id)

    @discord.ui.button(label="Resume", style=discord.ButtonStyle.success, emoji="▶️", row=0)
    async def resume_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._set_paused(interaction, False, expected_session_id=self.session_id)

    @discord.ui.button(label="Note", style=discord.ButtonStyle.secondary, emoji="📝", row=0)
    async def note_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SessionNoteModal(self.cog, self.user_id, self.session_id))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄", row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_active_session(self.user_id)))
        if not session:
            await interaction.response.send_message("❌ No active session.", ephemeral=True)
            return
        view = StudySessionControlsView(self.cog, self.user_id, self.session_id, is_paused=bool(session.get("is_paused")))
        if interaction.message.flags.ephemeral:
            view.timeout = 900
        await interaction.response.edit_message(embed=await self.cog.bot.db_worker.run(self.cog._build_live_embed, session), view=view)

    @discord.ui.button(label="Switch Topic", style=discord.ButtonStyle.secondary, emoji="🔀", row=1)
    async def switch_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SessionSwitchModal(self.cog, self.user_id, self.session_id))

    @discord.ui.button(label="+Target", style=discord.ButtonStyle.secondary, emoji="⏱️", row=1)
    async def extend_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SessionExtendModal(self.cog, self.user_id, self.session_id))

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, emoji="⏹️", row=1)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.get_active_session(self.user_id)))
        if not session:
            await interaction.response.send_message("❌ No active session.", ephemeral=True)
            return
        await interaction.response.send_modal(StopSessionModal(self.cog, self.user_id, self.session_id))


def get_elapsed_and_paused(session: dict) -> tuple[int, int]:
    started = parse_stored(session["started_at"])
    total_paused = session.get("total_paused_seconds") or 0
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    if session.get("is_paused") and session.get("paused_at"):
        paused_at = parse_stored(session["paused_at"])
        elapsed_wall = int((paused_at - started).total_seconds())
    else:
        elapsed_wall = int((now_naive - started).total_seconds())
    return max(elapsed_wall - total_paused, 0), total_paused


def build_session_embed(
    session: dict,
    live: bool = True,
    bundle_line: str | None = None,
    buff_line: str | None = None,
) -> discord.Embed:
    active_secs, total_paused = get_elapsed_and_paused(session)
    elapsed_mins = active_secs // 60
    is_paused = bool(session.get("is_paused"))
    subject = session.get("subject") or "General"

    color = 0xFEE75C if is_paused else 0x5865F2
    status_icon = "⏸️" if is_paused else "🟢"
    embed = discord.Embed(title=f"{status_icon} {'Paused' if is_paused else 'Studying'} — {subject}", color=color)
    embed.add_field(name="⏱️ Active Time", value=fmt_mins(elapsed_mins), inline=True)
    raw_tags = (session.get("tags") or "").strip()
    if raw_tags:
        tag_pills = " ".join(f"`#{t.strip()}`" for t in raw_tags.split(",") if t.strip())
        if tag_pills:
            embed.add_field(name="🏷️ Tags", value=tag_pills[:1024], inline=True)

    target = session.get("target_minutes")
    if target:
        remaining_mins = max(target - elapsed_mins, 0)
        pct = min(int(elapsed_mins / target * 100), 100)
        filled = pct // 5
        bar = "█" * filled + "░" * (20 - filled)
        embed.add_field(
            name=f"🎯 Target — {pct}%",
            value=f"`{bar}`\n{fmt_mins(elapsed_mins)} / {fmt_mins(target)} — {fmt_mins(remaining_mins)} left",
            inline=False
        )

    if not is_paused and live:
        started_unix = int(parse_stored(session["started_at"]).replace(tzinfo=timezone.utc).timestamp())
        pomo_unix = started_unix + total_paused + 25 * 60
        deep_unix = started_unix + total_paused + 60 * 60
        mara_unix = started_unix + total_paused + 120 * 60
        now_unix = int(time.time())
        bonuses = []
        if now_unix < pomo_unix:
            bonuses.append(f"🍅 Pomodoro +25 XP: <t:{pomo_unix}:R>")
        elif now_unix < deep_unix:
            bonuses.append(f"✅ Pomodoro done!\n🧠 Deep Work +50 XP: <t:{deep_unix}:R>")
        elif now_unix < mara_unix:
            bonuses.append(f"✅ Pomodoro + Deep Work!\n🏃 Marathon +100 XP: <t:{mara_unix}:R>")
        else:
            bonuses.append("🏆 All bonuses unlocked!")
        embed.add_field(name="⚡ XP Bonuses", value="\n".join(bonuses), inline=False)
    elif is_paused and session.get("paused_at"):
        paused_unix = int(parse_stored(session["paused_at"]).replace(tzinfo=timezone.utc).timestamp())
        embed.add_field(name="⏸️ Paused", value=f"Paused <t:{paused_unix}:R>", inline=False)

    if session.get("notes"):
        lines = session["notes"].split("\n")
        preview = "\n".join(lines[:3]) + (f"\n_+{len(lines)-3} more_" if len(lines) > 3 else "")
        embed.add_field(name="📝 Notes", value=preview[:1024], inline=False)

    if bundle_line:
        embed.add_field(name="🎁 Treat bundle", value=bundle_line[:1024], inline=False)

    if buff_line:
        embed.add_field(name="🧪 XP Buffs (now)", value=buff_line[:1024], inline=False)

    embed.set_footer(text=f"StudyBot • /study pause · /study switch · /study stop • {USER_NAV_FOOTER}")
    return embed


def _lucky_loot_probs_for_hour(hour_index: int) -> list[float]:
    """Base weights from LUCKY_LOOT_TABLE, shifted slightly toward better tiers on later hours (same session)."""
    base = [row[0] for row in LUCKY_LOOT_TABLE]
    depth = min(max(hour_index - 1, 0), 4)
    # Up to ~4.8% moved from points into potions/coin, spread by their relative weights.
    steal = 0.012 * depth
    rest = sum(base[1:])
    if rest <= 0 or steal <= 0:
        return base
    adj = base[:]
    adj[0] = max(adj[0] - steal, 0.01)
    for i in range(1, len(adj)):
        adj[i] = base[i] + steal * (base[i] / rest)
    s = sum(adj)
    return [p / s for p in adj]


def _draw_lucky_loot_item(hour_index: int = 1) -> dict:
    """Single weighted draw; hour_index 1..5 biases slightly better for longer continuous study."""
    probs = _lucky_loot_probs_for_hour(hour_index)
    roll = random.random()
    cumulative = 0.0
    for prob, (_, rarity, item, value_range) in zip(probs, LUCKY_LOOT_TABLE):
        cumulative += prob
        if roll <= cumulative:
            if item == "pts" and value_range:
                return {"rarity": rarity, "type": "pts", "value": random.randint(*value_range)}
            if item == "small_potion":
                return {"rarity": rarity, "type": "potion", "key": "small_potion"}
            if item == "large_potion":
                return {"rarity": rarity, "type": "potion", "key": "large_potion"}
            if item == "boss_coin":
                return {"rarity": rarity, "type": "coin", "value": 1}
            break
    return {"rarity": "common", "type": "pts", "value": random.randint(50, 150)}


def roll_lucky_loot(session_minutes: int) -> list[dict]:
    """One lucky loot drop per full hour studied (max 5). Requires at least LUCKY_LOOT_MIN_MINUTES."""
    if session_minutes < LUCKY_LOOT_MIN_MINUTES:
        return []
    hours = min(session_minutes // 60, 5)
    return [_draw_lucky_loot_item(hour_index=i + 1) for i in range(hours)]


def format_loot_summary(drops: list[dict]) -> str:
    """Short text for session summary embeds (rewards already granted in DB)."""
    if not drops:
        return ""
    parts = []
    for d in drops:
        r = d.get("rarity", "common")
        if d["type"] == "pts":
            parts.append(f"+{d['value']:,} pts ({r})")
        elif d["type"] == "potion":
            parts.append(f"{d['key'].replace('_', ' ')} ({r})")
        elif d["type"] == "coin":
            parts.append(f"+{d['value']} coin 🪙 ({r})")
    return " · ".join(parts)


class Study(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.live_tasks: dict[int, asyncio.Task] = {}
        self.motivation_tasks: dict[int, asyncio.Task] = {}
        self.inactivity_tasks: dict[int, asyncio.Task] = {}
        self._session_panel_views: dict[int, StudySessionControlsView] = {}
        self._private_panels: dict[int, tuple[object, datetime]] = {}

    def _session_bundle_line(self, session: dict) -> str | None:
        uid = session.get("user_id")
        if uid is None:
            return None
        active_secs, _ = get_elapsed_and_paused(session)
        return bundle_live_line_for_study_session(self.bot.db, int(uid), active_secs // 60)

    def _session_buff_line(self, session: dict) -> str | None:
        uid = session.get("user_id")
        if uid is None:
            return None
        uid = int(uid)

        # Lite mode hides RPG/economy systems.
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(uid):
            return None

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        lines: list[str] = []

        potions = self.bot.db.get_active_potions(uid)
        if potions:
            cur = 1.0
            for p in potions:
                try:
                    expires = parse_stored(p["expires_at"])
                    if expires <= now:
                        continue
                    cur += max(float(p.get("multiplier", 1.0)) - 1.0, 0.0)
                except Exception:
                    continue
            cur = min(cur, 2.0)
            lines.append(f"**Potions:** up to **{round(cur, 2)}× XP** (cap 2.0×)")
            for p in potions[:4]:
                try:
                    expires = parse_stored(p["expires_at"])
                    remaining_m = max(int((expires - now).total_seconds() / 60), 0)
                    lines.append(f"• `{p['effect_type']}` **{p['multiplier']}×** · {fmt_mins(remaining_m)} left")
                except Exception:
                    continue
            lines.append("_Final potion bonus is overlap-weighted at session end._")

        # Bounty XP window (2.0×). (DB returns None if none active.)
        # Display gating: use the session's allowlist snapshot if present.
        # This avoids network calls in embed building and keeps DM/guild behavior consistent.
        am = session.get("allowed_member")
        if am is None:
            allowed_for_display = session.get("source_guild_id") is not None
        else:
            allowed_for_display = bool(int(am))

        if allowed_for_display:
            b = self.bot.db.get_active_bounty_xp_window(uid)
            if b:
                try:
                    buff_end = parse_stored(b.get("buff_expires_at") or "")
                    if buff_end > now:
                        buff_end_unix = int(buff_end.replace(tzinfo=timezone.utc).timestamp())
                        lines.append(f"**Bounty:** **2.0× XP** until <t:{buff_end_unix}:R>")
                except Exception:
                    pass

        return "\n".join(lines) if lines else None

    def cog_unload(self):
        for task in self.live_tasks.values(): task.cancel()
        for task in self.motivation_tasks.values(): task.cancel()
        for task in self.inactivity_tasks.values(): task.cancel()
        self._session_panel_views.clear()
        self._private_panels.clear()

    def _start_live_task(self, user_id: int):
        self._cancel_live_task(user_id)
        self.live_tasks[user_id] = asyncio.create_task(self._live_loop(user_id))

    def _cancel_live_task(self, user_id: int):
        if user_id in self.live_tasks:
            self.live_tasks[user_id].cancel()
            del self.live_tasks[user_id]

    async def _edit_live_session_message(self, user_id: int, *, session: dict | None = None) -> bool:
        """Use webhook editing for private cards and normal editing for durable DMs."""
        if session is None:
            session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(user_id)))
        if not session:
            return False
        ch_id, msg_id = session.get("live_channel_id"), session.get("live_message_id")
        if not ch_id or not msg_id:
            return False
        view = self._session_panel_views.get(user_id)
        if view is None or view.is_finished():
            view = StudySessionControlsView(self, user_id, session["id"], is_paused=bool(session.get("is_paused")))
            self._session_panel_views[user_id] = view
        else:
            view.sync_state(bool(session.get("is_paused")))
        try:
            if session.get("live_kind") != "dm":
                panel = self._private_panels.get(user_id)
                if not panel or datetime.now(timezone.utc) >= panel[1]:
                    return False
                msg = panel[0]
            else:
                ch = self.bot.get_channel(ch_id) or await self.bot.fetch_channel(ch_id)
                msg = ch.get_partial_message(msg_id)
            await msg.edit(
                embed=await self.bot.db_worker.run(self._build_live_embed, session),
                view=view,
            )
            return True
        except Exception as e:
            log.warning("Live message edit failed: %s", e)
            return False

    def _build_live_embed(self, session):
        return build_session_embed(session, bundle_line=self._session_bundle_line(session), buff_line=self._session_buff_line(session))

    async def _set_paused(self, interaction, paused, *, expected_session_id=None):
        await interaction.response.defer(ephemeral=True)
        uid = interaction.user.id
        async with self.bot.user_locks[uid]:
            session = await self.bot.db_worker.run(self.bot.db.get_active_session, uid)
            if not session or (expected_session_id is not None and session["id"] != expected_session_id):
                await interaction.followup.send("This session has ended. Open /study status.", ephemeral=True)
                return
            if bool(session.get("is_paused")) == paused:
                await interaction.followup.send("Already paused." if paused else "Already running.", ephemeral=True)
                return
            operation = self.bot.db.pause_session if paused else self.bot.db.resume_session
            await self.bot.db_worker.run(operation, uid, expected_session_id=session["id"])
            if paused:
                self._cancel_live_task(uid)
            else:
                self._start_live_task(uid)
                if (session.get("target_minutes") or 0) >= 10:
                    self._ensure_motivation_task(uid)
            session = await self.bot.db_worker.run(self.bot.db.get_active_session, uid)
            updated = await self._edit_live_session_message(uid, session=session)
        await interaction.followup.send(("Paused." if paused else "Resumed.") + (" Open /study status for a fresh private card." if not updated else ""), ephemeral=True)
        quests = self.bot.get_cog("Quests")
        if quests and not paused:
            await quests.track_quest(uid, "pause_resume")

    async def _publish_panel(self, interaction, session, *, delivery="private"):
        uid = interaction.user.id
        view = StudySessionControlsView(self, uid, session["id"], is_paused=bool(session.get("is_paused")))
        embed = await self.bot.db_worker.run(self._build_live_embed, session)
        if delivery == "dm":
            try:
                msg = await interaction.user.send(embed=embed, view=view)
            except discord.Forbidden:
                await interaction.followup.send("I couldn't send a DM. Enable DMs and try /study timer again; /study status still works privately.", ephemeral=True)
                return
            self._private_panels.pop(uid, None)
            await interaction.followup.send("Your lasting timer card is in your DMs. Its controls can recover after a restart.", ephemeral=True)
        else:
            embed.set_footer(text="Private controls refresh for 15 minutes. Reopen /study status anytime; /study timer creates a lasting DM timer.")
            msg = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
            self._private_panels[uid] = (msg, interaction.expires_at)
        self._session_panel_views[uid] = view
        await self.bot.db_worker.run(self.bot.db.set_session_live_message, session["id"], msg.channel.id, msg.id, kind="dm" if delivery == "dm" else "ephemeral")
        if not session.get("is_paused"):
            self._start_live_task(uid)

    async def _finish_panel(self, session, embed):
        uid = session["user_id"]
        panel = self._private_panels.pop(uid, None)
        try:
            if session.get("live_kind") == "dm" and session.get("live_channel_id") and session.get("live_message_id"):
                ch = self.bot.get_channel(session["live_channel_id"]) or await self.bot.fetch_channel(session["live_channel_id"])
                await ch.get_partial_message(session["live_message_id"]).edit(embed=embed, view=None)
            elif panel and datetime.now(timezone.utc) < panel[1]:
                await panel[0].edit(embed=embed, view=None)
        except discord.HTTPException:
            log.debug("Completed timer card unavailable", exc_info=True)

    async def _stop_session(self, interaction: discord.Interaction, *, notes: str = "", expected_session_id: int | None = None):
        """Shared stop handler for slash + button/modal stop."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        uid = interaction.user.id
        async with self.bot.user_locks[uid]:
            active = await self.bot.db_worker.run(self.bot.db.get_active_session, uid)
            if expected_session_id is not None and (not active or active["id"] != expected_session_id):
                await interaction.followup.send("This session has already ended. Your current session was left unchanged.", ephemeral=True)
                return
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
            session = (await self.bot.db_worker.run(lambda: self.bot.db.end_session(uid, notes)))
            if not session:
                await interaction.followup.send("❌ No active session.", ephemeral=True)
                return

            self._cancel_live_task(uid)
            self._cancel_motivation_task(uid)
            self._cancel_inactivity_monitor(uid)
            self._session_panel_views.pop(uid, None)

            minutes = session["duration_minutes"]
            xp = session["xp_earned"]
            points = session.get("points_earned", minutes)
            is_lite = getattr(self.bot, "is_lite_user", lambda _uid: False)(uid)

            actual_xp = 0
            loot_drops: list[dict] = []
            if minutes >= 5:
                actual_xp, loot_drops = await self._process_session_rewards(uid, session)
            xp = 0 if is_lite else (actual_xp or xp)
            points = 0 if is_lite else points

            user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))

        ended_embed = discord.Embed(title="Session Complete", color=COLOR_SUCCESS)
        ended_embed.add_field(name="Duration", value=fmt_mins(minutes))
        if not is_lite:
            ended_embed.add_field(name="XP", value=f"+{xp}")
            ended_embed.add_field(name="Points", value=f"+{points}")
        await self._finish_panel(session, ended_embed)

        if minutes < 5:
            msg = "⚠️ Session under 5 min. Keep at it!" if is_lite else "⚠️ Session under 5 min — no rewards. Keep at it!"
            await interaction.followup.send(msg, ephemeral=True)
            return

        suggested_break = min(max(minutes // 5, 5), 30)

        embed = discord.Embed(
            title="🎓 Session Complete!",
            description=f"Great work on **{session['subject'] or 'your studies'}**!",
            color=0x57F287
        )
        embed.add_field(name="⏱️ Duration", value=fmt_mins(minutes), inline=True)
        if not is_lite:
            embed.add_field(name="⭐ XP Earned", value=f"+{xp}", inline=True)
            embed.add_field(name="💎 Points", value=f"+{points} (total: {user['points']:,})", inline=True)
            embed.add_field(name="🪙 Coins", value=str(user.get("coins", 0)), inline=True)

        paused_total = session.get("total_paused_seconds") or 0
        if paused_total > 60:
            embed.add_field(name="⏸️ Paused", value=fmt_secs(paused_total), inline=True)

        if not is_lite:
            bonuses = []
            if minutes >= 25:  bonuses.append("🍅 Pomodoro (+25 XP)")
            if minutes >= 60:  bonuses.append("🧠 Deep Work (+50 XP)")
            if minutes >= 120: bonuses.append("🏃 Marathon (+100 XP)")
            if bonuses:
                embed.add_field(name="🏅 Bonuses", value="  ".join(bonuses), inline=False)

        if session.get("notes"):
            embed.add_field(name="📝 Notes", value=session["notes"][:1000], inline=False)

        if not is_lite:
            loot_line = format_loot_summary(loot_drops)
            if loot_line:
                embed.add_field(name="🎁 Lucky loot (this session)", value=loot_line, inline=False)

        goal = (await self.bot.db_worker.run(lambda: self.bot.db.get_today_goal(uid)))
        today_iso = datetime.now(EST).date().isoformat()
        today_mins = (await self.bot.db_worker.run(lambda: self.bot.db.get_study_minutes_on_date(uid, today_iso)))

        if goal > 0:
            pct = min(int(today_mins / goal * 100), 100)
            bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
            embed.add_field(name="🎯 Daily Goal", value=f"`{bar}` {pct}%  {fmt_mins(today_mins)}/{fmt_mins(goal)}", inline=False)
            if today_mins >= goal and today_mins - minutes < goal:
                embed.add_field(name="🏆 Goal Reached!", value="You hit your daily target! 🎉", inline=False)

        embed.set_footer(
            text=f"Suggested break: {suggested_break} min • How focused were you? • {USER_NAV_FOOTER}"
        )
        view = SessionRatingView(self.bot, uid, session["id"], suggested_break)
        msg = await interaction.followup.send(embed=embed, view=view, wait=True, ephemeral=True)
        view.message = msg

    async def _live_loop(self, user_id: int):
        try:
            while True:
                await asyncio.sleep(60)
                session = await self.bot.db_worker.run(self.bot.db.get_active_session, user_id)
                if not session or session.get("is_paused"):
                    break
                if not await self._edit_live_session_message(user_id, session=session):
                    break
        except asyncio.CancelledError:
            pass
        finally:
            if self.live_tasks.get(user_id) is asyncio.current_task():
                self.live_tasks.pop(user_id, None)

    def _ensure_motivation_task(self, user_id: int):
        task = self.motivation_tasks.get(user_id)
        if task and not task.done():
            return
        self.motivation_tasks[user_id] = asyncio.create_task(self._motivation_loop(user_id))

    def _cancel_motivation_task(self, user_id: int):
        task = self.motivation_tasks.pop(user_id, None)
        if task:
            task.cancel()

    async def _motivation_loop(self, user_id: int):
        try:
            while True:
                session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(user_id)))
                if not session or session.get("motivation_sent"):
                    return
                target = session.get("target_minutes") or 0
                if target < 10:
                    return
                if session.get("is_paused"):
                    await asyncio.sleep(30)
                    continue
                active_secs, _ = get_elapsed_and_paused(session)
                threshold = (target * 60) // 2
                if active_secs >= threshold:
                    (await self.bot.db_worker.run(lambda: self.bot.db.set_motivation_sent(session["id"], True)))
                    if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "study_motivation"))):
                        sid = int(session["id"])
                        quote = random.choice(MOTIVATIONAL_QUOTES)
                        (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                            target_type="user",
                            target_id=int(user_id),
                            kind="study_motivation",
                            dedupe_key=f"study_motivation:{user_id}:{sid}",
                            settings_key="study_motivation",
                            embed={
                                "title": "🌟 Halfway there!",
                                "description": quote,
                                "color": int(0xFFD700),
                                "fields": [
                                    {
                                        "name": "Progress",
                                        "value": f"{fmt_mins(active_secs//60)} / {fmt_mins(target)}",
                                        "inline": False,
                                    }
                                ],
                            },
                        )))
                    return
                remaining = max(threshold - active_secs, 0)
                await asyncio.sleep(min(30, max(10, remaining // 2 or 10)))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning(f"Motivation loop failed for {user_id}: {e}")
        finally:
            current = asyncio.current_task()
            if self.motivation_tasks.get(user_id) is current:
                self.motivation_tasks.pop(user_id, None)

    # ── Inactivity safety net ─────────────────────────────────────────────────

    def _start_inactivity_monitor(self, user_id: int):
        task = self.inactivity_tasks.get(user_id)
        if task and not task.done():
            return
        self.inactivity_tasks[user_id] = asyncio.create_task(self._inactivity_loop(user_id))

    def _cancel_inactivity_monitor(self, user_id: int):
        task = self.inactivity_tasks.pop(user_id, None)
        if task:
            task.cancel()

    async def _inactivity_loop(self, user_id: int):
        """After 4 hours total time, send a DM dropdown. Auto-stop after 30m no response."""
        try:
            while True:
                session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(user_id)))
                if not session:
                    return

                started = parse_stored(session["started_at"])
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                wall_secs = (now - started).total_seconds()

                if wall_secs < 4 * 3600:
                    await asyncio.sleep(min(300, max(60, 4 * 3600 - wall_secs)))
                    continue

                if not (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "inactivity_warnings"))):
                    return

                user = await self.bot.get_user_or_fetch(user_id)
                if not user:
                    return

                view = InactivityView(self.bot, user_id)
                embed = discord.Embed(
                    title="⚠️ Long Session Check-in",
                    description="You've been in a session for **4+ hours**.\nAre you still studying?",
                    color=0xFEE75C
                )
                try:
                    msg = await user.send(embed=embed, view=view)
                    view.message = msg
                except (discord.Forbidden, discord.HTTPException):
                    return

                # Wait 30 minutes for response
                await asyncio.sleep(30 * 60)

                if not view.responded:
                    session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(user_id)))
                    if session:
                        await self._auto_stop_session(user_id, "Inactivity auto-stop (30m no response)")
                return
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning(f"Inactivity loop error for {user_id}: {e}")

    async def _auto_stop_session(self, user_id: int, reason: str = ""):
        """Stops a session outside of a slash command context (e.g., inactivity DM)."""
        async with self.bot.user_locks[user_id]:
            session = (await self.bot.db_worker.run(lambda: self.bot.db.end_session(user_id, reason)))
            if not session:
                return

            self._cancel_live_task(user_id)
            self._cancel_motivation_task(user_id)
            self._cancel_inactivity_monitor(user_id)
            self._session_panel_views.pop(user_id, None)

            minutes = int(session.get("duration_minutes") or 0)
            base_xp = int(session.get("xp_earned") or 0)
            base_points = int(session.get("points_earned") or 0)
            is_lite = getattr(self.bot, "is_lite_user", lambda _uid: False)(user_id)

            actual_xp = 0
            loot_drops: list[dict] = []
            if minutes >= 5:
                actual_xp, loot_drops = await self._process_session_rewards(user_id, session)

        # Ensure we display the non-zero, post-reward XP where applicable.
        xp_display = 0 if is_lite else int(actual_xp or base_xp)
        pts_display = 0 if is_lite else int(base_points or (minutes if minutes >= 5 else 0))

        ended_embed = discord.Embed(title="Session Complete", color=COLOR_SUCCESS)
        ended_embed.add_field(name="Duration", value=fmt_mins(minutes))
        if not is_lite:
            ended_embed.add_field(name="XP", value=f"+{xp_display}")
            ended_embed.add_field(name="Points", value=f"+{pts_display}")
        await self._finish_panel(session, ended_embed)

        if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "inactivity_warnings"))):
            sid = int(session.get("id") or 0)
            desc = f"Your session was stopped: {reason}\n\n**Duration:** {fmt_mins(minutes)}"
            if not is_lite:
                desc += f"\n**XP:** +{xp_display}\n**Points:** +{pts_display}"
            embed: dict = {
                "title": "⏹️ Session Auto-Stopped",
                "description": desc,
                "color": int(0xFEE75C),
            }
            if not is_lite:
                loot_line = format_loot_summary(loot_drops)
                if loot_line:
                    embed["fields"] = [
                        {"name": "🎁 Lucky loot (this session)", "value": loot_line, "inline": False}
                    ]
            if sid > 0:
                (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                    target_type="user",
                    target_id=int(user_id),
                    kind="session_auto_stopped",
                    dedupe_key=f"session_autostop:{user_id}:{sid}",
                    settings_key="inactivity_warnings",
                    embed=embed,
                )))

    async def _process_session_rewards(
        self, user_id: int, session: dict, group_xp_mult: float = 1.0
    ) -> tuple[int, list[dict]]:
        """Apply all RPG rewards after a session ends. Returns (total_xp, lucky_loot_drops)."""
        minutes = session["duration_minutes"]
        if minutes < 5:
            return 0, []

        # Lite mode: keep time tracking, skip all RPG rewards/systems.
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(user_id):
            (await self.bot.db_worker.run(lambda: self.bot.db.add_daily_minutes(user_id, minutes)))
            return 0, []

        points = session.get("points_earned", minutes)

        # Beacon: +200 study pts per hour while an active beacon is up in this session's channel
        live_ch = session.get("live_channel_id")
        if live_ch and (await self.bot.db_worker.run(lambda: self.bot.db.get_active_beacon(int(live_ch)))):
            points += int(minutes * 200 / 60)

        # Weekend bonus: +50 pts for first session >=25m on Sat/Sun
        now_est = datetime.now(EST)
        if now_est.weekday() >= 5 and minutes >= 25:
            user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(user_id)))
            today_str = now_est.date().isoformat()
            if user and user.get("weekend_bonus_date") != today_str:
                points += 50
                (await self.bot.db_worker.run(lambda: self.bot.db.set_weekend_bonus_date(user_id, today_str)))

        # Award points (1 min = 1 pt, immune to multipliers)
        (await self.bot.db_worker.run(lambda: self.bot.db.add_points(user_id, points, f"Study: {session.get('subject', 'General')}")))

        # Calculate potion XP multiplier (proportional overlap)
        base_xp = int(session["xp_earned"])

        # Bounty effects: only for users who are actually in the allowlisted server(s).
        is_allowed_member = await getattr(self.bot, "is_member_of_allowed_guild", lambda _uid: False)(user_id)

        bonus = calc_xp_bonus_breakdown(self.bot.db, user_id=user_id, session=session, is_allowed_member=is_allowed_member)
        bonus_xp = int(bonus.total_bonus_xp)

        # Pomodoro +25 (and other session flats) live in database._calc_xp → session["xp_earned"]
        total_xp = base_xp + bonus_xp
        if group_xp_mult > 1.0:
            total_xp = int(total_xp * group_xp_mult)
        level_result = (await self.bot.db_worker.run(lambda: self.bot.db.add_xp(user_id, total_xp)))

        # Bounty point payout (scales from the target's session duration; pays BOTH users).
        bounty_for_target = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_bounty(user_id))) if is_allowed_member else None
        if bounty_for_target and int(bounty_for_target.get("activated") or 0) == 1 and int(bounty_for_target.get("used") or 0) == 0:
            if bounty_for_target.get("target_id") == user_id:
                # Claim before payout to prevent double-payout under concurrent reward processing.
                bounty_id = int(bounty_for_target["id"])
                if (await self.bot.db_worker.run(lambda: self.bot.db.use_bounty(bounty_id))):
                    bonus_pts = 0
                    if minutes >= 60:
                        # 60m => 500. Each additional hour up to 4h => +100, capped at 800.
                        extra_hours = min(minutes, 240) // 60 - 1
                        bonus_pts = min(500 + max(extra_hours, 0) * 100, 800)
                    if bonus_pts > 0:
                        owner_id = int(bounty_for_target["owner_id"])
                        (await self.bot.db_worker.run(lambda: self.bot.db.add_points(user_id, bonus_pts, "Bounty payout")))
                        (await self.bot.db_worker.run(lambda: self.bot.db.add_points(owner_id, bonus_pts, "Bounty payout")))
                        badge_cog = self.bot.cogs.get("Badges")
                        if badge_cog:
                            await badge_cog.check_venture_capitalist_badge(user_id, bounty_points=bonus_pts)
                            await badge_cog.check_venture_capitalist_badge(owner_id, bounty_points=bonus_pts)
                        # DM payout notices (respects /settings toggle)
                        if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "bounty_payout"))):
                            (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                                target_type="user",
                                target_id=int(user_id),
                                kind="bounty_payout",
                                dedupe_key=f"bounty_payout:{bounty_id}:{user_id}",
                                settings_key="bounty_payout",
                                embed={
                                    "title": "💰 Bounty Payout!",
                                    "description": f"You earned **+{bonus_pts:,}** study points from a bounty payout.",
                                    "color": int(COLOR_GOLD),
                                },
                            )))
                        if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(owner_id, "bounty_payout"))):
                            (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                                target_type="user",
                                target_id=int(owner_id),
                                kind="bounty_payout",
                                dedupe_key=f"bounty_payout:{bounty_id}:{owner_id}",
                                settings_key="bounty_payout",
                                embed={
                                    "title": "💰 Bounty Payout!",
                                    "description": f"You earned **+{bonus_pts:,}** study points from your bounty sponsor bonus.",
                                    "color": int(COLOR_GOLD),
                                },
                            )))

        badge_cog = self.bot.cogs.get("Badges")

        # Daily minutes tracking
        (await self.bot.db_worker.run(lambda: self.bot.db.add_daily_minutes(user_id, minutes)))

        # Seasonal minutes
        (await self.bot.db_worker.run(lambda: self.bot.db.add_seasonal_minutes(user_id, minutes)))

        # Raid damage: only sessions started in an allowlisted guild can impact the server raid boss.
        boss = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_boss()))
        raid_badge_ctx: Optional[dict] = None
        source_guild_id = session.get("source_guild_id")
        can_affect_raid = False
        if source_guild_id is not None:
            can_affect_raid = (
                not getattr(self.bot, "allowed_guild_ids", None)
                or int(source_guild_id) in getattr(self.bot, "allowed_guild_ids", set())
            )
        else:
            # DM-started session: allow raid impact only if the user is actually in the allowlisted server.
            can_affect_raid = await getattr(self.bot, "is_member_of_allowed_guild", lambda _uid: False)(user_id)
        if can_affect_raid and boss and boss.get("hp_remaining", 0) > 0:
            raw_damage = minutes
            if live_ch and (await self.bot.db_worker.run(lambda: self.bot.db.get_active_beacon(int(live_ch)))):
                raw_damage = int(raw_damage * 1.5)
            dmg_res = (await self.bot.db_worker.run(lambda: self.bot.db.add_raid_damage(user_id, boss["id"], raw_damage)))
            raid_badge_ctx = {
                "killed": bool(dmg_res.get("killed")),
                "boss_id": boss["id"],
            }

        # Quest tracking (fire-and-forget to avoid blocking the interaction response)
        quest_cog = self.bot.cogs.get("Quests")
        if quest_cog:
            async def _quest_tracking():
                try:
                    await quest_cog.track_quest(user_id, "study_minutes", minutes)
                    await quest_cog.track_quest(user_id, "session_complete")
                    if minutes >= 45:
                        await quest_cog.track_quest(user_id, "long_session", minutes)
                    paused_total = session.get("total_paused_seconds") or 0
                    if paused_total == 0:
                        await quest_cog.track_quest(user_id, "deep_focus", minutes)
                    today_iso = now_est.date().isoformat()
                    today_mins = (await self.bot.db_worker.run(lambda: self.bot.db.get_study_minutes_on_date(user_id, today_iso)))
                    goal = (await self.bot.db_worker.run(lambda: self.bot.db.get_today_goal(user_id)))
                    if goal > 0 and today_mins >= goal:
                        await quest_cog.track_quest(user_id, "streak_guard")
                except Exception as e:
                    log.warning(f"Quest tracking error: {e}")
            asyncio.create_task(_quest_tracking())

        # Weekend freeze earning (study >=20m on Sat/Sun)
        if now_est.weekday() == 5 and minutes >= 20:
            (await self.bot.db_worker.run(lambda: self.bot.db.earn_weekend_freeze(user_id, "sat")))
        elif now_est.weekday() == 6 and minutes >= 20:
            (await self.bot.db_worker.run(lambda: self.bot.db.earn_weekend_freeze(user_id, "sun")))

        loot_drops = roll_lucky_loot(minutes)

        # Lucky Loot, badges, daily cap — fire-and-forget DM sends
        async def _post_session_notifications():
            try:
                tempt = self.bot.cogs.get("Temptation")
                if tempt:
                    try:
                        await tempt.on_study_session_end(
                            user_id,
                            int(session.get("duration_minutes", 0)),
                            session_id=int(session.get("id") or 0),
                        )
                    except Exception:
                        log.warning("Temptation on_study_session_end failed", exc_info=True)
                if loot_drops:
                    await self._deliver_lucky_loot(user_id, loot_drops)
                badge_cog = self.bot.cogs.get("Badges")
                if badge_cog:
                    await badge_cog.check_session_badges(user_id, session)
                    if raid_badge_ctx is not None:
                        boss_id = raid_badge_ctx["boss_id"]
                        if raid_badge_ctx.get("killed"):
                            for uid in (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_damage_user_ids(boss_id))):
                                await badge_cog.check_raid_badges(uid, {"killed": True})
                            lb = (await self.bot.db_worker.run(lambda: self.bot.db.get_raid_leaderboard(boss_id, limit=3)))
                            for row in lb[:3]:
                                await badge_cog.check_mvp_podium_finish(row["user_id"])
                        total_rd = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_total_raid_damage(user_id)))
                        await badge_cog.check_vanguard_badge(user_id, total_rd)
                daily_total = (await self.bot.db_worker.run(lambda: self.bot.db.get_daily_minutes_today(user_id)))
                if daily_total >= 480:
                    # Mandatory wellbeing DM: not tied to DM toggles; once per day in the deployment timezone when threshold is crossed.
                    wellbeing_key = "wellbeing_8h_sent_date"
                    today_est = now_est.date().isoformat()
                    if (await self.bot.db_worker.run(lambda: self.bot.db.get_setting(user_id, wellbeing_key, ""))) != today_est:
                        user = await self.bot.get_user_or_fetch(user_id)
                        if user:
                            embed = discord.Embed(
                                title="😴 Time to Rest!",
                                description="You've studied **8 hours** today. That's incredible, but your brain needs rest.\n"
                                            "Take a proper break — you've earned it!",
                                color=COLOR_ERROR
                            )
                            try:
                                await user.send(embed=embed)
                            except discord.Forbidden:
                                pass
                            else:
                                (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(user_id, wellbeing_key, today_est)))
            except Exception as e:
                log.warning(f"Post-session notification error: {e}")
        asyncio.create_task(_post_session_notifications())

        return total_xp, loot_drops

    async def _deliver_lucky_loot(self, user_id: int, drops: list[dict]):
        """Grant loot in DB always; DM notification via outbox when enabled."""
        rarity_colors = {"common": 0x95A5A6, "uncommon": 0x57F287, "rare": 0x5865F2, "legendary": 0xF1C40F}
        for i, drop in enumerate(drops):
            color = rarity_colors.get(drop["rarity"], 0x5865F2)
            title = f"🎁 Lucky Loot! ({drop['rarity'].title()})"
            if drop["type"] == "pts":
                (await self.bot.db_worker.run(lambda: self.bot.db.add_points(user_id, drop["value"], "Lucky Loot")))
                desc = f"You found **{drop['value']:,} points**!"
            elif drop["type"] == "potion":
                (await self.bot.db_worker.run(lambda: self.bot.db.add_inventory_item(user_id, "potion", drop["key"])))
                name = drop["key"].replace("_", " ").title()
                desc = (
                    f"You found a **{name}**! It's in `/inventory` — drink it with `/use_potion`."
                )
            elif drop["type"] == "coin":
                (await self.bot.db_worker.run(lambda: self.bot.db.add_coins(user_id, drop["value"])))
                desc = f"You found **{drop['value']} Boss Coin(s)**! 🪙"
            else:
                continue
            dk = (
                f"lucky_loot:{user_id}:{drop['type']}:{drop.get('key', '')}:"
                f"{drop.get('value', '')}:{drop.get('rarity', '')}:{i}"
            )
            if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "lucky_loot"))):
                (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                    target_type="user",
                    target_id=int(user_id),
                    kind="lucky_loot",
                    dedupe_key=dk,
                    settings_key="lucky_loot",
                    embed={"title": title, "description": desc, "color": int(color)},
                )))

    # ──── /study ──────────────────────────────────────────────────────────────

    study = app_commands.Group(name="study", description="Track your study sessions")

    @study.command(name="start", description="Start a study session with a live countdown")
    @app_commands.describe(
        subject="What are you studying?",
        target="Optional goal in minutes (e.g. 90)",
        tags="Optional tags (comma-separated, e.g. anki,math)"
    )
    async def study_start(
        self,
        interaction: discord.Interaction,
        subject: str = "General",
        target: Optional[app_commands.Range[int, 1, 480]] = None,
        tags: str = "",
        delivery: Literal["private", "dm"] = "private",
    ):
        uid = interaction.user.id
        await interaction.response.defer(ephemeral=True)
        async with self.bot.user_locks[uid]:
            (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))

            # Note: users are allowed to study while waiting in a Group Pomodoro lobby.
            # The group host starting the session will auto-end any personal session and
            # begin a group-tracked one.

            existing = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
            if existing:
                active_secs, _ = get_elapsed_and_paused(existing)
                is_paused = bool(existing.get("is_paused"))
                embed = discord.Embed(
                    title="📚 Already Studying!",
                    description=f"Session for **{existing['subject'] or 'General'}** is active.",
                    color=0xFEE75C,
                )
                embed.add_field(name="Active Time", value=fmt_mins(active_secs // 60), inline=True)
                embed.add_field(name="Status", value="⏸️ Paused" if is_paused else "🟢 Active", inline=True)
                embed.set_footer(text="Use the controls below or /study stop to end it first.")
                view = StudySessionControlsView(self, uid, existing["id"], is_paused=is_paused)
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
                return

            # Study Bounty activation: only for users who are actually in the allowlisted server(s).
            is_allowed_member = await getattr(self.bot, "is_member_of_allowed_guild", lambda _uid: False)(uid)
            activated_bounty = (await self.bot.db_worker.run(lambda: self.bot.db.activate_pending_bounty_for_target(uid))) if is_allowed_member else None
            if activated_bounty:
                owner_id = activated_bounty["owner_id"]
                target_user = await self.bot.get_user_or_fetch(uid)
                target_name = target_user.display_name if target_user else f"User {uid}"
                if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(int(owner_id), "bounty_activated"))):
                    (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                        target_type="user",
                        target_id=int(owner_id),
                        kind="bounty_activated",
                        dedupe_key=f"bounty_activated:{activated_bounty['id']}:{owner_id}",
                        settings_key="bounty_activated",
                        embed={
                            "title": "🎯 Bounty Activated!",
                            "description": (
                                f"Your bounty target **{target_name}** started studying.\n\n"
                                f"Both of you now have a **2.0× XP buff** for **2 hours**."
                            ),
                            "color": int(COLOR_GOLD),
                        },
                    )))

            session_id = (await self.bot.db_worker.run(lambda: self.bot.db.start_session(
                uid,
                subject,
                target,
                source_guild_id=interaction.guild_id,
                allowed_member=is_allowed_member,
                tags=tags,
            )))
            session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))

        await self._publish_panel(interaction, session, delivery=delivery)
        self._start_inactivity_monitor(uid)
        if target and target >= 10:
            self._ensure_motivation_task(uid)

        # Quest: target set
        if target:
            quest_cog = self.bot.cogs.get("Quests")
            if quest_cog:
                await quest_cog.track_quest(uid, "target_set")

    @study.command(name="switch", description="Switch subjects mid-session (keeps one timer running)")
    @app_commands.describe(
        subject="New subject name",
        tags="Optional tags for this subject segment (comma-separated)",
    )
    async def study_switch(self, interaction: discord.Interaction, subject: str, tags: str = ""):
        uid = interaction.user.id
        await interaction.response.defer(ephemeral=True)
        async with self.bot.user_locks[uid]:
            session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
            if not session:
                await interaction.followup.send("❌ No active session. Use `/study start` first.", ephemeral=True)
                return
            if session.get("is_paused"):
                await interaction.followup.send("⏸️ You’re paused. Resume first, then switch subjects.", ephemeral=True)
                return
            ok = (await self.bot.db_worker.run(lambda: self.bot.db.switch_active_session_segment(uid, subject=subject.strip()[:200] or "General", tags=tags)))
            if not ok:
                await interaction.followup.send("❌ Couldn’t switch subjects. Try again.", ephemeral=True)
                return
            session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
            if session:
                await self._edit_live_session_message(uid, session=session)
        ctrl_view = (
            StudySessionControlsView(self, uid, session["id"], is_paused=bool(session.get("is_paused")))
            if session
            else None
        )
        await interaction.followup.send(
            f"✅ Switched to **{subject.strip()[:200] or 'General'}**.",
            view=ctrl_view,
            ephemeral=True,
        )

    async def _subject_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        sessions = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_sessions(uid, limit=50)))
        blocks = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_schedule(uid)))
        seen: dict[str, int] = {}
        for s in sessions:
            subj = (s.get("subject") or "General").strip()
            if subj:
                seen[subj] = seen.get(subj, 0) + 1
        for b in blocks:
            subj = (b.get("subject") or "").strip()
            if subj and subj not in seen:
                seen[subj] = 1
        sorted_subjects = sorted(seen.keys(), key=lambda x: (-seen[x], x))
        choices = []
        for subj in sorted_subjects:
            if current.lower() in subj.lower() or current == "":
                label = f"{subj} ({seen[subj]}×)" if seen[subj] > 1 else subj
                choices.append(app_commands.Choice(name=label[:100], value=subj[:100]))
        return choices[:25]

    async def _tags_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        uid = interaction.user.id
        recent = (await self.bot.db_worker.run(lambda: self.bot.db.get_recent_tags(uid, limit=25)))
        if not recent:
            return []
        if "," in current:
            prefix_raw, partial_raw = current.rsplit(",", 1)
            existing_parts = [p.strip() for p in prefix_raw.split(",") if p.strip()]
            existing_lower = {p.lower() for p in existing_parts}
            prefix = (", ".join(existing_parts) + ", ") if existing_parts else ""
            partial = partial_raw.strip().lower()
        else:
            existing_lower = set()
            prefix = ""
            partial = current.strip().lower()

        choices = []
        for item in recent:
            tag = (item.get("tag") or "").strip()
            cnt = int(item.get("count") or 0)
            if not tag or tag.lower() in existing_lower:
                continue
            if not partial or partial in tag.lower():
                val = f"{prefix}{tag}"
                if len(val) > 100:
                    continue
                label = f"{val} ({cnt}×)" if cnt > 1 else val
                choices.append(app_commands.Choice(name=label[:100], value=val))
        return choices[:25]

    @study_start.autocomplete("subject")
    async def study_start_subject_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._subject_autocomplete(interaction, current)

    @study_switch.autocomplete("subject")
    async def study_switch_subject_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._subject_autocomplete(interaction, current)

    @study_start.autocomplete("tags")
    async def study_start_tags_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._tags_autocomplete(interaction, current)

    @study_switch.autocomplete("tags")
    async def study_switch_tags_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._tags_autocomplete(interaction, current)

    @study.command(name="pause", description="Pause your session timer")
    async def study_pause(self, interaction: discord.Interaction):
        await self._set_paused(interaction, True)

    @study.command(name="resume", description="Resume your paused session")
    async def study_resume(self, interaction: discord.Interaction):
        await self._set_paused(interaction, False)

    @study.command(name="stop", description="End your session and collect XP")
    @app_commands.describe(notes="Optional session notes")
    async def study_stop(self, interaction: discord.Interaction, notes: str = ""):
        await self._stop_session(interaction, notes=notes)

    @study.command(name="note", description="Add a note to your current session")
    @app_commands.describe(text="Your note")
    async def study_note(self, interaction: discord.Interaction, text: str):
        uid = interaction.user.id
        if not (await self.bot.db_worker.run(lambda: self.bot.db.add_session_note(uid, text))):
            await interaction.response.send_message("❌ No active session.", ephemeral=True); return
        session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
        embed = discord.Embed(title="📝 Note Added", description=text, color=0x5865F2)
        ctrl_view = (
            StudySessionControlsView(self, uid, session["id"], is_paused=bool(session.get("is_paused")))
            if session
            else None
        )
        await interaction.response.send_message(embed=embed, view=ctrl_view, ephemeral=True)
        if session:
            await self._edit_live_session_message(uid, session=session)

        quest_cog = self.bot.cogs.get("Quests")
        if quest_cog:
            await quest_cog.track_quest(uid, "session_note")

    @study.command(name="extend", description="Add more minutes to your session target")
    @app_commands.describe(minutes="Extra minutes to add")
    async def study_extend(self, interaction: discord.Interaction, minutes: app_commands.Range[int, 5, 480]):
        uid = interaction.user.id
        new_target = (await self.bot.db_worker.run(lambda: self.bot.db.extend_session_target(uid, minutes)))
        if new_target is None:
            await interaction.response.send_message("❌ No active session.", ephemeral=True); return
        if new_target >= 10:
            self._ensure_motivation_task(uid)
        session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
        embed = discord.Embed(title="⏱️ Target Extended!", description=f"New target: **{fmt_mins(new_target)}**", color=0x57F287)
        ctrl_view = (
            StudySessionControlsView(self, uid, session["id"], is_paused=bool(session.get("is_paused")))
            if session
            else None
        )
        await interaction.response.send_message(embed=embed, view=ctrl_view, ephemeral=True)
        if session:
            await self._edit_live_session_message(uid, session=session)

    @study.command(name="status", description="Refresh your live session status")
    async def study_status(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        session = await self.bot.db_worker.run(self.bot.db.get_active_session, interaction.user.id)
        if not session:
            await interaction.followup.send(
                "No active session. Use /study start.",
                view=NoActiveSessionView(self, interaction.user.id),
                ephemeral=True,
            )
            return
        # A fresh private card must not replace a durable DM's stored destination.
        if session.get("live_kind") == "dm":
            view = StudySessionControlsView(self, interaction.user.id, session["id"], is_paused=bool(session.get("is_paused")))
            await interaction.followup.send(embed=await self.bot.db_worker.run(self._build_live_embed, session), view=view, ephemeral=True)
        else:
            await self._publish_panel(interaction, session)

    @study.command(name="timer", description="Send a lasting timer with restart-safe controls to your DMs")
    async def study_timer(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        session = await self.bot.db_worker.run(self.bot.db.get_active_session, interaction.user.id)
        if not session:
            await interaction.followup.send("Start a session first with /study start.", ephemeral=True)
            return
        await self._publish_panel(interaction, session, delivery="dm")

    async def _build_study_history_embed(
        self,
        uid: int,
        *,
        page: int = 0,
        subject_filter: str | None = None,
        per_page: int = 6,
    ) -> tuple[discord.Embed, list[dict], int, int]:
        sessions = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_sessions(uid, limit=40)))
        total = (await self.bot.db_worker.run(lambda: self.bot.db.get_total_study_minutes(uid)))

        filtered = [
            s for s in sessions
            if not subject_filter or (s.get("subject") or "General") == subject_filter
        ]
        total_pages = max(1, (len(filtered) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        slice_rows = filtered[page * per_page : (page + 1) * per_page]

        is_lite = getattr(self.bot, "is_lite_user", lambda _uid: _uid in LITE_USER_IDS)(uid)
        title = f"📚 Study History — {subject_filter}" if subject_filter else "📚 Study History"
        embed = discord.Embed(title=title, color=0x5865F2)
        if not slice_rows:
            embed.description = "No sessions found! Use `/study start`."
        else:
            for s in slice_rows:
                try:
                    started_utc = parse_stored(s["started_at"]).replace(tzinfo=timezone.utc)
                    date_est = fmt_weekday_datetime_us_est(started_utc)
                except Exception:
                    date_est = fmt_date_us_from_iso((s.get("started_at") or "")[:10])
                paused_note = f" (⏸️ {fmt_secs(s['total_paused_seconds'])} paused)" if s.get("total_paused_seconds", 0) > 60 else ""
                rating_str = ""
                if s.get("focus_rating"):
                    stars = "⭐" * s["focus_rating"]
                    rating_str = f" · {stars}"
                pts = s.get("points_earned", s.get("duration_minutes", 0))
                xp_part = "" if is_lite else f" · ⭐ {s['xp_earned']} XP"
                val_lines = [f"⏱️ {fmt_mins(s['duration_minutes'])}{paused_note}{xp_part} · 💎 {pts} pts{rating_str}"]
                raw_tags = [t.strip() for t in (s.get("tags") or "").split(",") if t.strip()]
                if raw_tags:
                    val_lines.append("🏷️ " + " ".join(f"`{t}`" for t in raw_tags[:5]))
                note_txt = (s.get("notes") or "").strip()
                if note_txt:
                    snippet = note_txt[:80] + ("…" if len(note_txt) > 80 else "")
                    val_lines.append(f"📝 _{snippet}_")
                embed.add_field(
                    name=f"📅 {date_est} EST — {s['subject'] or 'General'}{' 📝' if note_txt else ''}",
                    value="\n".join(val_lines),
                    inline=False,
                )
        footer_parts = [f"Page {page + 1}/{total_pages}", f"Total study time: {fmt_mins(total)}"]
        if subject_filter:
            filt_mins = sum(int(s.get("duration_minutes") or 0) for s in filtered)
            footer_parts.insert(1, f"{subject_filter}: {fmt_mins(filt_mins)} ({len(filtered)} sessions)")
        embed.set_footer(text=" • ".join(footer_parts))
        return embed, sessions, page, total_pages

    @study.command(name="history", description="View recent study sessions")
    async def study_history(self, interaction: discord.Interaction):
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        embed, sessions, page, total_pages = await self._build_study_history_embed(uid, page=0)
        view = StudyHistoryView(self, uid, sessions, page=page, total_pages=total_pages, subject_filter=None)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ──── /streak & /goals ────────────────────────────────────────────────────

    async def _build_streak_embed(self, uid: int, author) -> discord.Embed:
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
        total = (await self.bot.db_worker.run(lambda: self.bot.db.get_total_study_minutes(uid)))
        weekly = (await self.bot.db_worker.run(lambda: self.bot.db.get_weekly_study_minutes(uid)))
        today_iso = datetime.now(EST).date().isoformat()
        today_mins = (await self.bot.db_worker.run(lambda: self.bot.db.get_study_minutes_on_date(uid, today_iso)))
        active = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
        if active:
            active_secs, _ = get_elapsed_and_paused(active)
            today_mins += active_secs // 60
        goal = (await self.bot.db_worker.run(lambda: self.bot.db.get_today_goal(uid)))
        avg_rating = (await self.bot.db_worker.run(lambda: self.bot.db.get_average_focus_rating(uid)))
        freezes = (await self.bot.db_worker.run(lambda: self.bot.db.get_freezes(uid)))

        s = user["streak"]
        if s >= 30:   tier, color = "🏆 Legendary", 0xFFD700
        elif s >= 14: tier, color = "💎 Diamond", 0x4FC3F7
        elif s >= 7:  tier, color = "🔥 On Fire", 0xFF6B35
        elif s >= 3:  tier, color = "⚡ Building", 0xFEE75C
        elif s >= 1:  tier, color = "🌱 Starting", 0x57F287
        else:         tier, color = "😴 Inactive", 0x747F8D

        is_lite = getattr(self.bot, "is_lite_user", lambda _uid: _uid in LITE_USER_IDS)(uid)
        embed = discord.Embed(title=f"🔥 Study Streak — {tier}", color=color)
        avatar_url = getattr(getattr(author, "display_avatar", None), "url", None)
        embed.set_author(name=str(author), icon_url=avatar_url)
        embed.add_field(name="Current Streak", value=f"🔥 **{s} days**", inline=True)
        embed.add_field(name="Longest Streak", value=f"🏆 **{user['longest_streak']} days**", inline=True)

        freeze_display = f"🧊 ×{freezes['count']}" if freezes["count"] > 0 else "None"
        embed.add_field(name="Streak Freezes", value=freeze_display, inline=True)

        today_val = fmt_mins(today_mins) if goal <= 0 else f"{fmt_mins(today_mins)} / {fmt_mins(goal)}"
        embed.add_field(name="📌 Today", value=today_val, inline=True)
        embed.add_field(name="This Week", value=fmt_mins(weekly), inline=True)
        embed.add_field(name="All Time", value=fmt_mins(total), inline=True)
        if not is_lite:
            embed.add_field(name="Total XP", value=f"⭐ {user['total_xp']:,}", inline=True)
            embed.add_field(name="💎 Points", value=f"{user['points']:,}", inline=True)
            embed.add_field(name="🪙 Coins", value=str(user.get("coins", 0)), inline=True)
        if avg_rating:
            stars = "⭐" * round(avg_rating)
            embed.add_field(name="🎯 Avg Focus", value=f"{stars} {avg_rating}/5", inline=True)

        embed.set_footer(text=f"Sat/Sun never break your streak • Study ≥20m on weekends to earn freezes • {USER_NAV_FOOTER}")
        return embed

    @app_commands.command(name="streak", description="View your study streak and stats")
    async def streak(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        check_fn = getattr(self.bot, "_check_adaptive_goal", None)
        if check_fn:
            await check_fn(uid)
        embed = await self._build_streak_embed(uid, interaction.user)
        view = StreakView(self, uid)
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    goals = app_commands.Group(name="goals", description="Manage your study goals")

    @goals.command(name="set", description="Set your default daily study goal")
    @app_commands.describe(minutes="Minutes per day (e.g. 90)")
    async def goals_set(self, interaction: discord.Interaction, minutes: app_commands.Range[int, 5, 720]):
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_daily_goal(uid, minutes)))
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
        embed = discord.Embed(title="🎯 Daily Goal Set!", description=f"Your default goal is **{fmt_mins(minutes)}**.", color=0x57F287)
        embed.set_footer(text="Set per-day goals with /goals set-day")
        await interaction.response.send_message(embed=embed, view=GoalsView(self, uid, user, mode="view"), ephemeral=True)

    @goals.command(name="set-day", description="Set a goal for a specific day of the week")
    @app_commands.describe(day="Day of the week", minutes="Goal in minutes (0 = rest day, no tracking)")
    @app_commands.choices(day=[
        app_commands.Choice(name="Monday", value="mon"),
        app_commands.Choice(name="Tuesday", value="tue"),
        app_commands.Choice(name="Wednesday", value="wed"),
        app_commands.Choice(name="Thursday", value="thu"),
        app_commands.Choice(name="Friday", value="fri"),
        app_commands.Choice(name="Saturday", value="sat"),
        app_commands.Choice(name="Sunday", value="sun"),
    ])
    async def goals_set_day(self, interaction: discord.Interaction, day: str, minutes: app_commands.Range[int, 0, 720]):
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_day_goal(uid, day, minutes)))
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
        if minutes == 0:
            msg = f"🛌 **{day.capitalize()}** is now a rest day — no goal tracking that day."
        else:
            msg = f"🎯 **{day.capitalize()}** goal set to **{fmt_mins(minutes)}**."
        await interaction.response.send_message(msg, view=GoalsView(self, uid, user, mode="view"), ephemeral=True)

    async def _build_goals_view_embed(self, uid: int) -> tuple[discord.Embed, dict]:
        check_fn = getattr(self.bot, "_check_adaptive_goal", None)
        if check_fn:
            await check_fn(uid)
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
        default = user["daily_goal_minutes"]
        days = [("Mon","mon"),("Tue","tue"),("Wed","wed"),("Thu","thu"),("Fri","fri"),("Sat","sat"),("Sun","sun")]
        embed = discord.Embed(title="🎯 Your Goals", color=0x5865F2)
        embed.add_field(name="Default", value=fmt_mins(default), inline=False)
        lines = []
        for name, key in days:
            override = user.get(f"goal_{key}")
            if override is not None:
                display = "🛌 Rest Day" if override == 0 else fmt_mins(override)
                lines.append(f"**{name}**: {display}")
            else:
                lines.append(f"**{name}**: _{fmt_mins(default)} (default)_")
        embed.add_field(name="Per-Day", value="\n".join(lines), inline=False)
        adaptive = "✅ On" if user.get("adaptive_goals", 1) else "❌ Off"
        embed.add_field(name="Adaptive Suggestions", value=adaptive, inline=True)
        return embed, user

    async def _build_goals_progress_embed(self, uid: int) -> tuple[discord.Embed, dict]:
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(uid)))
        today_iso = datetime.now(EST).date().isoformat()
        today_mins = (await self.bot.db_worker.run(lambda: self.bot.db.get_study_minutes_on_date(uid, today_iso)))
        goal = (await self.bot.db_worker.run(lambda: self.bot.db.get_today_goal(uid)))

        active = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(uid)))
        if active:
            active_secs, _ = get_elapsed_and_paused(active)
            today_mins += active_secs // 60

        if goal == 0:
            embed = discord.Embed(title="🛌 Rest Day", description="No goal set for today — enjoy the break!", color=0x747F8D)
            if today_mins > 0:
                embed.add_field(name="Studied anyway?", value=f"Nice! {fmt_mins(today_mins)} logged.", inline=False)
            return embed, user

        pct = min(int(today_mins / goal * 100), 100)
        bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
        color = 0x57F287 if pct >= 100 else (0xFEE75C if pct >= 50 else 0xED4245)
        embed = discord.Embed(title="🎯 Today's Progress", color=color)
        embed.add_field(name=f"{pct}% Complete", value=f"`{bar}`\n{fmt_mins(today_mins)} / {fmt_mins(goal)}", inline=False)
        if pct < 100:
            embed.add_field(name="⏳ Remaining", value=fmt_mins(max(goal - today_mins, 0)), inline=True)
        else:
            embed.add_field(name="Status", value="✅ Goal reached! 🎉", inline=True)
        if active:
            active_mins = get_elapsed_and_paused(active)[0] // 60
            embed.add_field(
                name="🟢 Active Session",
                value=f"**{active['subject']}** — {fmt_mins(active_mins)}" + (" ⏸️" if active.get("is_paused") else ""),
                inline=False
            )
        return embed, user

    @goals.command(name="view", description="View all your daily goals")
    async def goals_view(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        embed, user = await self._build_goals_view_embed(uid)
        view = GoalsView(self, uid, user, mode="view")
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @goals.command(name="progress", description="Check today's study progress")
    async def goals_progress(self, interaction: discord.Interaction):
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, str(interaction.user))))
        embed, user = await self._build_goals_progress_embed(uid)
        view = GoalsView(self, uid, user, mode="progress")
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class _HistorySubjectFilterSelect(discord.ui.Select):
    def __init__(self, parent_view: "StudyHistoryView", sessions: list[dict], current_filter: str | None):
        self.parent_view = parent_view
        counts: dict[str, int] = {}
        for s in sessions:
            subj = (s.get("subject") or "General").strip() or "General"
            counts[subj] = counts.get(subj, 0) + 1
        options = [
            discord.SelectOption(
                label=f"All Subjects ({len(sessions)} sessions)",
                value="__all__",
                emoji="📚",
                default=(current_filter is None),
            )
        ]
        for subj, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:24]:
            options.append(
                discord.SelectOption(
                    label=f"{subj[:80]} ({cnt})",
                    value=subj[:100],
                    emoji="📖",
                    default=(current_filter == subj),
                )
            )
        super().__init__(placeholder="🔍 Filter by subject...", min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.user_id:
            await interaction.response.send_message("Not your study history.", ephemeral=True)
            return
        val = self.values[0]
        subj_filter = None if val == "__all__" else val
        embed, sessions, page, total_pages = await self.parent_view.cog._build_study_history_embed(
            self.parent_view.user_id, page=0, subject_filter=subj_filter
        )
        new_view = StudyHistoryView(
            self.parent_view.cog,
            self.parent_view.user_id,
            sessions,
            page=page,
            total_pages=total_pages,
            subject_filter=subj_filter,
        )
        await interaction.response.edit_message(embed=embed, view=new_view)


class StudyHistoryView(discord.ui.View):
    def __init__(
        self,
        cog: "Study",
        user_id: int,
        sessions: list[dict],
        *,
        page: int = 0,
        total_pages: int = 1,
        subject_filter: str | None = None,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.page = page
        self.total_pages = total_pages
        self.subject_filter = subject_filter
        if sessions:
            self.add_item(_HistorySubjectFilterSelect(self, sessions, subject_filter))
        self.prev_btn.disabled = page <= 0
        self.next_btn.disabled = page >= total_pages - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your study history.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.secondary, emoji="◀️", row=1)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, sessions, page, total_pages = await self.cog._build_study_history_embed(
            self.user_id, page=max(0, self.page - 1), subject_filter=self.subject_filter
        )
        new_view = StudyHistoryView(
            self.cog, self.user_id, sessions, page=page, total_pages=total_pages, subject_filter=self.subject_filter
        )
        await interaction.response.edit_message(embed=embed, view=new_view)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, emoji="▶️", row=1)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, sessions, page, total_pages = await self.cog._build_study_history_embed(
            self.user_id, page=self.page + 1, subject_filter=self.subject_filter
        )
        new_view = StudyHistoryView(
            self.cog, self.user_id, sessions, page=page, total_pages=total_pages, subject_filter=self.subject_filter
        )
        await interaction.response.edit_message(embed=embed, view=new_view)

    @discord.ui.button(label="Start Session", style=discord.ButtonStyle.success, emoji="▶️", row=1)
    async def start_study_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import StartStudyModal
        await interaction.response.send_modal(
            StartStudyModal(self.cog.bot, self.user_id, default_subject=self.subject_filter or "General")
        )

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.secondary, emoji="📊", row=1)
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        stats_cog = self.cog.bot.cogs.get("Stats")
        if stats_cog and hasattr(stats_cog, "_build_stats_embed"):
            from cogs.stats import StatsDashboardView
            embed = await stats_cog._build_stats_embed(interaction, self.user_id)
            await interaction.response.edit_message(
                embed=embed,
                view=StatsDashboardView(stats_cog, self.user_id, active_tab="overview"),
            )

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄", row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, sessions, page, total_pages = await self.cog._build_study_history_embed(
            self.user_id, page=self.page, subject_filter=self.subject_filter
        )
        new_view = StudyHistoryView(
            self.cog, self.user_id, sessions, page=page, total_pages=total_pages, subject_filter=self.subject_filter
        )
        await interaction.response.edit_message(embed=embed, view=new_view)

    @discord.ui.button(label="Streak", style=discord.ButtonStyle.secondary, emoji="🔥", row=2)
    async def streak_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog._build_streak_embed(self.user_id, interaction.user)
        await interaction.response.edit_message(embed=embed, view=StreakView(self.cog, self.user_id))

    @discord.ui.button(label="Today's Goal", style=discord.ButtonStyle.secondary, emoji="🎯", row=2)
    async def goal_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        await interaction.response.edit_message(
            embed=embed, view=GoalsView(self.cog, self.user_id, user, mode="progress")
        )


class NoActiveSessionView(discord.ui.View):
    def __init__(self, cog: "Study", user_id: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Start Studying", style=discord.ButtonStyle.success, emoji="▶️", row=0)
    async def start_study_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import StartStudyModal
        await interaction.response.send_modal(StartStudyModal(self.cog.bot, self.user_id))

    @discord.ui.button(label="Start Pomodoro", style=discord.ButtonStyle.primary, emoji="🍅", row=0)
    async def start_pomo_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.today import QuickPomoModal
        await interaction.response.send_modal(QuickPomoModal(self.cog.bot, self.user_id))

    @discord.ui.button(label="Study History", style=discord.ButtonStyle.secondary, emoji="📜", row=0)
    async def history_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, sessions, page, total_pages = await self.cog._build_study_history_embed(self.user_id, page=0)
        view = StudyHistoryView(self.cog, self.user_id, sessions, page=page, total_pages=total_pages)
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Today's Goal", style=discord.ButtonStyle.secondary, emoji="🎯", row=0)
    async def goal_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=GoalsView(self.cog, self.user_id, user, mode="progress"),
        )

    @discord.ui.button(label="Streak", style=discord.ButtonStyle.secondary, emoji="🔥", row=0)
    async def streak_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog._build_streak_embed(self.user_id, interaction.user)
        await interaction.response.edit_message(content=None, embed=embed, view=StreakView(self.cog, self.user_id))


class EditGoalsModal(discord.ui.Modal, title="Edit Study Goals"):
    def __init__(self, cog: "Study", user_id: int, cur_default: int, *, mode: str = "view"):
        super().__init__(title="Edit Study Goals")
        self.cog = cog
        self.user_id = user_id
        self.mode = mode
        self.default_input = discord.ui.TextInput(
            label="Default Daily Goal (minutes, 5–720)",
            default=str(cur_default),
            max_length=4,
            required=True,
        )
        self.day_input = discord.ui.TextInput(
            label="Day Override (optional: mon..sun)",
            placeholder="e.g. sat or fri (leave blank to skip)",
            max_length=10,
            required=False,
        )
        self.day_mins_input = discord.ui.TextInput(
            label="Day Goal (0=rest, 5–720, or 'clear')",
            placeholder="0 for rest day, or 'clear' to use default",
            max_length=10,
            required=False,
        )
        self.add_item(self.default_input)
        self.add_item(self.day_input)
        self.add_item(self.day_mins_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your goals.", ephemeral=True)
            return
        try:
            def_mins = int((self.default_input.value or "").strip())
            if not (5 <= def_mins <= 720):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("❌ Default goal must be between **5** and **720** minutes.", ephemeral=True)
            return

        day_raw = (self.day_input.value or "").strip().lower()[:3]
        day_mins_raw = (self.day_mins_input.value or "").strip().lower()
        valid_days = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        day_msg = ""
        if day_raw:
            if day_raw not in valid_days:
                await interaction.response.send_message("❌ Day must be one of `mon`, `tue`, `wed`, `thu`, `fri`, `sat`, `sun`.", ephemeral=True)
                return
            if day_mins_raw in ("clear", "default", "none", ""):
                (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_day_goal(self.user_id, day_raw, None)))
                day_msg = f" • Cleared **{day_raw.capitalize()}** override"
            else:
                try:
                    d_mins = int(day_mins_raw)
                    if not (0 <= d_mins <= 720):
                        raise ValueError
                except ValueError:
                    await interaction.response.send_message("❌ Day override minutes must be **0** (rest day), **5–720**, or `clear`.", ephemeral=True)
                    return
                (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_day_goal(self.user_id, day_raw, d_mins)))
                day_msg = f" • **{day_raw.capitalize()}** set to {'Rest Day' if d_mins == 0 else fmt_mins(d_mins)}"

        (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_daily_goal(self.user_id, def_mins)))
        if self.mode == "progress":
            embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        else:
            embed, user = await self.cog._build_goals_view_embed(self.user_id)
        new_view = GoalsView(self.cog, self.user_id, user, mode=self.mode)
        await interaction.response.edit_message(
            content=f"✅ Default goal set to **{fmt_mins(def_mins)}**{day_msg}.",
            embed=embed,
            view=new_view,
        )


class StreakView(discord.ui.View):
    def __init__(self, cog: "Study", user_id: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id

    @discord.ui.button(label="Start Studying", style=discord.ButtonStyle.success, emoji="▶️", row=0)
    async def start_study_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your streak view.", ephemeral=True)
            return
        from views.forms import StartStudyModal
        await interaction.response.send_modal(StartStudyModal(self.cog.bot, self.user_id))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄", row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your streak view.", ephemeral=True)
            return
        embed = await self.cog._build_streak_embed(self.user_id, interaction.user)
        await interaction.response.edit_message(embed=embed, view=StreakView(self.cog, self.user_id))

    @discord.ui.button(label="Today's Goal", style=discord.ButtonStyle.primary, emoji="🎯", row=0)
    async def goal_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your streak view.", ephemeral=True)
            return
        embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        await interaction.response.edit_message(embed=embed, view=GoalsView(self.cog, self.user_id, user, mode="progress"))

    @discord.ui.button(label="Study History", style=discord.ButtonStyle.secondary, emoji="📜", row=0)
    async def history_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your streak view.", ephemeral=True)
            return
        embed, sessions, page, total_pages = await self.cog._build_study_history_embed(self.user_id, page=0)
        view = StudyHistoryView(self.cog, self.user_id, sessions, page=page, total_pages=total_pages)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Full Dashboard", style=discord.ButtonStyle.secondary, emoji="📊", row=0)
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your streak view.", ephemeral=True)
            return
        stats_cog = self.cog.bot.cogs.get("Stats")
        if not stats_cog or not hasattr(stats_cog, "_build_stats_embed"):
            await interaction.response.send_message("Stats cog unavailable.", ephemeral=True)
            return
        from cogs.stats import StatsDashboardView
        embed = await stats_cog._build_stats_embed(interaction, self.user_id)
        await interaction.response.edit_message(embed=embed, view=StatsDashboardView(stats_cog, self.user_id, active_tab="overview"))


class GoalsView(discord.ui.View):
    def __init__(self, cog: "Study", user_id: int, user_row: dict, *, mode: str = "view"):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.user_row = user_row or {}
        self.mode = mode
        self.progress_btn.style = discord.ButtonStyle.success if mode == "progress" else discord.ButtonStyle.secondary
        self.view_btn.style = discord.ButtonStyle.success if mode == "view" else discord.ButtonStyle.secondary
        adaptive_on = bool(self.user_row.get("adaptive_goals", 1))
        self.adaptive_btn.label = f"Adaptive: {'On' if adaptive_on else 'Off'}"
        has_overrides = any(
            self.user_row.get(f"goal_{k}") is not None
            for k in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        )
        self.clear_overrides_btn.disabled = not has_overrides

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your goals.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Today's Progress", style=discord.ButtonStyle.secondary, emoji="📊", row=0)
    async def progress_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        new_view = GoalsView(self.cog, self.user_id, user, mode="progress")
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)

    @discord.ui.button(label="All Goals", style=discord.ButtonStyle.secondary, emoji="🎯", row=0)
    async def view_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, user = await self.cog._build_goals_view_embed(self.user_id)
        new_view = GoalsView(self.cog, self.user_id, user, mode="view")
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)

    @discord.ui.button(label="Edit Goals", style=discord.ButtonStyle.primary, emoji="✏️", row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur_default = int(self.user_row.get("daily_goal_minutes") or 60)
        await interaction.response.send_modal(EditGoalsModal(self.cog, self.user_id, cur_default, mode=self.mode))

    @discord.ui.button(label="Adaptive: On", style=discord.ButtonStyle.secondary, emoji="🤖", row=0)
    async def adaptive_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur = bool(self.user_row.get("adaptive_goals", 1))
        new_val = not cur
        (await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_adaptive_goals(self.user_id, new_val)))
        if self.mode == "progress":
            embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        else:
            embed, user = await self.cog._build_goals_view_embed(self.user_id)
        new_view = GoalsView(self.cog, self.user_id, user, mode=self.mode)
        await interaction.response.edit_message(
            content=f"🤖 Adaptive goal suggestions turned **{'ON' if new_val else 'OFF'}**.",
            embed=embed,
            view=new_view,
        )

    @discord.ui.button(label="Clear Day Overrides", style=discord.ButtonStyle.danger, emoji="🧹", row=0)
    async def clear_overrides_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        for k in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
            (await self.cog.bot.db_worker.run(lambda dk=k: self.cog.bot.db.set_day_goal(self.user_id, dk, None)))
        if self.mode == "progress":
            embed, user = await self.cog._build_goals_progress_embed(self.user_id)
        else:
            embed, user = await self.cog._build_goals_view_embed(self.user_id)
        new_view = GoalsView(self.cog, self.user_id, user, mode=self.mode)
        await interaction.response.edit_message(
            content="🧹 Cleared all per-day goal overrides (all days now use your default goal).",
            embed=embed,
            view=new_view,
        )

    @discord.ui.button(label="Start Studying", style=discord.ButtonStyle.success, emoji="▶️", row=1)
    async def start_study_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import StartStudyModal
        await interaction.response.send_modal(StartStudyModal(self.cog.bot, self.user_id))

    @discord.ui.button(label="Streak", style=discord.ButtonStyle.secondary, emoji="🔥", row=1)
    async def streak_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.cog._build_streak_embed(self.user_id, interaction.user)
        await interaction.response.edit_message(content=None, embed=embed, view=StreakView(self.cog, self.user_id))

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.secondary, emoji="📊", row=1)
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        stats_cog = self.cog.bot.cogs.get("Stats")
        if stats_cog and hasattr(stats_cog, "_build_stats_embed"):
            from cogs.stats import StatsDashboardView
            embed = await stats_cog._build_stats_embed(interaction, self.user_id)
            await interaction.response.edit_message(
                content=None,
                embed=embed,
                view=StatsDashboardView(stats_cog, self.user_id, active_tab="overview"),
            )


# ─── Inactivity View ─────────────────────────────────────────────────────────

class InactivityView(discord.ui.View):
    def __init__(self, bot, user_id: int):
        super().__init__(timeout=30 * 60)
        self.bot = bot
        self.user_id = user_id
        self.responded = False
        self.message: discord.Message | None = None

    @discord.ui.button(label="Still studying!", style=discord.ButtonStyle.success, emoji="📚")
    async def still_studying(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.responded = True
        await interaction.response.edit_message(
            embed=discord.Embed(description="✅ Great, keep going! I'll check in again later.", color=0x57F287),
            view=None
        )
        self.stop()

    @discord.ui.button(label="Stop my session", style=discord.ButtonStyle.danger, emoji="⏹️")
    async def stop_session(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.responded = True
        study_cog = self.bot.cogs.get("Study")
        if study_cog:
            await study_cog._auto_stop_session(self.user_id, "Stopped via inactivity check")
        await interaction.response.edit_message(
            embed=discord.Embed(description="⏹️ Session stopped. Full rewards awarded!", color=0x57F287),
            view=None
        )
        self.stop()

    @discord.ui.button(label="15 more minutes", style=discord.ButtonStyle.secondary, emoji="⏰")
    async def snooze(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.responded = True
        await interaction.response.edit_message(
            embed=discord.Embed(description="⏰ Got it! I'll check again in 15 minutes.", color=0xFEE75C),
            view=None
        )
        self.stop()
        await asyncio.sleep(15 * 60)
        study_cog = self.bot.cogs.get("Study")
        if study_cog:
            session = (await self.bot.db_worker.run(lambda: self.bot.db.get_active_session(self.user_id)))
            if session:
                study_cog._start_inactivity_monitor(self.user_id)


# ─── Focus Rating View ────────────────────────────────────────────────────────

class SessionRatingView(discord.ui.View):
    def __init__(self, bot, user_id: int, session_id: int, break_mins: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.user_id = user_id
        self.session_id = session_id
        self.break_mins = break_mins
        self.message: discord.Message | None = None
        for rating in range(1, 6):
            label = f"{'⭐' * rating}"
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, row=0)
            btn.callback = self._make_callback(rating)
            self.add_item(btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This session rating belongs to another user.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except Exception:
                pass

    def _make_callback(self, rating: int):
        async def callback(interaction: discord.Interaction):
            (await self.bot.db_worker.run(lambda: self.bot.db.set_session_rating(self.session_id, rating)))
            label = STAR_LABELS.get(rating, "")
            embed = discord.Embed(
                title=f"{'⭐' * rating} Focus rated: {label}",
                description="Rating saved! This helps track your best study times. 📊",
                color=0x57F287
            )
            view = BreakSuggestionView(self.bot, self.user_id, self.break_mins)
            embed.set_footer(text=f"Suggested break: {self.break_mins} min")
            await interaction.response.edit_message(embed=embed, view=view)
            try:
                view.message = await interaction.original_response()
            except Exception:
                pass
            self.stop()
        return callback

    @discord.ui.button(label="Skip Rating", style=discord.ButtonStyle.secondary, emoji="⏭️", row=1)
    async def skip_rating_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = BreakSuggestionView(self.bot, self.user_id, self.break_mins)
        embed = discord.Embed(
            title="☕ Take a Break?",
            description=f"Suggested break: **{self.break_mins} min** — or pick a custom timer below.",
            color=0x5865F2,
        )
        await interaction.response.edit_message(embed=embed, view=view)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass
        self.stop()


class PostSessionNavView(discord.ui.View):
    def __init__(self, bot, user_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your view.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Start Another Session", style=discord.ButtonStyle.success, emoji="▶️", row=0)
    async def start_study_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import StartStudyModal
        await interaction.response.send_modal(StartStudyModal(self.bot, self.user_id))

    @discord.ui.button(label="Study History", style=discord.ButtonStyle.secondary, emoji="📜", row=0)
    async def history_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        study_cog = self.bot.cogs.get("Study")
        if study_cog:
            embed, sessions, page, total_pages = await study_cog._build_study_history_embed(self.user_id, page=0)
            view = StudyHistoryView(study_cog, self.user_id, sessions, page=page, total_pages=total_pages)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.secondary, emoji="📊", row=0)
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        stats_cog = self.bot.cogs.get("Stats")
        if stats_cog and hasattr(stats_cog, "_build_stats_embed"):
            from cogs.stats import StatsDashboardView
            embed = await stats_cog._build_stats_embed(interaction, self.user_id)
            await interaction.response.send_message(
                embed=embed,
                view=StatsDashboardView(stats_cog, self.user_id, active_tab="overview"),
                ephemeral=True,
            )


class BreakSuggestionView(discord.ui.View):
    def __init__(self, bot, user_id: int, suggested_mins: int):
        super().__init__(timeout=60)
        self.bot = bot
        self.user_id = user_id
        self.suggested_mins = suggested_mins
        self.message: discord.Message | None = None
        self.start_break.label = f"Suggested ({suggested_mins}m)"
        if suggested_mins == 5:
            self.remove_item(self.break_5_btn)
        elif suggested_mins == 10:
            self.remove_item(self.break_10_btn)
        elif suggested_mins == 15:
            self.remove_item(self.break_15_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This break timer belongs to another user.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except Exception:
                pass

    async def _start_break_for_mins(self, interaction: discord.Interaction, mins: int):
        fire_at = datetime.now(timezone.utc) + timedelta(seconds=mins * 60)
        rid = (await self.bot.db_worker.run(lambda: self.bot.db.add_reminder(self.user_id, "☕ Break over! Time to get back to studying.", fire_at)))
        self.bot._add_reminder_job({"id": rid, "user_id": self.user_id, "message": "☕ Break over!", "fire_at": fire_at})
        embed = discord.Embed(title=f"☕ Break timer started — {mins} min", description="I'll DM you when it's time!", color=0x57F287)
        await interaction.response.edit_message(embed=embed, view=PostSessionNavView(self.bot, self.user_id))
        self.stop()

    @discord.ui.button(label="Start break timer", style=discord.ButtonStyle.primary, emoji="☕", row=0)
    async def start_break(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._start_break_for_mins(interaction, self.suggested_mins)

    @discord.ui.button(label="5m", style=discord.ButtonStyle.secondary, emoji="⏱️", row=0)
    async def break_5_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._start_break_for_mins(interaction, 5)

    @discord.ui.button(label="10m", style=discord.ButtonStyle.secondary, emoji="⏱️", row=0)
    async def break_10_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._start_break_for_mins(interaction, 10)

    @discord.ui.button(label="15m", style=discord.ButtonStyle.secondary, emoji="⏱️", row=0)
    async def break_15_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._start_break_for_mins(interaction, 15)

    @discord.ui.button(label="No break needed", style=discord.ButtonStyle.secondary, row=0)
    async def no_break(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(view=PostSessionNavView(self.bot, self.user_id))
        self.stop()


async def setup(bot):
    await bot.add_cog(Study(bot))
