# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord.ext import commands
from discord import app_commands
import logging

from datetime import timezone

from utils import parse_stored
from constants import EST, COLOR_GOLD, BADGE_UNLOCK_POINTS

log = logging.getLogger("StudyBot.Badges")

BADGE_REGISTRY = {
    # Raid badges
    "boss_slayer":   {"name": "Boss Slayer",   "cat": "Raid",       "tiers": [1, 4, 10, 20, 35], "desc": "Participate in raid boss kills"},
    "the_mvp":       {"name": "The MVP",       "cat": "Raid",       "tiers": [5],                "desc": "Finish on the podium 5 times"},
    "vanguard":      {"name": "Vanguard",       "cat": "Raid",      "tiers": [25000],            "desc": "Deal 25,000 total raid damage"},
    "valiant_pity":  {"name": "Valiant Pity",   "cat": "Raid",      "tiers": [3],                "desc": "Receive the +1c pity prize 3 times (top damage when boss escapes)"},

    # Social badges
    "squad_player":  {"name": "Squad Player",  "cat": "Social",     "tiers": [5, 15, 35, 60, 100], "desc": "Join Group Pomodoros"},
    "squad_leader":  {"name": "Squad Leader",  "cat": "Social",     "tiers": [5, 20, 50, 100],     "desc": "Host Group Pomodoros"},
    "motivator":     {"name": "Motivator",     "cat": "Social",     "tiers": [50],                 "desc": "Send 50 Cheers"},
    "sponsor":       {"name": "Sponsor",       "cat": "Social",     "tiers": [3],                  "desc": "Send 3 Study Bounties"},
    "the_beacon":    {"name": "The Beacon",    "cat": "Social",     "tiers": [3],                  "desc": "Activate 3 Beacons"},

    # Persistence badges
    "streak_master": {"name": "Streak Master", "cat": "Persistence","tiers": [7, 30, 100, 365],   "desc": "Maintain study streaks"},
    "marathoner":    {"name": "Marathoner",    "cat": "Persistence","tiers": [120, 240, 480],      "desc": "Single session milestones (mins)"},
    "centurion":     {"name": "Centurion",     "cat": "Persistence","tiers": [6000],               "desc": "Study 100 total hours"},
    "the_scholar_b": {"name": "The Scholar",   "cat": "Persistence","tiers": [100],                "desc": "Complete 100 SRS reviews"},
    "deep_roots":    {"name": "Deep Roots",    "cat": "Persistence","tiers": [5],                  "desc": "Complete 5 SRS reviews at a 30+ day interval"},
    "review_streak": {"name": "Review Streak", "cat": "Persistence","tiers": [7],                  "desc": "Complete at least one SRS review for 7 consecutive days"},

    # Time/Vibes badges
    "night_owl":     {"name": "Night Owl",     "cat": "Vibes",      "tiers": [6000],  "desc": "100 hours studying 10PM-5AM"},
    "early_bird":    {"name": "Early Bird",    "cat": "Vibes",      "tiers": [50],    "desc": "50 sessions started 5-7AM"},
    "weekend_warrior":{"name":"Weekend Warrior","cat": "Vibes",     "tiers": [3000],  "desc": "50 weekend hours"},
    "the_phantom":   {"name": "The Phantom",   "cat": "Vibes",      "tiers": [6000],  "desc": "Study 100 hours while Ghost Mode is enabled"},

    # Economy badges
    "the_mint":      {"name": "The Mint",      "cat": "Economy",    "tiers": [100000],            "desc": "Convert 100,000 pts (excl. gacha)"},
    "the_broker":    {"name": "The Broker",    "cat": "Economy",    "tiers": [7],                 "desc": "Convert for 7 consecutive days"},
    "the_stimulus":  {"name": "The Stimulus",  "cat": "Economy",    "tiers": [50],                "desc": "Spend 50c lifetime"},
    "the_whale":     {"name": "The Whale",     "cat": "Economy",    "tiers": [1],                 "desc": "Hit the coin cap"},
    "jackpot":       {"name": "Jackpot",       "cat": "Economy",    "tiers": [1],                 "desc": "Pull the Gold Gacha jackpot"},
    "degenerate_gambler": {"name": "Degenerate Gambler", "cat": "Economy", "tiers": [10],          "desc": "Use the gacha 10 times"},
    "calculated_risk": {"name": "Calculated Risk", "cat": "Economy", "tiers": [1],                 "desc": "Make a shop purchase that leaves you with exactly 0 coins"},
    "venture_capitalist": {"name": "Venture Capitalist", "cat": "Economy", "tiers": [5000],        "desc": "Earn 5,000 study points from bounty payouts"},

    # Legacy badges
    "initiate":      {"name": "Initiate",      "cat": "Legacy",     "tiers": [1],    "desc": "Reach Prestige 1"},
    "veteran":       {"name": "Veteran",       "cat": "Legacy",     "tiers": [1],    "desc": "Reach Prestige 3"},
    "legend":        {"name": "Legend",         "cat": "Legacy",     "tiers": [1],    "desc": "Reach Prestige 5"},
    "perfect_year":  {"name": "Perfect Year",  "cat": "Legacy",     "tiers": [1],    "desc": "Hit Godslayer 8k mins in 4 consecutive seasons"},
}

BADGE_EMOJIS = {
    "Raid": "⚔️", "Social": "📣", "Persistence": "🔥",
    "Vibes": "🌙", "Economy": "💰", "Legacy": "🏆",
}


class Badges(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _try_award(self, user_id: int, badge_key: str, tier: int = 1) -> bool:
        if (await self.bot.db_worker.run(lambda: self.bot.db.award_badge(user_id, badge_key, tier))):
            info = BADGE_REGISTRY.get(badge_key, {})
            name = info.get("name", badge_key)
            cat = info.get("cat", "")
            emoji = BADGE_EMOJIS.get(cat, "🏅")

            (await self.bot.db_worker.run(lambda: self.bot.db.add_points(
                user_id,
                BADGE_UNLOCK_POINTS,
                reason=f"Badge: {name}" + (f" (T{tier})" if tier > 1 else ""),
            )))

            if (await self.bot.db_worker.run(lambda: self.bot.db.get_dm_enabled(user_id, "badge_unlocks"))):
                (await self.bot.db_worker.run(lambda: self.bot.db.enqueue_outbox(
                    target_type="user",
                    target_id=int(user_id),
                    kind="badge_unlock",
                    dedupe_key=f"badge_unlock:{user_id}:{badge_key}:{tier}",
                    settings_key="badge_unlocks",
                    embed={
                        "title": f"{emoji} Badge Unlocked!",
                        "description": f"**{name}**" + (f" (Tier {tier})" if tier > 1 else ""),
                        "color": int(COLOR_GOLD),
                        "fields": [
                            {
                                "name": "Reward",
                                "value": f"💎 **+{BADGE_UNLOCK_POINTS:,}** study points",
                                "inline": False,
                            },
                            {"name": "Category", "value": cat, "inline": True},
                            {
                                "name": "Description",
                                "value": info.get("desc", ""),
                                "inline": True,
                            },
                        ],
                        "footer": "Use /badges to see all your badges!",
                    },
                )))
            return True
        return False

    async def check_session_badges(self, user_id: int, session: dict):
        """Called after a study session ends."""
        minutes = session.get("duration_minutes", 0)
        if minutes < 20:
            return

        # Marathoner
        for tier_mins in [120, 240, 480]:
            if minutes >= tier_mins:
                await self._try_award(user_id, "marathoner", tier_mins)

        # Centurion (100 total hours)
        total = (await self.bot.db_worker.run(lambda: self.bot.db.get_total_study_minutes(user_id)))
        if total >= 6000:
            await self._try_award(user_id, "centurion", 6000)

        # Streak Master
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(user_id)))
        if user:
            streak = user["streak"]
            for tier_days in [7, 30, 100, 365]:
                if streak >= tier_days:
                    await self._try_award(user_id, "streak_master", tier_days)

        # Night Owl (10PM-5AM)
        started = parse_stored(session["started_at"])
        started_est = started.replace(tzinfo=timezone.utc).astimezone(EST)
        hour = started_est.hour
        if hour >= 22 or hour < 5:
            progress = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "night_owl", minutes)))
            if progress >= 6000:
                await self._try_award(user_id, "night_owl", 6000)

        # Early Bird (5-7AM)
        if 5 <= hour < 7:
            progress = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "early_bird", 1)))
            if progress >= 50:
                await self._try_award(user_id, "early_bird", 50)

        # Weekend Warrior
        day_of_week = started_est.weekday()
        if day_of_week >= 5:
            progress = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "weekend_warrior", minutes)))
            if progress >= 3000:
                await self._try_award(user_id, "weekend_warrior", 3000)

        # The Phantom (Ghost Mode hours)
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(user_id)))
        if user and user.get("ghost_mode"):
            progress = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "the_phantom", minutes)))
            if progress >= 6000:
                await self._try_award(user_id, "the_phantom", 6000)

    async def check_social_badges(self, user_id: int):
        cheers = (await self.bot.db_worker.run(lambda: self.bot.db.get_cheers_sent(user_id)))
        if cheers >= 50:
            await self._try_award(user_id, "motivator", 50)

    async def check_economy_badges(self, user_id: int):
        user = (await self.bot.db_worker.run(lambda: self.bot.db.get_user(user_id)))
        if not user:
            return

        converted = user.get("total_converted_pts", 0)
        if converted >= 100000:
            await self._try_award(user_id, "the_mint", 100000)

        coins = user.get("coins", 0)
        cap = (await self.bot.db_worker.run(lambda: self.bot.db.get_coin_cap(user_id)))
        if coins >= cap:
            await self._try_award(user_id, "the_whale", 1)

        if (await self.bot.db_worker.run(lambda: self.bot.db.has_gold_jackpot(user_id))):
            await self._try_award(user_id, "jackpot", 1)

        broker_streak = int((await self.bot.db_worker.run(lambda: self.bot.db.get_badge_progress(user_id, "the_broker_streak"))))
        if broker_streak >= 7:
            await self._try_award(user_id, "the_broker", 7)

        spent = int(user.get("total_coins_spent") or 0)
        if spent >= 50:
            await self._try_award(user_id, "the_stimulus", 50)

    async def check_prestige_badges(self, user_id: int):
        p = (await self.bot.db_worker.run(lambda: self.bot.db.get_prestige(user_id)))
        if p >= 1:
            await self._try_award(user_id, "initiate", 1)
        if p >= 3:
            await self._try_award(user_id, "veteran", 1)
        if p >= 5:
            await self._try_award(user_id, "legend", 1)

    async def check_srs_badges(self, user_id: int):
        total_progress = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "the_scholar_b", 1)))
        if total_progress >= 100:
            await self._try_award(user_id, "the_scholar_b", 100)

    async def check_srs_review_badges(self, user_id: int, *, interval_before_days: int | None = None):
        """Call once per completed SRS review task."""
        await self.check_srs_badges(user_id)

        if interval_before_days is not None and interval_before_days >= 30:
            n = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "deep_roots", 1))))
            if n >= 5:
                await self._try_award(user_id, "deep_roots", 5)

        # Review streak (EST day)
        from datetime import datetime
        last = (await self.bot.db_worker.run(lambda: self.bot.db.get_setting(user_id, "review_streak_last_date", "")))
        today = datetime.now(EST).date().isoformat()
        if last == today:
            return
        if last:
            try:
                from datetime import timedelta
                y = (datetime.now(EST).date() - timedelta(days=1)).isoformat()
                prev_ok = (last == y)
            except Exception:
                prev_ok = False
        else:
            prev_ok = False
        cur = int((await self.bot.db_worker.run(lambda: self.bot.db.get_setting(user_id, "review_streak_count", "0"))) or 0)
        cur = (cur + 1) if prev_ok else 1
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(user_id, "review_streak_last_date", today)))
        (await self.bot.db_worker.run(lambda: self.bot.db.set_setting(user_id, "review_streak_count", str(cur))))
        if cur >= 7:
            await self._try_award(user_id, "review_streak", 7)

    async def check_raid_badges(self, user_id: int, boss: dict):
        if boss.get("killed"):
            progress = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "boss_slayer", 1)))
            for t in [1, 4, 10, 20, 35]:
                if progress >= t:
                    await self._try_award(user_id, "boss_slayer", t)

    async def check_vanguard_badge(self, user_id: int, total_raw_damage: int):
        if total_raw_damage >= 25000:
            await self._try_award(user_id, "vanguard", 25000)

    async def check_mvp_podium_finish(self, user_id: int):
        """Call once per raid podium placement (top 3 damage when a boss cycle resolves or is slain)."""
        n = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "the_mvp", 1))))
        if n >= 5:
            await self._try_award(user_id, "the_mvp", 5)

    async def check_sponsor_badge(self, user_id: int):
        n = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "sponsor", 1))))
        if n >= 3:
            await self._try_award(user_id, "sponsor", 3)

    async def check_beacon_badge(self, user_id: int):
        n = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "the_beacon", 1))))
        if n >= 3:
            await self._try_award(user_id, "the_beacon", 3)

    async def check_squad_badges_after_group_complete(self, host_id: int, member_user_ids: list[int]):
        """One completed Group Pomodoro session (all cycles done)."""
        for uid in set(member_user_ids):
            p = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(uid, "squad_player", 1))))
            for t in (5, 15, 35, 60, 100):
                if p >= t:
                    await self._try_award(uid, "squad_player", t)
        h = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(host_id, "squad_leader", 1))))
        for t in (5, 20, 50, 100):
            if h >= t:
                await self._try_award(host_id, "squad_leader", t)

    async def check_valiant_pity_badge(self, user_id: int):
        n = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "valiant_pity", 1))))
        if n >= 3:
            await self._try_award(user_id, "valiant_pity", 3)

    async def check_deg_gambler_badge(self, user_id: int):
        n = int((await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "degenerate_gambler", 1))))
        if n >= 10:
            await self._try_award(user_id, "degenerate_gambler", 10)

    async def check_calculated_risk_badge(self, user_id: int):
        await self._try_award(user_id, "calculated_risk", 1)

    async def check_venture_capitalist_badge(self, user_id: int, *, bounty_points: int):
        if bounty_points <= 0:
            return
        total = (await self.bot.db_worker.run(lambda: self.bot.db.increment_badge_progress(user_id, "venture_capitalist", bounty_points)))
        if total >= 5000:
            await self._try_award(user_id, "venture_capitalist", 5000)

    async def _build_badges_embed(self, uid: int, *, category: str | None = None) -> tuple[discord.Embed | None, list[dict], list[str]]:
        earned = (await self.bot.db_worker.run(lambda: self.bot.db.get_badges(uid)))
        if not earned:
            return None, [], []

        highest_by_key: dict[str, dict] = {}
        for b in earned:
            key = b["badge_key"]
            if key not in highest_by_key or int(b.get("tier") or 1) > int(highest_by_key[key].get("tier") or 1):
                highest_by_key[key] = b

        by_cat: dict[str, list[str]] = {}
        for key, b in highest_by_key.items():
            info = BADGE_REGISTRY.get(key, {})
            cat = info.get("cat", "Unknown")
            if category and cat != category:
                continue
            by_cat.setdefault(cat, [])
            name = info.get("name", key)
            tier_str = f" (T{b['tier']})" if int(b.get("tier") or 1) > 1 else ""
            by_cat[cat].append(f"**{name}**{tier_str}")

        title_suffix = f" — {category}" if category else ""
        embed = discord.Embed(
            title=f"🏅 Your Badges{title_suffix}",
            description=f"**{len(highest_by_key)}/{len(BADGE_REGISTRY)}** unique badges unlocked",
            color=COLOR_GOLD,
        )
        if by_cat:
            for cat, badges in by_cat.items():
                emoji = BADGE_EMOJIS.get(cat, "🏅")
                embed.add_field(name=f"{emoji} {cat}", value="\n".join(badges), inline=True)
        elif category:
            embed.add_field(name=f"{BADGE_EMOJIS.get(category, '🏅')} {category}", value="_No badges earned in this category yet._", inline=False)

        featured = (await self.bot.db_worker.run(lambda: self.bot.db.get_featured_badges(uid)))
        if featured:
            feat_names = [BADGE_REGISTRY.get(fk, {}).get("name", fk) for fk in featured]
            embed.set_footer(text=f"Featured: {', '.join(feat_names)}")
        else:
            embed.set_footer(text="Select up to 3 badges below to feature on your /profile!")

        return embed, list(highest_by_key.values()), featured

    async def _build_badge_progress_embed(self, uid: int, *, category: str | None = None) -> tuple[discord.Embed, list[dict], list[str]]:
        def _snap():
            db = self.bot.db
            user = db.get_user(uid) or {}
            earned = db.get_badges(uid)
            prog = db.get_all_badge_progress(uid)
            featured = db.get_featured_badges(uid)
            total_mins = db.get_total_study_minutes(uid)
            cheers_sent = db.get_cheers_sent(uid)
            total_raid_dmg = db.get_user_total_raid_damage(uid)
            rev_streak = int(db.get_setting(uid, "review_streak_count", "0") or 0)
            return user, earned, prog, featured, total_mins, cheers_sent, total_raid_dmg, rev_streak

        user, earned, prog, featured, total_mins, cheers_sent, total_raid_dmg, rev_streak = (
            await self.bot.db_worker.run(_snap)
        )
        highest_by_key: dict[str, dict] = {}
        earned_tiers: dict[str, set[int]] = {}
        for b in earned:
            key = b["badge_key"]
            t = int(b.get("tier") or 1)
            earned_tiers.setdefault(key, set()).add(t)
            if key not in highest_by_key or t > int(highest_by_key[key].get("tier") or 1):
                highest_by_key[key] = b

        def _current_val(key: str) -> int:
            if key == "vanguard":
                return int(total_raid_dmg)
            if key == "motivator":
                return int(cheers_sent)
            if key == "streak_master":
                return int(max(user.get("streak") or 0, user.get("longest_streak") or 0))
            if key == "centurion":
                return int(total_mins)
            if key == "review_streak":
                return int(rev_streak)
            if key == "the_mint":
                return int(user.get("total_converted_pts") or 0)
            if key == "the_broker":
                return int(prog.get("the_broker_streak", 0))
            if key == "the_stimulus":
                return int(user.get("total_coins_spent") or 0)
            if key in ("initiate", "veteran", "legend"):
                return int(user.get("prestige") or 0)
            return int(prog.get(key, 0))

        by_cat: dict[str, list[str]] = {}
        for key, info in BADGE_REGISTRY.items():
            cat = info.get("cat", "Unknown")
            if category and cat != category:
                continue
            by_cat.setdefault(cat, [])
            tiers = info.get("tiers") or [1]
            unlocked = earned_tiers.get(key, set())
            next_tier = next((t for t in tiers if t not in unlocked), None)
            name = info.get("name", key)
            desc = info.get("desc", "")
            if next_tier is None:
                t_label = f" (T{max(tiers)})" if len(tiers) > 1 else ""
                by_cat[cat].append(f"✅ **{name}**{t_label} — _{desc}_")
            else:
                cur = _current_val(key)
                if key in ("initiate", "veteran", "legend"):
                    req_p = {"initiate": 1, "veteran": 3, "legend": 5}[key]
                    by_cat[cat].append(f"⏳ **{name}** (`{cur}/{req_p}`) — _{desc}_")
                elif next_tier > 1:
                    by_cat[cat].append(f"⏳ **{name}** (`{cur:,}/{next_tier:,}`) — _{desc}_")
                else:
                    by_cat[cat].append(f"🔒 **{name}** — _{desc}_")

        title_suffix = f" — {category}" if category else ""
        embed = discord.Embed(
            title=f"📈 Badge Catalog & Progress{title_suffix}",
            description=f"**{len(highest_by_key)}/{len(BADGE_REGISTRY)}** unique badges unlocked",
            color=COLOR_GOLD,
        )
        for cat, lines in by_cat.items():
            emoji = BADGE_EMOJIS.get(cat, "🏅")
            embed.add_field(name=f"{emoji} {cat}", value="\n".join(lines)[:1024], inline=False)
        embed.set_footer(text=f"Each badge tier unlock awards +{BADGE_UNLOCK_POINTS:,} study points!")
        return embed, list(highest_by_key.values()), featured

    @app_commands.command(name="badges", description="View your earned badges and progress")
    async def badges_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (badges) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name)))
        embed, unique_earned, featured = await self._build_badges_embed(uid)
        if not embed:
            view = BadgesView(self, uid, [], [], active_tab="earned")
            await interaction.response.send_message(
                "You haven't earned any badges yet! Click **📈 Progress** below to view all badges and your live progress. 🏅",
                view=view,
                ephemeral=True,
            )
            return
        view = BadgesView(self, uid, unique_earned, featured, active_tab="earned")
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    badges_group = app_commands.Group(name="badge", description="Badge management")

    @badges_group.command(name="progress", description="View all badges and your progress toward unlocking them")
    async def badge_progress_cmd(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (badges) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(uid, interaction.user.display_name))
        embed, unique_earned, featured = await self._build_badge_progress_embed(uid)
        view = BadgesView(self, uid, unique_earned, featured, active_tab="progress")
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @badges_group.command(name="featured", description="Set your 3 featured profile badges")
    @app_commands.describe(
        badge1="First badge (pick from your earned badges)",
        badge2="Second badge (optional)",
        badge3="Third badge (optional)"
    )
    async def set_featured(self, interaction: discord.Interaction,
                           badge1: str, badge2: str = "", badge3: str = ""):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (badges) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        keys = [k for k in [badge1, badge2, badge3] if k]
        earned = (await self.bot.db_worker.run(lambda: self.bot.db.get_badges(uid)))
        earned_keys = {b["badge_key"] for b in earned}

        seen = set()
        valid = []
        for k in keys:
            if k in earned_keys and k not in seen:
                valid.append(k)
                seen.add(k)
        if not valid:
            await interaction.response.send_message("You haven't earned any of those badges yet. Use `/badges` to see what you've unlocked.", ephemeral=True)
            return

        (await self.bot.db_worker.run(lambda: self.bot.db.set_featured_badges(uid, valid)))
        names = [BADGE_REGISTRY.get(k, {}).get("name", k) for k in valid]
        embed, unique_earned, featured = await self._build_badges_embed(uid)
        view = BadgesView(self, uid, unique_earned, featured, active_tab="earned")
        await interaction.response.send_message(
            f"Featured badges set: **{', '.join(names)}**",
            embed=embed,
            view=view,
            ephemeral=True
        )

    @badges_group.command(name="clear", description="Remove all your featured badges")
    async def clear_featured(self, interaction: discord.Interaction):
        if getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id):
            await interaction.response.send_message("Lite mode: RPG features (badges) are disabled for your account.", ephemeral=True)
            return
        uid = interaction.user.id
        (await self.bot.db_worker.run(lambda: self.bot.db.set_featured_badges(uid, [])))
        embed, unique_earned, featured = await self._build_badges_embed(uid)
        view = BadgesView(self, uid, unique_earned, featured, active_tab="earned")
        await interaction.response.send_message(
            "Featured badges cleared.",
            embed=embed,
            view=view,
            ephemeral=True,
        )

    async def _autocomplete_badge(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        earned = (await self.bot.db_worker.run(lambda: self.bot.db.get_badges(interaction.user.id)))
        earned_keys = {b["badge_key"] for b in earned}
        choices = []
        for key in earned_keys:
            info = BADGE_REGISTRY.get(key, {})
            name = info.get("name", key)
            if current == "" or current.lower() in name.lower() or current.lower() in key.lower():
                choices.append(app_commands.Choice(name=f"{name} ({key})"[:100], value=key))
        return choices[:25]

    @set_featured.autocomplete("badge1")
    async def badge1_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._autocomplete_badge(interaction, current)

    @set_featured.autocomplete("badge2")
    async def badge2_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._autocomplete_badge(interaction, current)

    @set_featured.autocomplete("badge3")
    async def badge3_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._autocomplete_badge(interaction, current)


class _FeaturedBadgeSelect(discord.ui.Select):
    def __init__(self, cog: Badges, user_id: int, unique_earned: list[dict], featured: list[str], *, category_filter: str | None = None):
        self.cog = cog
        self.user_id = user_id
        self.category_filter = category_filter
        options = []
        for b in unique_earned[:25]:
            key = b["badge_key"]
            info = BADGE_REGISTRY.get(key, {})
            name = info.get("name", key)
            cat = info.get("cat", "Badge")
            emoji = BADGE_EMOJIS.get(cat, "🏅")
            desc = info.get("desc", "")
            options.append(
                discord.SelectOption(
                    label=name[:100],
                    value=key,
                    description=f"[{cat}] {desc}"[:100],
                    emoji=emoji,
                    default=(key in featured),
                )
            )
        super().__init__(
            placeholder="🏅 Pick up to 3 featured badges for your /profile...",
            min_values=1,
            max_values=min(3, len(options)),
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        selected = list(dict.fromkeys(self.values))[:3]
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_featured_badges(self.user_id, selected))
        embed, unique_earned, featured = await self.cog._build_badges_embed(self.user_id, category=self.category_filter)
        new_view = BadgesView(self.cog, self.user_id, unique_earned, featured, active_tab="earned", category_filter=self.category_filter)
        names = [BADGE_REGISTRY.get(k, {}).get("name", k) for k in selected]
        await interaction.response.edit_message(
            content=f"🏅 Featured badges updated: **{', '.join(names)}**",
            embed=embed,
            view=new_view,
        )


class _BadgeCategoryFilterSelect(discord.ui.Select):
    def __init__(self, view: "BadgesView", current_cat: str | None, *, row: int = 1):
        self.parent_view = view
        options = [
            discord.SelectOption(
                label="All Categories",
                value="__all__",
                emoji="🏅",
                default=(current_cat is None),
            )
        ]
        for cat, emoji in BADGE_EMOJIS.items():
            options.append(
                discord.SelectOption(
                    label=cat,
                    value=cat,
                    emoji=emoji,
                    default=(current_cat == cat),
                )
            )
        super().__init__(
            placeholder="🔍 Filter badges by category...",
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.parent_view.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        chosen = self.values[0]
        cat_filter = None if chosen == "__all__" else chosen
        await self.parent_view._render_tab(interaction, self.parent_view.active_tab, category_filter=cat_filter)


class BadgesView(discord.ui.View):
    def __init__(
        self,
        cog: Badges,
        user_id: int,
        unique_earned: list[dict],
        featured: list[str],
        *,
        active_tab: str = "earned",
        category_filter: str | None = None,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.active_tab = active_tab
        self.category_filter = category_filter
        if unique_earned:
            self.add_item(_FeaturedBadgeSelect(cog, user_id, unique_earned, featured, category_filter=category_filter))
            self.add_item(_BadgeCategoryFilterSelect(self, category_filter, row=1))
        else:
            self.add_item(_BadgeCategoryFilterSelect(self, category_filter, row=0))
        self.clear_btn.disabled = not bool(featured)
        self.earned_btn.style = (
            discord.ButtonStyle.success if active_tab == "earned" else discord.ButtonStyle.secondary
        )
        self.progress_btn.style = (
            discord.ButtonStyle.success if active_tab == "progress" else discord.ButtonStyle.secondary
        )

    async def _render_tab(self, interaction: discord.Interaction, tab: str, *, category_filter: str | None = None):
        if tab == "progress":
            embed, unique_earned, featured = await self.cog._build_badge_progress_embed(self.user_id, category=category_filter)
            new_view = BadgesView(self.cog, self.user_id, unique_earned, featured, active_tab="progress", category_filter=category_filter)
            await interaction.response.edit_message(content=None, embed=embed, view=new_view)
            return
        embed, unique_earned, featured = await self.cog._build_badges_embed(self.user_id, category=category_filter)
        new_view = BadgesView(self.cog, self.user_id, unique_earned, featured, active_tab="earned", category_filter=category_filter)
        if not embed:
            await interaction.response.edit_message(
                content="You haven't earned any badges yet! Click **📈 Progress** to view all badges and your live progress. 🏅",
                embed=None,
                view=new_view,
            )
            return
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)

    @discord.ui.button(label="Earned", style=discord.ButtonStyle.success, emoji="🏅", row=2)
    async def earned_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        await self._render_tab(interaction, "earned", category_filter=self.category_filter)

    @discord.ui.button(label="Progress", style=discord.ButtonStyle.secondary, emoji="📈", row=2)
    async def progress_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        await self._render_tab(interaction, "progress", category_filter=self.category_filter)

    @discord.ui.button(label="Clear Featured", style=discord.ButtonStyle.secondary, emoji="🧹", row=2)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        await self.cog.bot.db_worker.run(lambda: self.cog.bot.db.set_featured_badges(self.user_id, []))
        embed, unique_earned, featured = await self.cog._build_badges_embed(self.user_id, category=self.category_filter)
        new_view = BadgesView(self.cog, self.user_id, unique_earned, featured, active_tab="earned", category_filter=self.category_filter)
        await interaction.response.edit_message(
            content="🧹 Featured badges cleared.",
            embed=embed,
            view=new_view,
        )

    @discord.ui.button(label="Profile", style=discord.ButtonStyle.secondary, emoji="👤", row=2)
    async def profile_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        prof_cog = self.cog.bot.cogs.get("Profile")
        if not prof_cog:
            await interaction.response.send_message("Profile is unavailable right now.", ephemeral=True)
            return
        from cogs.profile import ProfileView
        embed = await prof_cog._build_profile_embed(interaction.user)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=ProfileView(prof_cog, self.user_id, interaction.user),
        )

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄", row=2)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your badges.", ephemeral=True)
            return
        await self._render_tab(interaction, self.active_tab, category_filter=self.category_filter)


async def setup(bot):
    await bot.add_cog(Badges(bot))
