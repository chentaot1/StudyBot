# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 chentaot1.

import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime
import logging

from utils import fmt_date_us_from_iso, parse_due_date
from constants import EST, COLOR_PRIMARY, COLOR_SUCCESS

log = logging.getLogger("StudyBot")  # (Customize logger name per file)


class Projects(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    project = app_commands.Group(name="project", description="Manage study projects")

    # ── Shared autocomplete helper ────────────────────────────────────────────

    async def _autocomplete_project_id(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        projects = (await self.bot.db_worker.run(lambda: self.bot.db.get_projects(interaction.user.id)))
        today = datetime.now(EST).date()
        choices = []
        for p in projects:
            label = f"#{p['id']} — {p['name']}"
            if p.get("due_date"):
                due = datetime.strptime(p["due_date"], "%Y-%m-%d").date()
                days_left = (due - today).days
                label += f" ({days_left}d left)" if days_left >= 0 else " (overdue)"
            if current.lower() in p["name"].lower() or current == str(p["id"]) or current == "":
                choices.append(app_commands.Choice(name=label[:100], value=p["id"]))
        return choices[:25]

    # ── /project add ──────────────────────────────────────────────────────────

    @project.command(name="add", description="Create a new project to group tasks under")
    @app_commands.describe(
        name="Project name (e.g. 'Chem Midterm', 'Essay')",
        due_date="Deadline: MM/DD, MM-DD-YYYY, MM/DD/YYYY, or YYYY-MM-DD",
        description="Optional description"
    )
    async def project_add(
        self,
        interaction: discord.Interaction,
        name: str,
        due_date: str = "",
        description: str = ""
    ):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))

        parsed_due = None
        if due_date:
            parsed_due = parse_due_date(due_date)
            if not parsed_due:
                await interaction.response.send_message(
                    "❌ Invalid date. Use **MM/DD**, **MM/DD/YYYY**, **MM-DD-YYYY**, or **YYYY-MM-DD**.",
                    ephemeral=True,
                )
                return

        pid = (await self.bot.db_worker.run(lambda: self.bot.db.add_project(interaction.user.id, name, description, parsed_due)))

        embed = discord.Embed(title="📁 Project Created!", color=COLOR_PRIMARY)
        embed.add_field(name="Name", value=name, inline=True)
        if parsed_due:
            today = datetime.now(EST).date()
            due = datetime.strptime(parsed_due, "%Y-%m-%d").date()
            days_left = (due - today).days
            embed.add_field(
                name="📅 Deadline",
                value=f"{fmt_date_us_from_iso(parsed_due)} ({days_left}d)",
                inline=True,
            )
        if description:
            embed.add_field(name="Description", value=description, inline=False)
        embed.set_footer(text=f"Project #{pid} • Add tasks with /task add project_id:{pid}")
        await interaction.response.send_message(
            embed=embed,
            view=ProjectDetailView(self, interaction.user.id, pid),
            ephemeral=True,
        )

    # ── /project list ─────────────────────────────────────────────────────────

    async def _build_project_list_embed(self, user_id: int) -> tuple[discord.Embed | None, list[dict]]:
        projects = (await self.bot.db_worker.run(lambda: self.bot.db.get_projects(user_id)))
        if not projects:
            return None, []

        embed = discord.Embed(title="📁 Your Projects", color=COLOR_PRIMARY)
        today = datetime.now(EST).date()

        for p in projects:
            stats = (await self.bot.db_worker.run(lambda pid=p["id"]: self.bot.db.get_project_task_stats(pid)))
            pct = int(stats["done"] / stats["total"] * 100) if stats["total"] else 0
            bar_filled = pct // 10
            bar = "█" * bar_filled + "░" * (10 - bar_filled)

            due_str = ""
            urgency = ""
            if p["due_date"]:
                due = datetime.strptime(p["due_date"], "%Y-%m-%d").date()
                days_left = (due - today).days
                if days_left < 0:
                    due_str = f"⚠️ **Overdue by {-days_left}d**"
                elif days_left == 0:
                    due_str = "🔥 **Due today!**"
                elif days_left <= 3:
                    due_str = f"🔴 Due in {days_left}d"
                    urgency = " 🔴"
                elif days_left <= 7:
                    due_str = f"🟡 Due in {days_left}d"
                else:
                    due_str = f"📅 {fmt_date_us_from_iso(p['due_date'])} ({days_left}d)"

                if stats["remaining"] > 0 and days_left > 0:
                    tasks_per_day = stats["remaining"] / days_left
                    if tasks_per_day > 3:
                        urgency += " ⚡"

            value_parts = [
                f"`{bar}` {pct}% — {stats['done']}/{stats['total']} tasks",
            ]
            if due_str:
                value_parts.append(due_str)
            if stats["pts_remaining"] > 0:
                value_parts.append(f"💰 {stats['pts_remaining']} pts remaining")

            embed.add_field(
                name=f"📁 #{p['id']} {p['name']}{urgency}",
                value="\n".join(value_parts),
                inline=False
            )
        embed.set_footer(text="Select a project below or use /project view <id> for detailed breakdown")
        return embed, projects

    @project.command(name="list", description="View all your active projects")
    async def project_list(self, interaction: discord.Interaction):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        embed, projects = await self._build_project_list_embed(interaction.user.id)
        view = ProjectListView(self, interaction.user.id, projects)
        if not projects:
            await interaction.response.send_message(
                "📭 No projects yet. Create one with `/project add` or the button below!",
                view=view,
                ephemeral=True,
            )
            return
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # ── /project view ─────────────────────────────────────────────────────────

    async def _build_project_view_embed(self, user_id: int, project_id: int) -> discord.Embed | None:
        project = await self.bot.db_worker.run(lambda: self.bot.db.get_project(project_id, user_id))
        if not project:
            return None

        stats = await self.bot.db_worker.run(lambda: self.bot.db.get_project_task_stats(project_id))
        tasks = await self.bot.db_worker.run(
            lambda: self.bot.db.get_user_tasks(user_id, include_done=True, project_id=project_id)
        )
        today = datetime.now(EST).date()

        embed = discord.Embed(title=f"📁 {project['name']}", color=COLOR_PRIMARY)
        if project.get("description"):
            embed.description = project["description"]

        pct = int(stats["done"] / stats["total"] * 100) if stats["total"] else 0
        bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
        embed.add_field(name="Progress", value=f"`{bar}` {pct}%\n{stats['done']}/{stats['total']} tasks", inline=False)

        if project["due_date"]:
            due = datetime.strptime(project["due_date"], "%Y-%m-%d").date()
            days_left = (due - today).days
            embed.add_field(
                name="📅 Deadline",
                value=f"{fmt_date_us_from_iso(project['due_date'])} ({'⚠️ Overdue' if days_left < 0 else f'{days_left}d left'})",
                inline=True
            )

            if stats["remaining"] > 0 and days_left > 0:
                tasks_per_day = stats["remaining"] / days_left
                embed.add_field(
                    name="⚡ Pace Needed",
                    value=f"{tasks_per_day:.1f} tasks/day to finish on time",
                    inline=True
                )
            elif days_left <= 0 and stats["remaining"] > 0:
                embed.add_field(
                    name="⚠️ Behind Schedule",
                    value=f"{stats['remaining']} tasks still pending!",
                    inline=True
                )

        if stats["pts_remaining"] > 0:
            embed.add_field(name="💰 Points Remaining", value=str(stats["pts_remaining"]), inline=True)

        pending = [t for t in tasks if not t["completed"]]
        done_tasks = [t for t in tasks if t["completed"]]

        if pending:
            lines = []
            for t in pending[:8]:
                icon = "🔁" if t["is_review"] else {"high":"🔴","medium":"🟡","low":"🟢"}.get(t["priority"],"📌")
                due_note = ""
                if t["due_date"]:
                    td = datetime.strptime(t["due_date"], "%Y-%m-%d").date()
                    diff = (td - today).days
                    if diff < 0: due_note = " ⚠️"
                    elif diff == 0: due_note = " 🔥"
                display_num = t.get("user_task_num") or t["id"]
                lines.append(f"{icon} `#{display_num}` {t['title']}{due_note}")
            if len(pending) > 8:
                lines.append(f"_...and {len(pending)-8} more_")
            embed.add_field(name=f"⬜ {len(pending)} Pending", value="\n".join(lines), inline=False)

        if done_tasks:
            embed.add_field(name=f"✅ {len(done_tasks)} Completed", value="Great progress!", inline=True)

        embed.set_footer(text=f"Project #{project_id} • Add tasks: /task add project_id:{project_id}")
        return embed

    @project.command(name="view", description="View a project's details and tasks")
    @app_commands.describe(project_id="Project ID from /project list")
    async def project_view(self, interaction: discord.Interaction, project_id: int):
        (await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user))))
        embed = await self._build_project_view_embed(interaction.user.id, project_id)
        if not embed:
            await interaction.response.send_message(f"❌ Project `#{project_id}` not found.", ephemeral=True)
            return
        view = ProjectDetailView(self, interaction.user.id, project_id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @project_view.autocomplete("project_id")
    async def project_view_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_project_id(interaction, current)

    # ── /project edit ─────────────────────────────────────────────────────────

    @project.command(name="edit", description="Edit an existing project's name, deadline, or description")
    @app_commands.describe(
        project_id="Project ID to edit",
        name="New project name (leave empty to keep current)",
        due_date="New deadline or 'clear' to remove (leave empty to keep current)",
        description="New description or 'clear' to remove (leave empty to keep current)",
    )
    async def project_edit(
        self,
        interaction: discord.Interaction,
        project_id: int,
        name: str = "",
        due_date: str = "",
        description: str = "",
    ):
        await self.bot.db_worker.run(lambda: self.bot.db.ensure_user(interaction.user.id, str(interaction.user)))
        project = await self.bot.db_worker.run(lambda: self.bot.db.get_project(project_id, interaction.user.id))
        if not project:
            await interaction.response.send_message(f"❌ Project `#{project_id}` not found.", ephemeral=True)
            return

        if not name.strip() and not due_date.strip() and not description.strip():
            await interaction.response.send_modal(EditProjectModal(self, project))
            return

        updates: dict = {}
        if name.strip():
            updates["name"] = name.strip()
        if due_date.strip():
            raw_due = due_date.strip()
            if raw_due.lower() in ("clear", "none", "remove"):
                updates["due_date"] = None
            else:
                parsed_due = parse_due_date(raw_due)
                if not parsed_due:
                    await interaction.response.send_message(
                        "❌ Invalid date. Use **MM/DD**, **MM/DD/YYYY**, **MM-DD-YYYY**, **YYYY-MM-DD**, or `clear`.",
                        ephemeral=True,
                    )
                    return
                updates["due_date"] = parsed_due
        if description.strip():
            raw_desc = description.strip()
            updates["description"] = "" if raw_desc.lower() in ("clear", "none", "remove") else raw_desc

        updated = await self.bot.db_worker.run(
            lambda: self.bot.db.update_project(project_id, interaction.user.id, **updates)
        )
        if not updated:
            await interaction.response.send_message(f"❌ Project `#{project_id}` could not be updated.", ephemeral=True)
            return

        embed = await self._build_project_view_embed(interaction.user.id, project_id)
        view = ProjectDetailView(self, interaction.user.id, project_id)
        await interaction.response.send_message(content="✏️ **Project Updated!**", embed=embed, view=view, ephemeral=True)

    @project_edit.autocomplete("project_id")
    async def project_edit_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_project_id(interaction, current)

    # ── /project done ─────────────────────────────────────────────────────────

    @project.command(name="done", description="Mark a project as complete")
    @app_commands.describe(project_id="Project ID to complete")
    async def project_done(self, interaction: discord.Interaction, project_id: int):
        project = (await self.bot.db_worker.run(lambda: self.bot.db.get_project(project_id, interaction.user.id)))
        if not project:
            await interaction.response.send_message(f"❌ Project `#{project_id}` not found.", ephemeral=True)
            return
        (await self.bot.db_worker.run(lambda: self.bot.db.complete_project(project_id, interaction.user.id)))
        _, remaining = await self._build_project_list_embed(interaction.user.id)
        embed = discord.Embed(
            title="🎉 Project Complete!",
            description=f"**{project['name']}** is done! Great work.",
            color=COLOR_SUCCESS
        )
        await interaction.response.send_message(
            embed=embed,
            view=ProjectListView(self, interaction.user.id, remaining),
            ephemeral=True,
        )

    @project_done.autocomplete("project_id")
    async def project_done_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_project_id(interaction, current)

    # ── /project delete ───────────────────────────────────────────────────────

    @project.command(name="delete", description="Delete a project (tasks are NOT deleted)")
    @app_commands.describe(project_id="Project ID to delete")
    async def project_delete(self, interaction: discord.Interaction, project_id: int):
        project = (await self.bot.db_worker.run(lambda: self.bot.db.get_project(project_id, interaction.user.id)))
        if not project:
            await interaction.response.send_message(f"❌ Project `#{project_id}` not found.", ephemeral=True)
            return
        view = ConfirmDeleteView(self.bot, project_id, interaction.user.id, project["name"])
        await interaction.response.send_message(
            f"⚠️ Delete project **{project['name']}**? Tasks will be unlinked but not deleted.",
            view=view, ephemeral=True
        )
        view.message = await interaction.original_response()

    @project_delete.autocomplete("project_id")
    async def project_delete_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        return await self._autocomplete_project_id(interaction, current)


class EditProjectModal(discord.ui.Modal):
    def __init__(self, cog: Projects, project: dict):
        super().__init__(title=f"Edit Project #{project['id']}")
        self.cog = cog
        self.project_id = project["id"]
        self.user_id = project.get("user_id")
        self.name_input = discord.ui.TextInput(
            label="Project Name",
            default=(project.get("name") or "")[:100],
            max_length=100,
            required=True,
        )
        self.due_input = discord.ui.TextInput(
            label="Deadline (blank to clear)",
            default=fmt_date_us_from_iso(project["due_date"]) if project.get("due_date") else "",
            placeholder="MM/DD, MM/DD/YYYY, or YYYY-MM-DD",
            max_length=20,
            required=False,
        )
        self.desc_input = discord.ui.TextInput(
            label="Description (optional)",
            default=(project.get("description") or "")[:500],
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.due_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        if self.user_id is not None and interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your project!", ephemeral=True)
            return
        raw_due = (self.due_input.value or "").strip()
        parsed_due = None
        if raw_due and raw_due.lower() not in ("clear", "none", "remove"):
            parsed_due = parse_due_date(raw_due)
            if not parsed_due:
                await interaction.response.send_message(
                    "❌ Invalid date. Use **MM/DD**, **MM/DD/YYYY**, **MM-DD-YYYY**, or **YYYY-MM-DD**.",
                    ephemeral=True,
                )
                return

        updated = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.update_project(
                self.project_id,
                interaction.user.id,
                name=(self.name_input.value or "").strip(),
                due_date=parsed_due,
                description=(self.desc_input.value or "").strip(),
            )
        )
        if not updated:
            await interaction.response.send_message("❌ Project not found or could not be updated.", ephemeral=True)
            return

        embed = await self.cog._build_project_view_embed(interaction.user.id, self.project_id)
        view = ProjectDetailView(self.cog, interaction.user.id, self.project_id)
        if getattr(interaction, "message", None) is not None:
            await interaction.response.edit_message(content="✏️ **Project Updated!**", embed=embed, view=view)
        else:
            await interaction.response.send_message(content="✏️ **Project Updated!**", embed=embed, view=view, ephemeral=True)


class AddProjectModal(discord.ui.Modal, title="Create New Project"):
    def __init__(self, cog: Projects, user_id: int):
        super().__init__(title="Create New Project")
        self.cog = cog
        self.user_id = user_id
        self.name_input = discord.ui.TextInput(
            label="Project Name",
            placeholder="e.g. Chem Midterm, History Paper",
            max_length=100,
            required=True,
        )
        self.due_input = discord.ui.TextInput(
            label="Deadline (optional)",
            placeholder="MM/DD, MM/DD/YYYY, or YYYY-MM-DD",
            max_length=20,
            required=False,
        )
        self.desc_input = discord.ui.TextInput(
            label="Description (optional)",
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.due_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your project view!", ephemeral=True)
            return
        raw_due = (self.due_input.value or "").strip()
        parsed_due = None
        if raw_due:
            parsed_due = parse_due_date(raw_due)
            if not parsed_due:
                await interaction.response.send_message(
                    "❌ Invalid date. Use **MM/DD**, **MM/DD/YYYY**, **MM-DD-YYYY**, or **YYYY-MM-DD**.",
                    ephemeral=True,
                )
                return
        name = (self.name_input.value or "").strip()
        desc = (self.desc_input.value or "").strip()
        pid = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.add_project(self.user_id, name, desc, parsed_due)
        )
        embed, projects = await self.cog._build_project_list_embed(self.user_id)
        view = ProjectListView(self.cog, self.user_id, projects)
        await interaction.response.edit_message(
            content=f"📁 Created project **#{pid} {name}**!",
            embed=embed,
            view=view,
        )


class _ProjectSelect(discord.ui.Select):
    def __init__(self, cog: Projects, user_id: int, projects: list[dict]):
        self.cog = cog
        self.user_id = user_id
        options = []
        for p in projects[:25]:
            due_desc = f"Due {fmt_date_us_from_iso(p['due_date'])}" if p.get("due_date") else "No deadline"
            options.append(
                discord.SelectOption(
                    label=f"#{p['id']} — {p['name']}"[:100],
                    value=str(p["id"]),
                    description=due_desc[:100],
                    emoji="📁",
                )
            )
        super().__init__(
            placeholder="🔍 Open a project...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your project view!", ephemeral=True)
            return
        pid = int(self.values[0])
        embed = await self.cog._build_project_view_embed(self.user_id, pid)
        if not embed:
            await interaction.response.send_message(f"❌ Project `#{pid}` not found.", ephemeral=True)
            return
        view = ProjectDetailView(self.cog, self.user_id, pid)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class ProjectListView(discord.ui.View):
    def __init__(self, cog: Projects, user_id: int, projects: list[dict]):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        if projects:
            self.add_item(_ProjectSelect(cog, user_id, projects))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your project view!", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="New Project", emoji="➕", style=discord.ButtonStyle.primary, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddProjectModal(self.cog, self.user_id))

    @discord.ui.button(label="Pending Tasks", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def tasks_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        tasks_cog = getattr(self.cog.bot, "get_cog", lambda _n: None)("Tasks") or getattr(self.cog.bot, "cogs", {}).get("Tasks")
        if not tasks_cog:
            await interaction.response.send_message("Tasks cog is not loaded.", ephemeral=True)
            return
        from cogs.tasks import TaskListView
        tasks = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.get_user_tasks(self.user_id, include_done=False)
        )
        pending = [t for t in tasks if not t["completed"]]
        if not tasks:
            await interaction.response.edit_message(
                content="✅ No pending tasks! Add one with `/task add` or the button below.",
                embed=None,
                view=TaskListView(tasks_cog, self.user_id, []),
            )
            return
        embed = tasks_cog._build_task_list_embed(tasks)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=TaskListView(tasks_cog, self.user_id, pending),
        )

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, projects = await self.cog._build_project_list_embed(self.user_id)
        new_view = ProjectListView(self.cog, self.user_id, projects)
        if not projects:
            await interaction.response.edit_message(
                content="📭 No projects yet. Create one with `/project add` or the button below!",
                embed=None,
                view=new_view,
            )
            return
        await interaction.response.edit_message(content=None, embed=embed, view=new_view)


class AddProjectTaskModal(discord.ui.Modal, title="Add Task to Project"):
    title_input = discord.ui.TextInput(label="Task Title", max_length=200, required=True)
    points_input = discord.ui.TextInput(label="Points (1–500)", default="10", max_length=4, required=True)
    priority_input = discord.ui.TextInput(
        label="Priority (high / medium / low)",
        default="medium",
        max_length=10,
        required=True,
    )
    due_input = discord.ui.TextInput(
        label="Due Date (MM/DD, YYYY-MM-DD, or empty)",
        max_length=20,
        required=False,
    )
    description_input = discord.ui.TextInput(
        label="Notes / Description",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, cog: Projects, user_id: int, project_id: int):
        super().__init__(title=f"Add Task to Project #{project_id}")
        self.cog = cog
        self.user_id = user_id
        self.project_id = project_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your project view!", ephemeral=True)
            return
        try:
            pts = int((self.points_input.value or "10").strip())
            if not 1 <= pts <= 500:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("❌ Points must be between 1 and 500.", ephemeral=True)
            return
        pri = (self.priority_input.value or "medium").strip().lower()
        if pri not in ("high", "medium", "low"):
            await interaction.response.send_message("❌ Priority must be `high`, `medium`, or `low`.", ephemeral=True)
            return
        raw_due = (self.due_input.value or "").strip()
        parsed_due = None
        if raw_due:
            parsed_due = parse_due_date(raw_due)
            if not parsed_due:
                await interaction.response.send_message("❌ Invalid due date format.", ephemeral=True)
                return

        project = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.get_project(self.project_id, self.user_id)
        )
        if not project:
            await interaction.response.send_message("❌ Project no longer exists.", ephemeral=True)
            return

        tnum = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.add_task(
                self.user_id,
                self.title_input.value.strip(),
                self.description_input.value.strip(),
                pts,
                pri,
                parsed_due,
                project_id=self.project_id,
            )
        )
        quest_cog = self.cog.bot.cogs.get("Quests")
        if quest_cog:
            await quest_cog.track_quest(self.user_id, "task_added")

        embed = await self.cog._build_project_view_embed(self.user_id, self.project_id)
        await interaction.response.edit_message(
            content=f"✅ Added task `#{tnum}` (**{self.title_input.value.strip()}**) to **{project['name']}**.",
            embed=embed,
            view=ProjectDetailView(self.cog, self.user_id, self.project_id),
        )


class ProjectDetailView(discord.ui.View):
    def __init__(self, cog: Projects, user_id: int, project_id: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.project_id = project_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Not your project view!", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Task", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def add_task_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddProjectTaskModal(self.cog, self.user_id, self.project_id))

    @discord.ui.button(label="Project Tasks", emoji="📋", style=discord.ButtonStyle.secondary, row=0)
    async def project_tasks_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        tasks_cog = getattr(self.cog.bot, "get_cog", lambda _n: None)("Tasks") or getattr(self.cog.bot, "cogs", {}).get("Tasks")
        if not tasks_cog:
            await interaction.response.send_message("Tasks cog is not loaded.", ephemeral=True)
            return
        from cogs.tasks import TaskListView
        tasks = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.get_user_tasks(self.user_id, include_done=False, project_id=self.project_id)
        )
        if not tasks:
            await interaction.response.send_message(
                "📭 No pending tasks in this project yet! Click **➕ Add Task** to add one.",
                ephemeral=True,
            )
            return
        embed = tasks_cog._build_task_list_embed(tasks)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=TaskListView(tasks_cog, self.user_id, tasks, project_id=self.project_id),
        )

    @discord.ui.button(label="Edit Project", emoji="✏️", style=discord.ButtonStyle.secondary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        project = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.get_project(self.project_id, self.user_id)
        )
        if not project:
            await interaction.response.send_message("❌ Project not found.", ephemeral=True)
            return
        await interaction.response.send_modal(EditProjectModal(self.cog, project))

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        embed = await self.cog._build_project_view_embed(self.user_id, self.project_id)
        if not embed:
            await interaction.edit_original_response(content="❌ Project no longer exists.", embed=None, view=None)
            return
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="All Projects", emoji="📁", style=discord.ButtonStyle.secondary, row=1)
    async def list_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed, projects = await self.cog._build_project_list_embed(self.user_id)
        view = ProjectListView(self.cog, self.user_id, projects)
        if not projects:
            await interaction.response.edit_message(
                content="📭 No projects yet. Create one with `/project add` or the button below!",
                embed=None,
                view=view,
            )
            return
        await interaction.response.edit_message(content=None, embed=embed, view=view)

    @discord.ui.button(label="Mark Done", emoji="✅", style=discord.ButtonStyle.success, row=1)
    async def done_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        project = await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.get_project(self.project_id, self.user_id)
        )
        if not project:
            await interaction.response.send_message("❌ Project not found.", ephemeral=True)
            return
        await self.cog.bot.db_worker.run(
            lambda: self.cog.bot.db.complete_project(self.project_id, self.user_id)
        )
        _, remaining = await self.cog._build_project_list_embed(self.user_id)
        embed = discord.Embed(
            title="🎉 Project Complete!",
            description=f"**{project['name']}** is done! Great work.",
            color=COLOR_SUCCESS,
        )
        await interaction.response.edit_message(
            embed=embed,
            view=ProjectListView(self.cog, self.user_id, remaining),
        )
        self.stop()


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, bot, project_id: int, user_id: int, name: str):
        super().__init__(timeout=30)
        self.bot = bot
        self.project_id = project_id
        self.user_id = user_id
        self.name = name
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This confirmation isn't yours.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="Timed out.", view=None)
            except Exception:
                pass

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        (await self.bot.db_worker.run(lambda: self.bot.db.delete_project(self.project_id, self.user_id)))
        projects_cog = getattr(self.bot, "get_cog", lambda _n: None)("Projects") or getattr(self.bot, "cogs", {}).get("Projects")
        next_view = None
        embed = None
        if projects_cog:
            embed, remaining = await projects_cog._build_project_list_embed(self.user_id)
            next_view = ProjectListView(projects_cog, self.user_id, remaining)
        await interaction.response.edit_message(content=f"🗑️ Project **{self.name}** deleted.", embed=embed, view=next_view)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        projects_cog = getattr(self.bot, "get_cog", lambda _n: None)("Projects") or getattr(self.bot, "cogs", {}).get("Projects")
        next_view = ProjectDetailView(projects_cog, self.user_id, self.project_id) if projects_cog else None
        embed = None
        if projects_cog and hasattr(projects_cog, "_build_project_view_embed"):
            res = await projects_cog._build_project_view_embed(self.user_id, self.project_id)
            embed = res[0] if isinstance(res, tuple) else res
        await interaction.response.edit_message(content="Cancelled.", embed=embed, view=next_view)
        self.stop()


async def setup(bot):
    await bot.add_cog(Projects(bot))
