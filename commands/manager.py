import asyncio
import datetime
import io

import discord

import db
import utils


# --- PERSISTENT BUTTON VIEWS ---

def build_transfer_view(transfer_id: int, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Accept Transfer",
            style=discord.ButtonStyle.green,
            emoji="✅",
            custom_id=f"transfer_accept:{transfer_id}",
            disabled=disabled,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Decline",
            style=discord.ButtonStyle.red,
            emoji="❌",
            custom_id=f"transfer_decline:{transfer_id}",
            disabled=disabled,
        )
    )
    return view


def build_loan_view(loan_id: int, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Accept Loan (6h)",
            style=discord.ButtonStyle.green,
            emoji="🤝",
            custom_id=f"loan_accept:{loan_id}",
            disabled=disabled,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Decline",
            style=discord.ButtonStyle.red,
            emoji="❌",
            custom_id=f"loan_decline:{loan_id}",
            disabled=disabled,
        )
    )
    return view


# --- PERSISTENT TRANSFER BUTTON HANDLER (DIRECT TO TARGETED PLAYER DM) ---

async def handle_transfer_button(client: discord.Client, interaction: discord.Interaction, custom_id: str) -> None:
    action, id_str = custom_id.split(":", 1)
    try:
        transfer_id = int(id_str)
    except ValueError:
        return await interaction.response.send_message("❌ Invalid transfer reference.", ephemeral=True)

    await interaction.response.defer(ephemeral=True)

    record = await db.get_pending_transfer(transfer_id)
    if not record:
        return await interaction.followup.send(
            "⚠️ This transfer offer has already been processed or expired.",
            ephemeral=True,
        )

    _, guild_id, player_id, from_team_id, to_team_id, to_manager_id, logo, created_at = record

    if interaction.user.id != player_id:
        return await interaction.followup.send(
            "❌ Only the targeted player can respond to this transfer offer.",
            ephemeral=True,
        )

    if created_at and (datetime.datetime.now(datetime.timezone.utc) - created_at).total_seconds() > 86400:
        await db.delete_pending_transfer(transfer_id)
        disabled_view = build_transfer_view(transfer_id, disabled=True)
        try:
            await interaction.message.edit(content="⌛ **Transfer Offer Expired (24h).**", view=disabled_view)
        except Exception:
            pass
        return await interaction.followup.send("⌛ This transfer offer has expired (24h).", ephemeral=True)

    guild = client.get_guild(guild_id)
    if not guild:
        await db.delete_pending_transfer(transfer_id)
        return await interaction.followup.send("❌ Server is no longer available.", ephemeral=True)

    to_manager = guild.get_member(to_manager_id) or client.get_user(to_manager_id)

    if action == "transfer_decline":
        claimed = await db.claim_pending_transfer(transfer_id)
        if not claimed:
            return await interaction.followup.send("⚠️ This transfer offer was already processed.", ephemeral=True)
        if to_manager:
            await utils.send_dm(to_manager, f"❌ Transfer offer for **{interaction.user.name}** was DECLINED.")
        disabled_view = build_transfer_view(transfer_id, disabled=True)
        try:
            await interaction.message.edit(content="❌ **Transfer Declined.**", view=disabled_view)
        except Exception:
            pass
        return

    # action == "transfer_accept"
    if not await utils.is_window_open(guild.id):
        return await interaction.followup.send("❌ **Transfer Window is CLOSED.**", ephemeral=True)

    try:
        member = guild.get_member(player_id)
        if not member:
            await db.delete_pending_transfer(transfer_id)
            return await interaction.followup.send("❌ You are no longer in that server.", ephemeral=True)

        g_config = await db.get_global_config(guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Server config is missing.", ephemeral=True)

        if utils.is_team_manager(member, g_config):
            await db.delete_pending_transfer(transfer_id)
            disabled_view = build_transfer_view(transfer_id, disabled=True)
            await interaction.message.edit(
                content="🚫 **Transfer Blocked:** Team Managers cannot be transferred. Transfer ownership with `/tm_transfer` first.",
                view=disabled_view,
            )
            return

        from_team = guild.get_role(from_team_id)
        to_team = guild.get_role(to_team_id)
        if not from_team or not to_team:
            await db.delete_pending_transfer(transfer_id)
            return await interaction.followup.send("❌ One of the team roles no longer exists.", ephemeral=True)

        # Verify player is still permanently on from_team
        current_team_info = await utils.find_user_team(member)
        if not current_team_info or current_team_info[0].id != from_team.id:
            await db.delete_pending_transfer(transfer_id)
            disabled_view = build_transfer_view(transfer_id, disabled=True)
            await interaction.message.edit(
                content="⚠️ **Transfer Cancelled (You are no longer on that team).**",
                view=disabled_view,
            )
            return

        # Re-check demand limit
        demand_limit = utils.get_demand_limit(g_config)
        _, demands_used, _ = await db.get_player_stats(guild.id, member.id)
        if demands_used >= demand_limit:
            await db.delete_pending_transfer(transfer_id)
            disabled_view = build_transfer_view(transfer_id, disabled=True)
            await interaction.message.edit(
                content="🚫 **Transfer Blocked:** You have already switched too many teams (0 demands left).",
                view=disabled_view,
            )
            return

        # Re-check global roster limit on destination team (excluding active loans)
        roster_limit = utils.get_roster_limit(g_config)
        to_perm_members = await utils.get_permanent_members(guild.id, to_team)
        if roster_limit > 0 and len(to_perm_members) >= roster_limit:
            return await interaction.followup.send(
                f"❌ **{to_team.name}** roster is full ({len(to_perm_members)}/{roster_limit})! Transfer cannot be completed.",
                ephemeral=True,
            )

        # Atomically claim the transfer row right before mutating roles/stats
        claimed = await db.claim_pending_transfer(transfer_id)
        if not claimed:
            return await interaction.followup.send("⚠️ This transfer offer has already been processed.", ephemeral=True)

        new_count = len(to_perm_members) + (0 if member in to_perm_members else 1)

        # Notify old team's managers before/after role swap
        old_heads, old_assts = await utils.get_managers_of_team(guild, from_team)

        await member.remove_roles(from_team)
        await utils.strip_team_staff_roles(guild, member, g_config)
        await member.add_roles(to_team)
        await utils.cleanup_free_agent(guild, member)

        new_demands = await db.increment_demand(guild.id, member.id)
        demands_left = max(0, demand_limit - new_demands)

        data = await db.get_team_data(to_team.id)
        custom_bg = data[2] if data and len(data) > 2 else None
        custom_bg_data = data[3] if data and len(data) > 3 else None

        desc = (
            f"🚨 **TRANSFER NEWS** 🚨\n\n"
            f"{member.mention} has been transferred\n"
            f"From: {from_team.mention}\n"
            f"To: {to_team.mention}\n\n"
            f"⚠️ **Demands Left:** {demands_left}/{demand_limit}"
        )

        embed = utils.create_transaction_embed(
            guild,
            "Official Transfer",
            desc,
            discord.Color.purple(),
            to_team,
            logo,
            to_manager,
            new_count,
            roster_limit,
        )

        card_bytes = None
        try:
            card_bytes = await utils.generate_transaction_card_bytes(
                member,
                to_team.name,
                to_team.color,
                "OFFICIAL TRANSFER",
                custom_bg,
                custom_bg_data,
            )
            embed.set_image(url="attachment://transaction.png")
            await utils.send_to_channel(
                guild,
                embed,
                discord.File(io.BytesIO(card_bytes), filename="transaction.png"),
            )
        except Exception:
            embed.set_image(url=None)
            await utils.send_to_channel(guild, embed)

        dm_file = discord.File(io.BytesIO(card_bytes), filename="transaction.png") if card_bytes else None
        await utils.send_dm(
            member,
            content=f"✅ You have officially transferred to **{to_team.name}**! (Demands left: {demands_left}/{demand_limit})",
            embed=embed,
            file=dm_file,
        )
        await utils.check_and_alert_low_demands(member, new_demands, demand_limit)

        if to_manager:
            await utils.send_dm(to_manager, f"✅ **{member.name}** ACCEPTED your transfer offer to **{to_team.name}**!")

        # Notify old team's TM/AM
        for old_mgr in old_heads + old_assts:
            if old_mgr.id != member.id:
                await utils.send_dm(
                    old_mgr,
                    content=f"📢 **{member.name}** accepted a direct transfer from **{from_team.name}** to **{to_team.name}**.",
                )

        disabled_view = build_transfer_view(transfer_id, disabled=True)
        await interaction.message.edit(content="✅ **Transfer Approved!**", view=disabled_view)

    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)


# --- PERSISTENT LOAN BUTTON HANDLER (IN CONTRACT CHANNEL) ---

async def handle_loan_button(client: discord.Client, interaction: discord.Interaction, custom_id: str) -> None:
    action, id_str = custom_id.split(":", 1)
    try:
        loan_id = int(id_str)
    except ValueError:
        return await interaction.response.send_message("❌ Invalid loan reference.", ephemeral=True)

    await interaction.response.defer(ephemeral=True)

    record = await db.get_pending_loan(loan_id)
    if not record:
        return await interaction.followup.send(
            "⚠️ This loan request has already been processed or expired.",
            ephemeral=True,
        )

    _, guild_id, player_id, to_team_id, to_manager_id, logo, created_at = record

    if interaction.user.id != player_id:
        return await interaction.followup.send(
            "❌ Only the targeted player can accept or decline this loan offer.",
            ephemeral=True,
        )

    if created_at and (datetime.datetime.now(datetime.timezone.utc) - created_at).total_seconds() > 86400:
        await db.delete_pending_loan(loan_id)
        disabled_view = build_loan_view(loan_id, disabled=True)
        try:
            await interaction.message.edit(content="⌛ **Loan Offer Expired (24h).**", view=disabled_view)
        except Exception:
            pass
        return await interaction.followup.send("⌛ This loan offer has expired (24h).", ephemeral=True)

    guild = client.get_guild(guild_id)
    if not guild:
        await db.delete_pending_loan(loan_id)
        return await interaction.followup.send("❌ Server is no longer available.", ephemeral=True)

    to_manager = guild.get_member(to_manager_id) or client.get_user(to_manager_id)

    if action == "loan_decline":
        claimed = await db.claim_pending_loan(loan_id)
        if not claimed:
            return await interaction.followup.send("⚠️ This loan request was already processed.", ephemeral=True)
        if to_manager:
            await utils.send_dm(to_manager, f"❌ **{interaction.user.name}** DECLINED your loan offer.")
        disabled_view = build_loan_view(loan_id, disabled=True)
        try:
            await interaction.message.edit(content=f"❌ **Loan Declined** by {interaction.user.mention}.", view=disabled_view)
        except Exception:
            pass
        return

    # action == "loan_accept" (allowed even when transfer window is CLOSED)

    try:
        member = guild.get_member(player_id)
        if not member:
            await db.delete_pending_loan(loan_id)
            return await interaction.followup.send("❌ Player missing from server.", ephemeral=True)

        g_config = await db.get_global_config(guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Server config is missing.", ephemeral=True)

        to_team = guild.get_role(to_team_id)
        if not to_team:
            await db.delete_pending_loan(loan_id)
            return await interaction.followup.send("❌ Team role no longer exists.", ephemeral=True)

        # Re-check cumulative team & player loan limits
        team_loan_limit = utils.get_team_loan_limit(g_config)
        player_loan_limit = utils.get_player_loan_limit(g_config)
        team_loans_used = await db.get_team_loans_used(guild.id, to_team.id)
        _, _, player_loans_used = await db.get_player_stats(guild.id, member.id)

        if team_loan_limit > 0 and team_loans_used >= team_loan_limit:
            await db.delete_pending_loan(loan_id)
            disabled_view = build_loan_view(loan_id, disabled=True)
            await interaction.message.edit(
                content=f"❌ **Loan Cancelled:** **{to_team.name}** has reached its team loan limit ({team_loans_used}/{team_loan_limit}).",
                view=disabled_view,
            )
            return

        if player_loan_limit > 0 and player_loans_used >= player_loan_limit:
            await db.delete_pending_loan(loan_id)
            disabled_view = build_loan_view(loan_id, disabled=True)
            await interaction.message.edit(
                content=f"❌ **Loan Cancelled:** {member.mention} has reached their player loan limit ({player_loans_used}/{player_loan_limit}).",
                view=disabled_view,
            )
            return

        # Atomically claim pending loan
        claimed = await db.claim_pending_loan(loan_id)
        if not claimed:
            return await interaction.followup.send("⚠️ This loan offer has already been processed.", ephemeral=True)

        _, expires_at = await db.create_active_loan(
            guild.id, member.id, to_team.id, duration_hours=utils.LOAN_DURATION_HOURS
        )
        new_team_loans = await db.increment_team_loans(guild.id, to_team.id)
        new_player_loans = await db.increment_player_loans(guild.id, member.id)

        await member.add_roles(to_team)

        exp_ts = int(expires_at.timestamp())
        data = await db.get_team_data(to_team.id)
        custom_bg = data[2] if data and len(data) > 2 else None
        custom_bg_data = data[3] if data and len(data) > 3 else None

        desc = (
            f"🤝 **OFFICIAL LOAN ({utils.LOAN_DURATION_HOURS} HOURS)**\n\n"
            f"{member.mention} has joined {to_team.mention} on a temporary loan!\n"
            f"⏳ **Expires:** <t:{exp_ts}:R> (<t:{exp_ts}:t>)\n"
            f"• **Team Loans Used:** {new_team_loans}/{team_loan_limit}\n"
            f"• **Player Loans Used:** {new_player_loans}/{player_loan_limit}\n"
            f"*(Does not count toward roster limit or consume a demand.)*"
        )

        embed = utils.create_transaction_embed(
            guild,
            f"{to_team.name} Loan",
            desc,
            discord.Color.teal(),
            to_team,
            logo,
            to_manager,
            roster_count=None,
            limit=None,
            footer_text=f"Temporary Loan • Auto-expires in {utils.LOAN_DURATION_HOURS} hours",
        )

        card_bytes = None
        try:
            card_bytes = await utils.generate_transaction_card_bytes(
                member,
                to_team.name,
                to_team.color,
                "OFFICIAL LOAN",
                custom_bg,
                custom_bg_data,
            )
            embed.set_image(url="attachment://transaction.png")
            await utils.send_to_channel(
                guild,
                embed,
                discord.File(io.BytesIO(card_bytes), filename="transaction.png"),
            )
        except Exception:
            embed.set_image(url=None)
            await utils.send_to_channel(guild, embed)

        dm_file = discord.File(io.BytesIO(card_bytes), filename="transaction.png") if card_bytes else None
        await utils.send_dm(
            member,
            content=f"🤝 You accepted a **{utils.LOAN_DURATION_HOURS}-hour loan** with **{to_team.name}** (expires <t:{exp_ts}:R>).",
            embed=embed,
            file=dm_file,
        )
        if to_manager:
            await utils.send_dm(to_manager, f"✅ **{member.name}** ACCEPTED your loan offer to **{to_team.name}**!")

        disabled_view = build_loan_view(loan_id, disabled=True)
        await interaction.message.edit(
            content=f"✅ **Loan Accepted** by {member.mention} (expires <t:{exp_ts}:R>).",
            view=disabled_view,
        )

    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)


# --- MANAGER SLASH COMMANDS ---

def register_manager_commands(client: discord.Client) -> None:
    tree = client.tree

    @tree.command(name="sign", description="Sign a free player to YOUR team")
    async def sign(interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer()

        if not await utils.is_window_open(interaction.guild.id):
            return await interaction.followup.send("❌ **Window Closed.**")

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.")
        if not utils.is_manager_or_asst(interaction.user, g_config):
            return await interaction.followup.send("❌ Not Authorized. Managers or Assistant Managers only.")

        if utils.is_team_manager(player, g_config):
            return await interaction.followup.send("🚫 Team Managers cannot be signed. They must transfer ownership with `/tm_transfer` first.")

        team_info = await utils.find_user_team(interaction.user)
        if not team_info:
            return await interaction.followup.send("❌ You don't belong to a registered team.")
        team_role, logo, custom_bg, custom_bg_data = team_info

        target_team = await utils.find_user_team(player)
        if target_team and target_team[0].id == team_role.id:
            return await interaction.followup.send("⚠️ Already permanently on your team.")
        if target_team:
            return await interaction.followup.send("🚫 Player is on another team. Use `/transfer`.")

        # Demand limit check: players with 0 demands left cannot join another team
        demand_limit = utils.get_demand_limit(g_config)
        _, demands_used, _ = await db.get_player_stats(interaction.guild.id, player.id)
        if demands_used >= demand_limit:
            return await interaction.followup.send(
                f"🚫 **{player.name}** has no demands left ({demands_used}/{demand_limit}) and cannot join another team."
            )

        roster_limit = utils.get_roster_limit(g_config)
        perm_members = await utils.get_permanent_members(interaction.guild.id, team_role)
        if roster_limit > 0 and len(perm_members) >= roster_limit:
            return await interaction.followup.send(f"❌ Roster Full! ({len(perm_members)}/{roster_limit})")

        new_count = len(perm_members) + (0 if player in perm_members else 1)

        await player.add_roles(team_role)
        await utils.cleanup_free_agent(interaction.guild, player)

        desc = f"The {team_role.mention} have **signed** {player.mention}"
        embed = utils.create_transaction_embed(
            interaction.guild,
            f"{team_role.name} Transaction",
            desc,
            discord.Color.blue(),
            team_role,
            logo,
            interaction.user,
            new_count,
            roster_limit,
        )

        card_bytes = None
        try:
            card_bytes = await utils.generate_transaction_card_bytes(
                player, team_role.name, team_role.color, "OFFICIAL SIGNING", custom_bg, custom_bg_data
            )
            embed.set_image(url="attachment://transaction.png")
            await utils.send_to_channel(
                interaction.guild,
                embed,
                discord.File(io.BytesIO(card_bytes), filename="transaction.png"),
            )
        except Exception as e:
            embed.set_image(url=None)
            await interaction.followup.send(f"⚠️ Signed, but image error: {e}")
            await utils.send_to_channel(interaction.guild, embed)

        dm_file = discord.File(io.BytesIO(card_bytes), filename="transaction.png") if card_bytes else None
        await utils.send_dm(player, content=f"✅ You have been signed to **{team_role.name}**!", embed=embed, file=dm_file)
        await interaction.followup.send("✅ Player Signed!")

    @tree.command(name="release", description="Release a player from your team (Consumes 1 demand)")
    async def release(interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer(ephemeral=True)

        if not await utils.is_window_open(interaction.guild.id):
            return await interaction.followup.send("❌ Window Closed.", ephemeral=True)

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
        if not utils.is_manager_or_asst(interaction.user, g_config):
            return await interaction.followup.send("❌ Not Authorized. Managers or Assistant Managers only.", ephemeral=True)

        if player.id == interaction.user.id:
            return await interaction.followup.send("❌ You cannot release yourself. Use `/demand` instead.", ephemeral=True)

        if utils.is_team_manager(player, g_config):
            return await interaction.followup.send(
                "🚫 Team Managers cannot be released. They must transfer ownership with `/tm_transfer` first.",
                ephemeral=True,
            )

        # Block AM releasing another AM (only TM can release an AM)
        if utils.is_asst_manager(player, g_config) and not utils.is_team_manager(interaction.user, g_config):
            return await interaction.followup.send(
                "❌ Assistant Managers cannot release another Assistant Manager. Only the Team Manager can.",
                ephemeral=True,
            )

        team_info = await utils.find_user_team(interaction.user)
        if not team_info:
            return await interaction.followup.send("❌ You don't belong to a registered team.", ephemeral=True)
        team_role, logo, custom_bg, custom_bg_data = team_info

        target_team = await utils.find_user_team(player)
        if not target_team or target_team[0].id != team_role.id:
            return await interaction.followup.send("⚠️ Player is not permanently on your team.", ephemeral=True)

        roster_limit = utils.get_roster_limit(g_config)
        demand_limit = utils.get_demand_limit(g_config)
        perm_members = await utils.get_permanent_members(interaction.guild.id, team_role)
        new_count = max(0, len(perm_members) - (1 if player in perm_members else 0))

        await player.remove_roles(team_role)
        await utils.strip_team_staff_roles(interaction.guild, player, g_config)
        await utils.assign_free_agent_role(interaction.guild, player, g_config)

        # Release consumes 1 demand (allowed even at max demands, then blocks future signings)
        new_demands = await db.increment_demand(interaction.guild.id, player.id)
        demands_left = max(0, demand_limit - new_demands)

        desc = (
            f"The **{team_role.name}** have **released** {player.mention}\n\n"
            f"⚠️ **Demands Left:** {demands_left}/{demand_limit}"
        )
        embed = utils.create_transaction_embed(
            interaction.guild,
            f"{team_role.name} Transaction",
            desc,
            discord.Color.red(),
            team_role,
            logo,
            interaction.user,
            new_count,
            roster_limit,
        )

        card_bytes = None
        try:
            card_bytes = await utils.generate_transaction_card_bytes(
                player, team_role.name, team_role.color, "OFFICIAL RELEASE", custom_bg, custom_bg_data
            )
            embed.set_image(url="attachment://transaction.png")
            await utils.send_to_channel(
                interaction.guild,
                embed,
                discord.File(io.BytesIO(card_bytes), filename="transaction.png"),
            )
        except Exception:
            embed.set_image(url=None)
            await utils.send_to_channel(interaction.guild, embed)

        dm_file = discord.File(io.BytesIO(card_bytes), filename="transaction.png") if card_bytes else None
        await utils.send_dm(
            player,
            content=f"⚠️ You were released from **{team_role.name}**. (Demands left: {demands_left}/{demand_limit})",
            embed=embed,
            file=dm_file,
        )
        await utils.check_and_alert_low_demands(player, new_demands, demand_limit)
        await interaction.followup.send(f"✅ Released **{player.name}**! (Demands left: {demands_left}/{demand_limit})", ephemeral=True)

    @tree.command(name="transfer", description="Send a direct transfer offer to a player on another team")
    async def transfer(interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer(ephemeral=True)

        if not await utils.is_window_open(interaction.guild.id):
            return await interaction.followup.send("❌ **Window CLOSED.**", ephemeral=True)

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
        if not utils.is_manager_or_asst(interaction.user, g_config):
            return await interaction.followup.send("❌ Not Authorized. Managers or Assistant Managers only.", ephemeral=True)

        if utils.is_team_manager(player, g_config):
            return await interaction.followup.send(
                "🚫 Team Managers cannot be transferred. They must transfer ownership with `/tm_transfer` first.",
                ephemeral=True,
            )

        my_team_info = await utils.find_user_team(interaction.user)
        if not my_team_info:
            return await interaction.followup.send("❌ You don't belong to a registered team.", ephemeral=True)
        my_team_role, my_logo, _, _ = my_team_info

        target_team_info = await utils.find_user_team(player)
        if not target_team_info:
            return await interaction.followup.send("⚠️ Player is not permanently on another team. Use `/sign` instead.", ephemeral=True)
        target_team_role = target_team_info[0]

        if my_team_role.id == target_team_role.id:
            return await interaction.followup.send("⚠️ Already on your team!", ephemeral=True)

        # Check player's demand limit upfront
        demand_limit = utils.get_demand_limit(g_config)
        _, demands_used, _ = await db.get_player_stats(interaction.guild.id, player.id)
        if demands_used >= demand_limit:
            return await interaction.followup.send(
                f"🚫 **{player.name}** has already switched too many teams ({demands_used}/{demand_limit} demands used).",
                ephemeral=True,
            )

        # Check buying team's global roster limit upfront
        roster_limit = utils.get_roster_limit(g_config)
        my_perm_members = await utils.get_permanent_members(interaction.guild.id, my_team_role)
        if roster_limit > 0 and len(my_perm_members) >= roster_limit:
            return await interaction.followup.send(
                f"❌ Your roster is full ({len(my_perm_members)}/{roster_limit})!",
                ephemeral=True,
            )

        transfer_id = await db.create_pending_transfer(
            interaction.guild.id,
            player.id,
            target_team_role.id,
            my_team_role.id,
            interaction.user.id,
            my_logo,
        )
        view = build_transfer_view(transfer_id)
        dm_embed = discord.Embed(title="Transfer Offer 📝", color=discord.Color.gold())
        dm_embed.description = (
            f"**{interaction.user.mention}** wants to transfer you from **{target_team_role.name}** "
            f"to **{my_team_role.name}**.\n\n"
            f"⚠️ Accepting will consume **1 demand** (you currently have **{demand_limit - demands_used}/{demand_limit}** left).\n"
            f"Do you accept?"
        )

        if await utils.send_dm(player, embed=dm_embed, view=view):
            await interaction.followup.send(
                f"✅ **Transfer Offer Sent!** Waiting for {player.mention} to respond in DMs.",
                ephemeral=True,
            )
        else:
            await db.delete_pending_transfer(transfer_id)
            await interaction.followup.send(f"❌ Could not DM {player.mention} (their DMs may be closed).", ephemeral=True)

    @tree.command(name="loan", description="Request a 6-hour temporary loan for any player (Works even when window is closed)")
    async def loan(interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer(ephemeral=True)

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
        if not g_config[3]:
            return await interaction.followup.send("❌ Contract channel not configured in `/setup_global`.", ephemeral=True)
        if not utils.is_manager_or_asst(interaction.user, g_config):
            return await interaction.followup.send("❌ Not Authorized. Managers or Assistant Managers only.", ephemeral=True)

        my_team_info = await utils.find_user_team(interaction.user)
        if not my_team_info:
            return await interaction.followup.send("❌ You don't belong to a registered team.", ephemeral=True)
        my_team_role, my_logo, _, _ = my_team_info

        # Block loaning someone already permanently on your team or already actively loaned to your team
        target_perm_team = await utils.find_user_team(player)
        if target_perm_team and target_perm_team[0].id == my_team_role.id:
            return await interaction.followup.send("⚠️ That player is already permanently on your team.", ephemeral=True)

        active_roles = await db.get_active_loan_role_ids_for_user(interaction.guild.id, player.id)
        if my_team_role.id in active_roles:
            return await interaction.followup.send("⚠️ That player is already on an active loan with your team.", ephemeral=True)

        # Check cumulative team & player loan limits
        team_loan_limit = utils.get_team_loan_limit(g_config)
        player_loan_limit = utils.get_player_loan_limit(g_config)
        team_loans_used = await db.get_team_loans_used(interaction.guild.id, my_team_role.id)
        _, _, player_loans_used = await db.get_player_stats(interaction.guild.id, player.id)

        if team_loan_limit > 0 and team_loans_used >= team_loan_limit:
            return await interaction.followup.send(
                f"🚫 **{my_team_role.name}** has reached its team loan limit ({team_loans_used}/{team_loan_limit}).",
                ephemeral=True,
            )
        if player_loan_limit > 0 and player_loans_used >= player_loan_limit:
            return await interaction.followup.send(
                f"🚫 **{player.name}** has reached their player loan limit ({player_loans_used}/{player_loan_limit}).",
                ephemeral=True,
            )

        loan_id = await db.create_pending_loan(
            interaction.guild.id,
            player.id,
            my_team_role.id,
            interaction.user.id,
            my_logo,
        )
        view = build_loan_view(loan_id)
        req_embed = discord.Embed(
            title="🤝 Loan Offer Pending Approval",
            description=(
                f"{interaction.user.mention} (**{my_team_role.name}**) wants to loan {player.mention} "
                f"for **{utils.LOAN_DURATION_HOURS} hours**.\n\n"
                f"• **Team Loans:** {team_loans_used}/{team_loan_limit}\n"
                f"• **Player Loans:** {player_loans_used}/{player_loan_limit}\n"
                f"*(Temporary role only — does not affect roster limit or demands.)*\n\n"
                f"{player.mention}, click below to accept or decline."
            ),
            color=discord.Color.teal(),
        )
        if my_logo and "http" in my_logo:
            req_embed.set_thumbnail(url=my_logo)

        sent = await utils.send_to_channel(
            interaction.guild,
            req_embed,
            content=f"{player.mention} — you have a new loan offer from **{my_team_role.name}**!",
            view=view,
        )
        if sent:
            await interaction.followup.send(
                f"✅ **Loan Request Posted** in <#{g_config[3]}>! Waiting for {player.mention} to approve.",
                ephemeral=True,
            )
        else:
            await db.delete_pending_loan(loan_id)
            await interaction.followup.send(
                f"❌ Could not post to the configured contract channel (<#{g_config[3]}>). Check bot Send Messages permissions.",
                ephemeral=True,
            )

    @tree.command(name="decorate_transactions", description="Set custom contract background (Upload Image OR Link)")
    async def decorate_transactions(
        interaction: discord.Interaction,
        image_file: discord.Attachment = None,
        url: str = None,
    ):
        await interaction.response.defer(ephemeral=True)

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
        if not utils.is_manager_or_asst(interaction.user, g_config) and not utils.is_staff(interaction):
            return await interaction.followup.send("❌ Managers or Admins only.", ephemeral=True)

        team_info = await utils.find_user_team(interaction.user)
        if not team_info:
            return await interaction.followup.send("❌ You aren't managing a team.", ephemeral=True)
        team_role = team_info[0]

        if url and url.lower() in ["reset", "none", "remove"]:
            await db.set_team_transaction_image(team_role.id, None, None)
            return await interaction.followup.send(f"✅ **{team_role.name}** reverted to Proxima Default.", ephemeral=True)

        if image_file:
            if not image_file.content_type or not image_file.content_type.startswith("image/"):
                return await interaction.followup.send("❌ File must be an image.", ephemeral=True)
            if image_file.size > utils.MAX_UPLOAD_BYTES:
                return await interaction.followup.send("❌ Image must be 8 MB or smaller.", ephemeral=True)
            try:
                raw_bytes = await image_file.read()
                stored_bytes = await asyncio.to_thread(utils.process_uploaded_bg, raw_bytes)
            except Exception as e:
                return await interaction.followup.send(f"❌ Could not process image: {e}", ephemeral=True)

            await db.set_team_transaction_image(team_role.id, None, stored_bytes)
            preview_file = discord.File(io.BytesIO(stored_bytes), filename="preview.jpg")
            embed = discord.Embed(
                title="Background Updated",
                description="Your future signings will look like this (saved permanently):",
                color=discord.Color.green(),
            )
            embed.set_image(url="attachment://preview.jpg")
            return await interaction.followup.send(
                f"✅ **{team_role.name}** custom background set!",
                embed=embed,
                file=preview_file,
                ephemeral=True,
            )

        elif url:
            if not url.startswith("http"):
                return await interaction.followup.send("❌ Invalid Link.", ephemeral=True)
            await db.set_team_transaction_image(team_role.id, url, None)
            embed = discord.Embed(
                title="Background Updated",
                description="Your future signings will look like this:",
                color=discord.Color.green(),
            )
            embed.set_image(url=url)
            return await interaction.followup.send(
                f"✅ **{team_role.name}** custom background set!",
                embed=embed,
                ephemeral=True,
            )
        else:
            return await interaction.followup.send("❌ Provide an **Image File** OR a **URL**.", ephemeral=True)

    @tree.command(name="promote", description="Promote a player to Assistant Manager")
    async def promote(interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer()

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
        if not utils.is_team_manager(interaction.user, g_config) and not utils.is_staff(interaction):
            return await interaction.followup.send("❌ Head Managers only.", ephemeral=True)

        team_info = await utils.find_user_team(interaction.user)
        if not team_info:
            return await interaction.followup.send("❌ You aren't managing a team.", ephemeral=True)
        team_role = team_info[0]

        target_team = await utils.find_user_team(player)
        if not target_team or target_team[0].id != team_role.id:
            return await interaction.followup.send("❌ Player is not permanently on your team.", ephemeral=True)

        asst_role = interaction.guild.get_role(g_config[2])
        if not asst_role:
            return await interaction.followup.send("❌ Assistant Role not configured.", ephemeral=True)

        try:
            await player.add_roles(asst_role)
        except discord.Forbidden:
            return await interaction.followup.send(
                f"❌ **Role Hierarchy Error:** Move Proxima's role above **{asst_role.name}** in Server Settings → Roles.",
                ephemeral=True,
            )
        await interaction.followup.send(f"✅ Promoted {player.mention} to **Assistant Manager** of {team_role.name}!")

    @tree.command(name="tm_transfer", description="Transfer Team Ownership to another player")
    async def tm_transfer(interaction: discord.Interaction, player: discord.Member):
        await interaction.response.defer()

        g_config = await db.get_global_config(interaction.guild.id)
        if not g_config:
            return await interaction.followup.send("❌ Config not set.", ephemeral=True)

        mgr_role = interaction.guild.get_role(g_config[1])
        if not mgr_role:
            return await interaction.followup.send("❌ Manager role missing from config.", ephemeral=True)

        if mgr_role not in interaction.user.roles:
            return await interaction.followup.send("❌ You are not a Team Manager.", ephemeral=True)

        team_info = await utils.find_user_team(interaction.user)
        if not team_info:
            return await interaction.followup.send("❌ You don't have a team.", ephemeral=True)
        team_role = team_info[0]

        target_team = await utils.find_user_team(player)
        if not target_team or target_team[0].id != team_role.id:
            return await interaction.followup.send("❌ That player is not permanently on your team.", ephemeral=True)

        try:
            await player.add_roles(mgr_role)
        except discord.Forbidden:
            return await interaction.followup.send(
                f"❌ **Role Hierarchy Error:** Move Proxima's role above **{mgr_role.name}** in Server Settings → Roles.",
                ephemeral=True,
            )

        try:
            await interaction.user.remove_roles(mgr_role)
        except discord.Forbidden:
            try:
                await player.remove_roles(mgr_role)
            except Exception:
                pass
            return await interaction.followup.send(
                f"❌ **Role Hierarchy Error:** Could not remove **{mgr_role.name}** from you. Transfer rolled back.",
                ephemeral=True,
            )

        await interaction.followup.send(
            f"✅ **Ownership Transferred!**\n"
            f"{interaction.user.mention} ➝ {player.mention}\n"
            f"{player.mention} is now the Manager of **{team_role.name}**."
        )
