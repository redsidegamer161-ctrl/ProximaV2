import os
import discord
from discord import app_commands

import db
import utils


class ResetView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=30)
        self.guild_id = guild_id

    @discord.ui.button(label="⚠️ CONFIRM FULL WIPE", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only.", ephemeral=True)
        await interaction.response.defer()
        try:
            await db.reset_server_data(self.guild_id)
            await interaction.edit_original_response(
                content=(
                    "✅ **Full Server Reset Complete.**\n"
                    "All configuration, registered teams, free agents, demand/loan counters, "
                    "and pending/active loans for this server have been wiped. Run `/setup_global` to start fresh."
                ),
                view=None,
                embed=None,
            )
        except Exception as e:
            await interaction.followup.send(f"❌ Reset failed: {e}", ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❌ **Reset Cancelled.**", view=None, embed=None)


def register_admin_commands(client: discord.Client) -> None:
    tree = client.tree

    @tree.command(
        name="setup_global",
        description="Configure server roles, contract channel, roster limit, demand limit, and loan limits.",
    )
    async def setup_global(
        interaction: discord.Interaction,
        manager_role: discord.Role,
        asst_role: discord.Role,
        free_agent_role: discord.Role,
        channel: discord.TextChannel,
        roster_limit: int = 20,
        demand_limit: int = 3,
        team_loan_limit: int = 3,
        player_loan_limit: int = 3,
    ):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        current_config = await db.get_global_config(interaction.guild.id)
        window_state = current_config[5] if current_config and len(current_config) > 5 else 1

        await db.upsert_global_config(
            interaction.guild.id,
            manager_role.id,
            asst_role.id,
            channel.id,
            free_agent_role.id,
            window_state,
            demand_limit,
            roster_limit,
            team_loan_limit,
            player_loan_limit,
        )
        roster_label = str(roster_limit) if roster_limit > 0 else "Unlimited"
        await interaction.followup.send(
            f"✅ **Global Config Saved!**\n"
            f"• **Roster Limit:** {roster_label}\n"
            f"• **Demand Limit:** {demand_limit}\n"
            f"• **Team Loan Limit:** {team_loan_limit}\n"
            f"• **Player Loan Limit:** {player_loan_limit}\n"
            f"• **Contract Channel:** {channel.mention}",
            ephemeral=True,
        )

    @tree.command(name="add_team", description="Register or update a Team Role")
    async def add_team(interaction: discord.Interaction, team_role: discord.Role, logo: str):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        existing = await db.get_team_data(team_role.id)
        trans_img = existing[2] if existing and len(existing) > 2 else None
        trans_img_data = existing[3] if existing and len(existing) > 3 else None

        await db.upsert_team(team_role.id, interaction.guild.id, logo, trans_img, trans_img_data)
        await interaction.followup.send(f"✅ **{team_role.name}** registered!", ephemeral=True)

    @tree.command(name="team_delete", description="Unregister a team")
    async def team_delete(interaction: discord.Interaction, team_role: discord.Role):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        await db.delete_team(team_role.id)
        await interaction.followup.send(f"🗑️ **{team_role.name}** removed.", ephemeral=True)

    @tree.command(name="window", description="Open or close the transfer window (Loans always remain open)")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="Open ✅", value=1),
            app_commands.Choice(name="Closed ❌", value=0),
        ]
    )
    async def window(interaction: discord.Interaction, status: int):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
        await interaction.response.defer()

        conf = await db.get_global_config(interaction.guild.id)
        if not conf:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)

        await db.set_window_open(interaction.guild.id, status)
        if status == 1:
            msg = "✅ **Transfer Window OPEN!** All signings, releases, demands, transfers, and loans are enabled."
        else:
            msg = "❌ **Transfer Window CLOSED!** Signings, releases, demands, and transfers are paused. *(Note: `/loan` remains available.)*"

        await interaction.followup.send(msg)
        if conf[3]:
            chan = interaction.guild.get_channel(conf[3])
            if chan and chan.id != interaction.channel_id:
                try:
                    await chan.send(msg)
                except (discord.Forbidden, discord.HTTPException) as e:
                    print(f"⚠️ Could not announce window update in contract channel {conf[3]}: {e}")

    @tree.command(name="team_list", description="List registered teams (1 team per page)")
    async def team_list(interaction: discord.Interaction):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
        await interaction.response.defer()

        g_conf = await db.get_global_config(interaction.guild.id)
        mgr_id = g_conf[1] if g_conf else 0
        asst_id = g_conf[2] if g_conf else 0
        roster_limit = utils.get_roster_limit(g_conf)
        limit_str = str(roster_limit) if roster_limit > 0 else "∞"

        all_teams = await db.get_all_teams(interaction.guild.id)
        if not all_teams:
            return await interaction.followup.send("❌ No teams registered.")

        embeds = []
        for t_data in all_teams:
            role_id = t_data[0]
            logo = t_data[1]
            team_role = interaction.guild.get_role(role_id)
            if not team_role:
                continue

            permanent_members = await utils.get_permanent_members(interaction.guild.id, team_role)
            header_emoji = logo if (logo and "http" not in logo) else "🛡️"
            members_formatted = utils.format_roster_list(permanent_members, mgr_id, asst_id)
            player_str = "\n".join(members_formatted) if members_formatted else "*No permanent players.*"
            if len(player_str) > 3800:
                player_str = player_str[:3790] + "\n*...list truncated*"

            embed = discord.Embed(
                title=f"{header_emoji} {team_role.name} ({len(permanent_members)}/{limit_str})",
                description=player_str,
                color=team_role.color if team_role.color != discord.Color.default() else discord.Color.gold(),
            )
            if logo and "http" in logo:
                embed.set_thumbnail(url=logo)
            embeds.append(embed)

        if not embeds:
            return await interaction.followup.send("❌ No active team roles found.")

        total_pages = len(embeds)
        for idx, emb in enumerate(embeds, 1):
            emb.set_footer(text=f"Team {idx}/{total_pages} • Roster Limit: {limit_str} (excludes active loans)")

        # Send all team pages directly without expiring buttons (batched to respect Discord's 10-embed / 6,000-char limits)
        batch = []
        batch_chars = 0
        for emb in embeds:
            emb_len = len(emb.title or "") + len(emb.description or "") + len(emb.footer.text or "")
            if batch and (len(batch) >= 10 or batch_chars + emb_len > 5500):
                await interaction.followup.send(embeds=batch)
                batch = []
                batch_chars = 0
            batch.append(emb)
            batch_chars += emb_len
        if batch:
            await interaction.followup.send(embeds=batch)

    @tree.command(name="reset_config", description="⚠️ WIPE ALL SERVER DATA & COUNTERS (Admin Only)")
    async def reset_config(interaction: discord.Interaction):
        if not utils.is_staff(interaction):
            return await interaction.response.send_message("❌ Admin Only", ephemeral=True)

        view = ResetView(interaction.guild.id)
        embed = discord.Embed(
            title="⚠️ DANGER ZONE — FULL SERVER RESET",
            description=(
                "Are you sure you want to **WIPE ALL BOT DATA** for this server?\n\n"
                "This will permanently delete:\n"
                "• Global Config (Roles, Contract Channel, Window, Limits)\n"
                "• All Registered Teams & Custom Card Backgrounds\n"
                "• All Free Agent Listings\n"
                "• All Player Demand Counters & Team/Player Loan Counters\n"
                "• All Pending & Active Loans / Transfers"
            ),
            color=discord.Color.dark_red(),
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @tree.command(name="leave_other_servers", description="[OWNER ONLY] Makes the bot leave all other servers.")
    async def leave_other_servers(interaction: discord.Interaction):
        owner_id = int(os.environ.get("OWNER_ID", "0") or 0)
        if owner_id == 0 or interaction.user.id != owner_id:
            await interaction.response.send_message("❌ **Access Denied:** You are not the bot owner.", ephemeral=True)
            return

        await interaction.response.send_message("🚨 **Initiating Server Cleansing...** Please wait.", ephemeral=True)

        left_count = 0
        error_count = 0
        for guild in client.guilds:
            if guild.id == interaction.guild_id:
                continue
            try:
                await guild.leave()
                left_count += 1
                print(f"System: Successfully left '{guild.name}'")
            except Exception as e:
                error_count += 1
                print(f"System: Failed to leave '{guild.name}'. Error: {e}")

        await interaction.followup.send(
            f"✅ **Done!** I have successfully left **{left_count}** servers. (Errors: {error_count})\n"
            f"I am now only active in this server.",
            ephemeral=True,
        )
