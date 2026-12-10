import datetime
import discord
from discord import app_commands

import db
import utils


def register_player_commands(client: discord.Client) -> None:
    tree = client.tree

    @tree.command(name="looking_for_team", description="Post yourself as a Free Agent")
    @app_commands.choices(
        region=[
            app_commands.Choice(name="Asia", value="ASIA"),
            app_commands.Choice(name="Europe", value="EU"),
            app_commands.Choice(name="NA", value="NA"),
            app_commands.Choice(name="SA", value="SA"),
        ],
        position=[
            app_commands.Choice(name="ST", value="ST"),
            app_commands.Choice(name="MF", value="MF"),
            app_commands.Choice(name="DF", value="DF"),
            app_commands.Choice(name="GK", value="GK"),
        ],
    )
    async def looking_for_team(interaction: discord.Interaction, region: str, position: str, description: str):
        if len(description) > utils.MAX_FA_DESCRIPTION_LEN:
            return await interaction.response.send_message(
                f"❌ Description is too long ({len(description)} chars). Keep it under {utils.MAX_FA_DESCRIPTION_LEN} characters.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        if await utils.find_user_team(interaction.user):
            return await interaction.followup.send(
                "🚫 You are already on a team! Use `/demand` to leave your team first.",
                ephemeral=True,
            )

        await db.upsert_free_agent(
            interaction.guild.id,
            interaction.user.id,
            region,
            position,
            description,
            str(datetime.datetime.now()),
        )
        config = await db.get_global_config(interaction.guild.id)
        await utils.assign_free_agent_role(interaction.guild, interaction.user, config)
        await interaction.followup.send(
            f"✅ Listed as **Free Agent** ({region} - {position})!",
            ephemeral=True,
        )

    @tree.command(name="free_agents", description="View available players")
    async def free_agents(interaction: discord.Interaction):
        await interaction.response.defer()
        agents = await db.get_free_agents(interaction.guild.id)
        if not agents:
            return await interaction.followup.send("🤷‍♂️ No Free Agents currently listed.")
        embed = discord.Embed(title="📄 Free Agency Market", color=discord.Color.teal())
        count = 0
        for agent in agents:
            uid, reg, pos, desc, _ = agent
            member = interaction.guild.get_member(uid)
            if member:
                embed.add_field(name=f"{pos} | {member.name} ({reg})", value=f"📝 {desc}", inline=False)
                count += 1
                if count >= 20:
                    embed.set_footer(text="Showing first 20 agents...")
                    break
        await interaction.followup.send(embed=embed)

    @tree.command(name="demand", description="Leave your current team (Uses Demand Limit)")
    async def demand(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        if not await utils.is_window_open(interaction.guild.id):
            return await interaction.followup.send(
                "❌ **Window Closed.** You cannot demand a release while the transfer window is closed.",
                ephemeral=True,
            )

        g_conf = await db.get_global_config(interaction.guild.id)
        if utils.is_team_manager(interaction.user, g_conf):
            return await interaction.followup.send(
                "🚫 **Team Managers cannot use `/demand`.** Transfer ownership to a teammate with `/tm_transfer` first.",
                ephemeral=True,
            )

        team_info = await utils.find_user_team(interaction.user)
        if not team_info:
            return await interaction.followup.send("❌ Not in a team.", ephemeral=True)
        team_role, logo, _, _ = team_info

        demand_limit = utils.get_demand_limit(g_conf)
        roster_limit = utils.get_roster_limit(g_conf)
        _, demands_used, _ = await db.get_player_stats(interaction.guild.id, interaction.user.id)

        if demands_used >= demand_limit:
            return await interaction.followup.send(
                f"🚫 **Demand Limit Reached!** ({demands_used}/{demand_limit})\nYou cannot leave your team.",
                ephemeral=True,
            )

        perm_members = await utils.get_permanent_members(interaction.guild.id, team_role)
        new_count = max(0, len(perm_members) - (1 if interaction.user in perm_members else 0))

        # Remove role BEFORE charging demand in DB so role-hierarchy errors never burn a demand
        try:
            await interaction.user.remove_roles(team_role)
        except discord.Forbidden:
            return await interaction.followup.send(
                f"❌ **Role Hierarchy Error:** I cannot remove **{team_role.name}**. Ask an Admin to move Proxima's role above it.",
                ephemeral=True,
            )

        await utils.strip_team_staff_roles(interaction.guild, interaction.user, g_conf)
        new_demands = await db.increment_demand(interaction.guild.id, interaction.user.id)
        demands_left = max(0, demand_limit - new_demands)

        await utils.assign_free_agent_role(interaction.guild, interaction.user, g_conf)

        desc = (
            f"{interaction.user.mention} has **Demanded Release** from the team.\n\n"
            f"⚠️ **Demands Left:** {demands_left}/{demand_limit}"
        )
        embed = utils.create_transaction_embed(
            interaction.guild,
            "Transfer Demand",
            desc,
            discord.Color.dark_grey(),
            team_role,
            logo,
            None,
            new_count,
            roster_limit,
        )
        await utils.send_to_channel(interaction.guild, embed)

        heads, assts = await utils.get_managers_of_team(interaction.guild, team_role)
        for mgr in heads + assts:
            if mgr.id != interaction.user.id:
                await utils.send_dm(mgr, content=f"📢 {interaction.user.name} has left your team.")

        await utils.check_and_alert_low_demands(interaction.user, new_demands, demand_limit)
        await interaction.followup.send(
            f"👋 Left **{team_role.name}**.\nDemands remaining: **{demands_left}/{demand_limit}**",
            ephemeral=True,
        )

    @tree.command(name="team_view", description="View a specific team's roster")
    async def team_view(interaction: discord.Interaction, team: discord.Role):
        await interaction.response.defer(ephemeral=True)

        data = await db.get_team_data(team.id)
        if not data:
            return await interaction.followup.send("❌ Not a registered team.", ephemeral=True)
        g_conf = await db.get_global_config(interaction.guild.id)
        mgr_id = g_conf[1] if g_conf else 0
        asst_id = g_conf[2] if g_conf else 0
        logo = data[1]
        header_emoji = logo if (logo and "http" not in logo) else "🛡️"

        permanent_members = await utils.get_permanent_members(interaction.guild.id, team)
        members_formatted = utils.format_roster_list(permanent_members, mgr_id, asst_id)
        player_str = "\n".join(members_formatted) if members_formatted else "*No players.*"
        if len(player_str) > 4000:
            player_str = player_str[:3990] + "\n*...list truncated*"

        embed = discord.Embed(title=f"{header_emoji} {team.name} Roster", color=team.color)
        if logo and "http" in logo:
            embed.set_thumbnail(url=logo)
        embed.description = player_str
        embed.set_footer(text=f"Total: {len(permanent_members)}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @tree.command(name="test_card", description="TEST: Generates a sample signing card")
    async def test_card(interaction: discord.Interaction):
        await interaction.response.defer()
        try:
            color = interaction.user.top_role.color
            if color == discord.Color.default():
                color = discord.Color.dark_grey()
            file = await utils.generate_transaction_card(interaction.user, "Test Team", color, "TEST CARD")
            await interaction.followup.send("🖼️ **Test Image Generation:**", file=file)
        except Exception as e:
            await interaction.followup.send(f"❌ Error: {e}")
