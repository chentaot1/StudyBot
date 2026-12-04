# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord import app_commands
from discord.ext import commands
import csv
import io
import zipfile
from datetime import datetime, timezone
import logging

from constants import EST, COLOR_SUCCESS, TZ_STR
from utils import fmt_date_us_from_iso, fmt_datetime_us_est, parse_stored

log = logging.getLogger("StudyBot.Export")


def make_csv(headers: list[str], rows: list[dict]) -> io.BytesIO:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return io.BytesIO(buf.getvalue().encode("utf-8"))


class Export(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="export", description="Download all your data as CSV files in a zip")
    async def export(self, interaction: discord.Interaction):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        await interaction.response.defer(ephemeral=True)

        uid = interaction.user.id

        # ── Sessions ──────────────────────────────────────────────────────────
        sessions = (await self.bot.db_worker.run(lambda: self.bot.db.get_all_sessions(uid)))
        session_rows = []
        for s in sessions:
            # Convert started_at to EST for readability
            try:
                started_utc = datetime.fromisoformat(s["started_at"]).replace(tzinfo=timezone.utc)
                started_est = fmt_datetime_us_est(started_utc, with_seconds=True)
            except Exception:
                started_est = s["started_at"]
            try:
                ended_utc = datetime.fromisoformat(s["ended_at"]).replace(tzinfo=timezone.utc)
                ended_est = fmt_datetime_us_est(ended_utc, with_seconds=True)
            except Exception:
                ended_est = s.get("ended_at", "")

            session_rows.append({
                "id": s["id"],
                "subject": s.get("subject") or "General",
                "tags": s.get("tags") or "",
                "started_at_est": started_est,
                "ended_at_est": ended_est,
                "duration_minutes": s.get("duration_minutes") or 0,
                "xp_earned": s.get("xp_earned") or 0,
                "points_earned": s.get("points_earned") or 0,
                "focus_rating": s.get("focus_rating") or "",
                "target_minutes": s.get("target_minutes") or "",
                "total_paused_seconds": s.get("total_paused_seconds") or 0,
                "notes": (s.get("notes") or "").replace("\n", " | "),
            })

        session_csv = make_csv(
            ["id","subject","tags","started_at_est","ended_at_est","duration_minutes","xp_earned","points_earned","focus_rating","target_minutes","total_paused_seconds","notes"],
            session_rows
        )

        # ── Session segments ──────────────────────────────────────────────────
        segments = (await self.bot.db_worker.run(lambda: self.bot.db.get_all_session_segments(uid)))
        segment_rows = []
        for seg in segments:
            try:
                seg_started_utc = datetime.fromisoformat(seg["started_at"]).replace(tzinfo=timezone.utc)
                seg_started_est = fmt_datetime_us_est(seg_started_utc, with_seconds=True)
            except Exception:
                seg_started_est = seg.get("started_at") or ""
            try:
                seg_ended_utc = datetime.fromisoformat(seg["ended_at"]).replace(tzinfo=timezone.utc)
                seg_ended_est = fmt_datetime_us_est(seg_ended_utc, with_seconds=True)
            except Exception:
                seg_ended_est = seg.get("ended_at") or ""
            segment_rows.append({
                "id": seg["id"],
                "session_id": seg["session_id"],
                "subject": seg.get("subject") or "General",
                "tags": seg.get("tags") or "",
                "started_at_est": seg_started_est,
                "ended_at_est": seg_ended_est,
                "duration_minutes": seg.get("duration_minutes") or 0,
            })
        segment_csv = make_csv(
            ["id", "session_id", "subject", "tags", "started_at_est", "ended_at_est", "duration_minutes"],
            segment_rows,
        )

        # ── Tasks ─────────────────────────────────────────────────────────────
        tasks = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_tasks(uid, include_done=True)))
        task_rows = []
        for t in tasks:
            task_rows.append({
                "id": t["id"],
                "title": t["title"],
                "description": t.get("description") or "",
                "points": t["points"],
                "priority": t["priority"],
                "project": t.get("project_name") or "",
                "is_review": "yes" if t.get("is_review") else "no",
                "review_interval_days": t.get("review_interval") or "",
                "due_date": fmt_date_us_from_iso(t["due_date"]) if t.get("due_date") else "",
                "completed": "yes" if t["completed"] else "no",
                "completed_at": fmt_date_us_from_iso((t.get("completed_at") or "")[:10]) if t.get("completed_at") else "",
                "created_at": fmt_date_us_from_iso((t.get("created_at") or "")[:10]) if t.get("created_at") else "",
            })

        task_csv = make_csv(
            ["id","title","description","points","priority","project","is_review","review_interval_days","due_date","completed","completed_at","created_at"],
            task_rows
        )

        # ── Projects ──────────────────────────────────────────────────────────
        projects = (await self.bot.db_worker.run(lambda: self.bot.db.get_projects(uid, include_done=True)))
        project_rows = []
        for p in projects:
            project_rows.append({
                "id": p["id"],
                "name": p["name"],
                "description": p.get("description") or "",
                "due_date": fmt_date_us_from_iso(p["due_date"]) if p.get("due_date") else "",
                "completed": "yes" if p.get("completed") else "no",
                "created_at": fmt_date_us_from_iso((p.get("created_at") or "")[:10]) if p.get("created_at") else "",
            })
        project_csv = make_csv(
            ["id", "name", "description", "due_date", "completed", "created_at"],
            project_rows,
        )

        # ── Schedule ──────────────────────────────────────────────────────────
        schedule_blocks = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_schedule(uid)))
        schedule_rows = []
        for b in schedule_blocks:
            schedule_rows.append({
                "id": b["id"],
                "subject": b.get("subject") or "",
                "days_of_week": b.get("days_of_week") or "",
                "hour": b.get("hour", 0),
                "minute": b.get("minute", 0),
                "duration_minutes": b.get("duration_minutes", 0),
                "timezone": b.get("timezone") or TZ_STR,
            })
        schedule_csv = make_csv(
            ["id", "subject", "days_of_week", "hour", "minute", "duration_minutes", "timezone"],
            schedule_rows,
        )

        # ── Reminders ─────────────────────────────────────────────────────────
        reminders = (await self.bot.db_worker.run(lambda: self.bot.db.get_user_reminders(uid)))
        reminder_rows = []
        for r in reminders:
            raw_fa = r.get("fire_at") or ""
            try:
                fa_disp = fmt_datetime_us_est(
                    parse_stored(raw_fa).replace(tzinfo=timezone.utc), with_seconds=True
                )
            except Exception:
                fa_disp = raw_fa[:19] if raw_fa else ""
            reminder_rows.append({
                "id": r["id"],
                "message": (r.get("message") or "").replace("\n", " | "),
                "fire_at_est": fa_disp,
            })
        reminder_csv = make_csv(["id", "message", "fire_at_est"], reminder_rows)

        # ── Point transactions ────────────────────────────────────────────────
        transactions = (await self.bot.db_worker.run(lambda: self.bot.db.get_point_history(uid, limit=10000)))
        tx_rows = []
        for tx in reversed(transactions):
            raw_ca = tx.get("created_at") or ""
            try:
                ca_disp = fmt_datetime_us_est(
                    parse_stored(raw_ca).replace(tzinfo=timezone.utc), with_seconds=True
                )
            except Exception:
                ca_disp = raw_ca[:19] if raw_ca else ""
            tx_rows.append({
                "id": tx["id"],
                "delta": tx["delta"],
                "reason": tx.get("reason") or "",
                "created_at": ca_disp,
            })

        tx_csv = make_csv(["id","delta","reason","created_at"], tx_rows)

        # ── Redemptions ───────────────────────────────────────────────────────
        redemptions = (await self.bot.db_worker.run(lambda: self.bot.db.get_all_redemptions(uid)))
        redemption_rows = []
        for r in redemptions:
            raw_r = r.get("redeemed_at") or ""
            try:
                r_disp = fmt_datetime_us_est(
                    parse_stored(raw_r).replace(tzinfo=timezone.utc), with_seconds=True
                )
            except Exception:
                r_disp = raw_r[:19] if raw_r else ""
            redemption_rows.append({
                "id": r["id"],
                "reward_name": r["reward_name"],
                "cost": r["cost"],
                "redeemed_at": r_disp,
            })
        redemption_csv = make_csv(["id","reward_name","cost","redeemed_at"], redemption_rows)

        # ── Check-ins ─────────────────────────────────────────────────────────
        checkins = (await self.bot.db_worker.run(lambda: self.bot.db.get_checkin_history(uid, days=365)))
        checkin_rows = []
        for c in checkins:
            checkin_rows.append({
                "date": fmt_date_us_from_iso(c["date"]),
                "studied": "yes" if c["studied"] else "no",
                "note": (c.get("note") or "").replace("\n", " | "),
            })
        checkin_csv = make_csv(["date","studied","note"], checkin_rows)

        # ── Badges ────────────────────────────────────────────────────────────
        badges = (await self.bot.db_worker.run(lambda: self.bot.db.get_badges(uid)))
        badge_rows = []
        for b in badges:
            raw_e = b.get("earned_at") or ""
            try:
                e_disp = fmt_datetime_us_est(
                    parse_stored(raw_e).replace(tzinfo=timezone.utc), with_seconds=True
                ) if raw_e else ""
            except Exception:
                e_disp = raw_e or ""
            badge_rows.append({"badge_key": b["badge_key"], "tier": b["tier"], "earned_at": e_disp})
        badge_csv = make_csv(["badge_key", "tier", "earned_at"], badge_rows)

        # ── Gacha ────────────────────────────────────────────────────────────
        gacha = (await self.bot.db_worker.run(lambda: self.bot.db.get_gacha_history(uid, limit=10000)))
        gacha_rows = []
        for g in gacha:
            raw_g = g.get("created_at") or ""
            try:
                g_disp = fmt_datetime_us_est(
                    parse_stored(raw_g).replace(tzinfo=timezone.utc), with_seconds=True
                )
            except Exception:
                g_disp = raw_g or ""
            gacha_rows.append({
                "tier": g["tier"], "cost_coins": g["cost_coins"], "result_pts": g["result_pts"],
                "is_jackpot": g.get("is_jackpot", 0), "created_at": g_disp,
            })
        gacha_csv = make_csv(["tier", "cost_coins", "result_pts", "is_jackpot", "created_at"], gacha_rows)

        # ── Pack into zip ─────────────────────────────────────────────────────
        zip_buf = io.BytesIO()
        now_str = datetime.now(EST).strftime("%m%d%Y_%H%M")
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"sessions_{now_str}.csv", session_csv.getvalue())
            zf.writestr(f"session_segments_{now_str}.csv", segment_csv.getvalue())
            zf.writestr(f"tasks_{now_str}.csv", task_csv.getvalue())
            zf.writestr(f"projects_{now_str}.csv", project_csv.getvalue())
            zf.writestr(f"schedule_{now_str}.csv", schedule_csv.getvalue())
            zf.writestr(f"reminders_{now_str}.csv", reminder_csv.getvalue())
            zf.writestr(f"transactions_{now_str}.csv", tx_csv.getvalue())
            zf.writestr(f"redemptions_{now_str}.csv", redemption_csv.getvalue())
            zf.writestr(f"checkins_{now_str}.csv", checkin_csv.getvalue())
            zf.writestr(f"badges_{now_str}.csv", badge_csv.getvalue())
            zf.writestr(f"gacha_{now_str}.csv", gacha_csv.getvalue())
        zip_buf.seek(0)

        embed = discord.Embed(
            title="💾 Data Export Ready",
            description="Your StudyBot data — open in Excel, Google Sheets, or Notion.",
            color=COLOR_SUCCESS
        )
        embed.add_field(name="📚 Sessions", value=str(len(session_rows)), inline=True)
        embed.add_field(name="🔀 Segments", value=str(len(segment_rows)), inline=True)
        embed.add_field(name="✅ Tasks", value=str(len(task_rows)), inline=True)
        embed.add_field(name="📁 Projects", value=str(len(project_rows)), inline=True)
        embed.add_field(name="📅 Schedule", value=str(len(schedule_rows)), inline=True)
        embed.add_field(name="⏰ Reminders", value=str(len(reminder_rows)), inline=True)
        embed.add_field(name="💰 Transactions", value=str(len(tx_rows)), inline=True)
        embed.add_field(name="🎁 Redemptions", value=str(len(redemption_rows)), inline=True)
        embed.add_field(name="📋 Check-ins", value=str(len(checkin_rows)), inline=True)
        embed.add_field(name="🏅 Badges", value=str(len(badge_rows)), inline=True)
        embed.add_field(name="🎰 Gacha Pulls", value=str(len(gacha_rows)), inline=True)
        embed.set_footer(text=f"Exported {fmt_datetime_us_est(datetime.now(EST))}")

        await interaction.followup.send(
            embed=embed,
            file=discord.File(zip_buf, filename=f"studybot_export_{now_str}.zip"),
            view=ExportCompleteView(self.bot, uid),
            ephemeral=True,
        )


class ExportCompleteView(discord.ui.View):
    def __init__(self, bot, user_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your export.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Stats Dashboard", emoji="📊", style=discord.ButtonStyle.primary, row=0)
    async def stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        stats_cog = self.bot.cogs.get("Stats")
        if not stats_cog or not hasattr(stats_cog, "_build_stats_embed"):
            await interaction.response.send_message("Stats cog unavailable.", ephemeral=True)
            return
        from cogs.stats import StatsDashboardView
        embed = await stats_cog._build_stats_embed(interaction, self.user_id)
        await interaction.response.send_message(
            embed=embed,
            view=StatsDashboardView(stats_cog, self.user_id, active_tab="overview"),
            ephemeral=True,
        )

    @discord.ui.button(label="Study History", emoji="📜", style=discord.ButtonStyle.secondary, row=0)
    async def history_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        study_cog = self.bot.cogs.get("Study")
        if not study_cog or not hasattr(study_cog, "_build_study_history_embed"):
            await interaction.response.send_message("Study cog unavailable.", ephemeral=True)
            return
        from cogs.study import StudyHistoryView
        embed, sessions, page, total_pages = await study_cog._build_study_history_embed(self.user_id, page=0)
        view = StudyHistoryView(study_cog, self.user_id, sessions, page=page, total_pages=total_pages)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @discord.ui.button(label="Profile", emoji="👤", style=discord.ButtonStyle.secondary, row=0)
    async def profile_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        profile_cog = self.bot.cogs.get("Profile")
        if not profile_cog or not hasattr(profile_cog, "_build_profile_embed"):
            await interaction.response.send_message("Profile cog unavailable.", ephemeral=True)
            return
        from cogs.profile import ProfileView
        embed = await profile_cog._build_profile_embed(interaction.user)
        await interaction.response.send_message(
            embed=embed,
            view=ProfileView(profile_cog, self.user_id, interaction.user),
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Export(bot))