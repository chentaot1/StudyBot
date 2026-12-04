# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from constants import COLOR_MUTED, COLOR_PRIMARY
from cogs.tutorial import TutorialNavView, _embed as tutorial_chapter_embed

if TYPE_CHECKING:
    from bot import StudyBot


class OnboardingView(discord.ui.View):
    def __init__(self, bot: "StudyBot", user_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Start studying", style=discord.ButtonStyle.success, emoji="▶️")
    async def start_study(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import StartStudyModal

        await interaction.response.send_modal(StartStudyModal(self.bot, interaction.user.id))

    @discord.ui.button(label="Create task", style=discord.ButtonStyle.secondary, emoji="➕")
    async def create_task(self, interaction: discord.Interaction, button: discord.ui.Button):
        tasks_cog = getattr(self.bot, "get_cog", lambda _n: None)("Tasks") or getattr(self.bot, "cogs", {}).get("Tasks")
        if not tasks_cog:
            await interaction.response.send_message("Tasks cog is not loaded.", ephemeral=True)
            return
        await tasks_cog.open_task_form(interaction)

    @discord.ui.button(label="Open settings", style=discord.ButtonStyle.primary, emoji="⚙️")
    async def open_settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        from views.forms import PreferencesView, build_settings_embed

        uid = interaction.user.id
        embed = await build_settings_embed(self.bot, uid, interaction.user.display_name)
        # Send a separate ephemeral message so the onboarding card/buttons remain usable.
        await interaction.response.send_message(embed=embed, view=PreferencesView(self.bot, uid), ephemeral=True)

    @discord.ui.button(label="Open tutorial", style=discord.ButtonStyle.secondary, emoji="📖")
    async def open_tutorial(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Send a separate ephemeral message so the onboarding card/buttons remain usable.
        await interaction.response.send_message(
            embed=tutorial_chapter_embed(0, is_lite=getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id)),
            view=TutorialNavView(is_lite=getattr(self.bot, "is_lite_user", lambda _uid: False)(interaction.user.id)),
            ephemeral=True,
        )

    @discord.ui.button(label="Dismiss", style=discord.ButtonStyle.secondary)
    async def dismiss(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=discord.Embed(
                description="Onboarding dismissed. Use `/settings` or `/tutorial` anytime.",
                color=COLOR_MUTED,
            ),
            view=None,
        )
