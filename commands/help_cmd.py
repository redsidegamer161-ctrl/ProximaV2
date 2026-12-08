import discord

import utils


def register_help_command(client: discord.Client) -> None:
    tree = client.tree

    @tree.command(name="help", description="View the complete Proxima command directory and league rules")
    async def help_command(interaction: discord.Interaction):
        embed1 = discord.Embed(
            title="📘 Proxima Help — Player & Free Agent Commands",
            description="Commands available to all league players and free agents.",
            color=discord.Color.blue(),
        )
        embed1.add_field(
            name="`/looking_for_team [region] [position] [description]`",
            value="List yourself on the Free Agency Market (max 250 chars) and receive the Free Agent role. Blocked if you are already on a team.",
            inline=False,
        )
        embed1.add_field(
            name="`/free_agents`",
            value="Browse up to 20 recently posted Free Agents with their region, position, and pitch.",
            inline=False,
        )
        embed1.add_field(
            name="`/demand`",
            value="Leave your current team voluntarily while the window is **OPEN**. Consumes **1 demand** and assigns the Free Agent role. *(Team Managers must `/tm_transfer` first.)*",
            inline=False,
        )
        embed1.add_field(
            name="`/team_view [team]`",
            value="View any registered team's permanent roster with `(TM)` and `(AM)` tags.",
            inline=False,
        )
        embed1.add_field(
            name="`/test_card`",
            value="Generate a preview transaction card using your avatar and top role color.",
            inline=False,
        )
        embed1.set_footer(text="Page 1/4 • Use Previous / Next to browse categories")

        embed2 = discord.Embed(
            title="👔 Proxima Help — Manager (TM & AM) Commands",
            description="Commands for Team Managers and Assistant Managers of registered teams.",
            color=discord.Color.green(),
        )
        embed2.add_field(
            name="`/sign [player]`",
            value="Sign a free player to your team (window **OPEN**). Respects global roster limit and blocks players with `0` demands left. Consumes `0` demands.",
            inline=False,
        )
        embed2.add_field(
            name="`/release [player]`",
            value="Release a permanent teammate (window **OPEN**). Consumes **1 demand** and assigns the Free Agent role. Self-release, releasing a TM, and AM-releasing-AM are blocked.",
            inline=False,
        )
        embed2.add_field(
            name="`/transfer [player]`",
            value="Send a direct transfer offer to a player's DM (window **OPEN**). On acceptance, consumes **1 demand**, updates rosters, and notifies their old team's managers. *(Blocked on TMs or players at 0 demands.)*",
            inline=False,
        )
        embed2.add_field(
            name="`/loan [player]`",
            value="Post a **6-hour temporary loan** request in the contract channel for the player to approve. Works **even when the window is CLOSED**, uses `0` demands, and ignores roster limits.",
            inline=False,
        )
        embed2.add_field(
            name="`/decorate_transactions [image_file | url]`",
            value="Set a permanent custom card background (upload up to 8 MB or direct URL) or pass `reset` to restore default.",
            inline=False,
        )
        embed2.add_field(
            name="`/promote [player]` • `/tm_transfer [player]`",
            value="**TM Only:** Promote a permanent teammate to Assistant Manager (`/promote`) or hand over Team Manager ownership (`/tm_transfer`).",
            inline=False,
        )
        embed2.set_footer(text="Page 2/4 • Use Previous / Next to browse categories")

        embed3 = discord.Embed(
            title="🛡️ Proxima Help — Admin & Owner Commands",
            description="Server administration and league configuration tools.",
            color=discord.Color.red(),
        )
        embed3.add_field(
            name="`/setup_global`",
            value="Configure TM role, AM role, Free Agent role, Contract Channel, Global Roster Limit, Demand Limit, Team Loan Limit, and Player Loan Limit.",
            inline=False,
        )
        embed3.add_field(
            name="`/add_team [team_role] [logo]`",
            value="Register or update a team role with an emoji or image URL logo (uses the global roster limit).",
            inline=False,
        )
        embed3.add_field(
            name="`/team_delete [team_role]`",
            value="Unregister a team from the bot database without deleting the Discord role.",
            inline=False,
        )
        embed3.add_field(
            name="`/team_list`",
            value="Browse every registered team (1 team per page) showing `permanent players / roster limit`.",
            inline=False,
        )
        embed3.add_field(
            name="`/window [Open | Closed]`",
            value="Toggle the transfer window and broadcast the status. *(`/loan` remains open even when closed.)*",
            inline=False,
        )
        embed3.add_field(
            name="`/reset_config` • `/leave_other_servers`",
            value="`/reset_config` wipes **all** server config, teams, counters, and loans after confirmation. `/leave_other_servers` is Bot Owner only.",
            inline=False,
        )
        embed3.set_footer(text="Page 3/4 • Use Previous / Next to browse categories")

        embed4 = discord.Embed(
            title="📜 Proxima Help — Demand, Loan & TM Rules",
            description="How Proxima tracks player movement across a season.",
            color=discord.Color.gold(),
        )
        embed4.add_field(
            name="1. Demand Economy",
            value=(
                "• Joining via `/sign` costs **0 demands**.\n"
                "• Leaving via `/demand`, being `/release`d, or accepting a `/transfer` consumes **1 demand**.\n"
                "• At **1 demand left**, Proxima sends you a DM warning.\n"
                "• At **0 demands left**, you cannot `/demand`, `/transfer`, or be `/sign`ed by another team."
            ),
            inline=False,
        )
        embed4.add_field(
            name="2. 6-Hour Loan System",
            value=(
                "• Works on any player (even TMs or Free Agents) and even when the window is **CLOSED**.\n"
                "• Approved by the targeted player directly in the contract channel.\n"
                "• Excluded from permanent roster counts and lists; only the 6-hour timer removes the loaned role.\n"
                "• Both **Team Loan Limit** and **Player Loan Limit** are cumulative season counters."
            ),
            inline=False,
        )
        embed4.add_field(
            name="3. Team Manager Protection",
            value="No permanent transaction (`/sign`, `/release`, `/demand`, `/transfer`) can move a Team Manager. They must run `/tm_transfer` first.",
            inline=False,
        )
        embed4.set_footer(text="Page 4/4 • Proxima V19")

        view = utils.PaginatorView([embed1, embed2, embed3, embed4], timeout=120)
        await interaction.response.send_message(embed=embed1, view=view, ephemeral=True)
