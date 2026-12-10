import os
import traceback
import asyncpg
import discord
from discord import app_commands
from discord.ext import tasks

import db
import utils
from keep_alive import keep_alive
from commands.admin import register_admin_commands
from commands.manager import (
    register_manager_commands,
    handle_transfer_button,
    handle_loan_button,
)
from commands.player import register_player_commands
from commands.help_cmd import register_help_command

# --- CONFIGURATION ---
TOKEN = os.environ.get("TOKEN")
# Optional channel lock for testing (e.g. set ALLOWED_CHANNEL_ID=<id> locally for Proxima [Beta]).
# Leave unset or 0 in production (Render) so the live bot works in all channels.
ALLOWED_CHANNEL_ID = int(os.environ.get("ALLOWED_CHANNEL_ID", "0") or 0)
utils.check_and_download_font()


async def safe_send_error(interaction: discord.Interaction, message: str) -> None:
    """Safely sends an ephemeral error message whether or not the interaction was already deferred."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except (discord.NotFound, discord.HTTPException):
        # Interaction token expired or message/channel is no longer reachable
        pass


class ProximaTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Block DMs for all slash commands cleanly instead of crashing on interaction.guild.id
        if interaction.guild is None:
            await safe_send_error(
                interaction,
                "❌ Proxima commands can only be used inside a Discord server.",
            )
            return False

        # Enforce optional single-channel lock (even for Server Owners and Admins)
        if ALLOWED_CHANNEL_ID and interaction.channel_id != ALLOWED_CHANNEL_ID:
            await safe_send_error(
                interaction,
                f"🧪 This bot instance is restricted to <#{ALLOWED_CHANNEL_ID}>.",
            )
            return False

        return True


class LeagueBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.all())
        self.tree = ProximaTree(self)

    async def setup_hook(self):
        await db.init_db()
        print("✅ Connected to PostgreSQL database.")
        if ALLOWED_CHANNEL_ID:
            print(f"🧪 Channel lock active: commands restricted to channel ID {ALLOWED_CHANNEL_ID}")
        if not self.loan_expiry_loop.is_running():
            self.loan_expiry_loop.start()
        await self.tree.sync()

    @tasks.loop(seconds=60)
    async def loan_expiry_loop(self):
        """Removes expired 6-hour loan roles automatically (survives restarts)."""
        try:
            expired = await db.get_expired_loans()
            for active_loan_id, guild_id, user_id, team_role_id in expired:
                guild = self.get_guild(guild_id)
                if guild:
                    member = guild.get_member(user_id)
                    role = guild.get_role(team_role_id)
                    if member and role and role in member.roles:
                        try:
                            await member.remove_roles(role, reason="6-hour Proxima loan expired")
                        except Exception as e:
                            print(f"⚠️ Could not remove expired loan role {team_role_id} from {user_id}: {e}")
                await db.delete_active_loan(active_loan_id)
        except Exception as e:
            print(f"⚠️ Loan expiry loop error: {e}")

    @loan_expiry_loop.before_loop
    async def before_loan_expiry_loop(self):
        await self.wait_until_ready()

    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type == discord.InteractionType.component and interaction.data:
            custom_id = interaction.data.get("custom_id", "")
            try:
                if custom_id.startswith(("transfer_accept:", "transfer_decline:")):
                    await handle_transfer_button(self, interaction, custom_id)
                elif custom_id.startswith(("loan_accept:", "loan_decline:")):
                    await handle_loan_button(self, interaction, custom_id)
            except discord.Forbidden:
                await safe_send_error(
                    interaction,
                    "❌ **Missing Permissions:** Make sure Proxima's role is above the team/staff roles and it can send messages in the contract channel.",
                )
            except Exception as e:
                print(f"⚠️ Button interaction error ({custom_id}): {e}\n{traceback.format_exc()}")
                await safe_send_error(
                    interaction,
                    "⚠️ Something went wrong processing that button. Please try again.",
                )

    async def close(self):
        if self.loan_expiry_loop.is_running():
            self.loan_expiry_loop.cancel()
        await utils.close_http_session()
        await db.close_db()
        await super().close()

    async def on_ready(self):
        print(f"✅ LOGGED IN AS: {self.user}")


client = LeagueBot()

# --- REGISTER MODULAR COMMAND PACKS ---
register_admin_commands(client)
register_manager_commands(client)
register_player_commands(client)
register_help_command(client)


# --- GLOBAL ERROR HANDLER ---
@client.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    # Unwrap CommandInvokeError so we inspect the real underlying exception
    original = error.original if isinstance(error, app_commands.CommandInvokeError) else error

    if isinstance(error, app_commands.CheckFailure):
        # Already handled by ProximaTree.interaction_check
        return

    if isinstance(error, app_commands.CommandOnCooldown):
        await safe_send_error(
            interaction,
            f"⏳ **Take a breather!** Try again in {int(error.retry_after)}s.",
        )
    elif isinstance(error, app_commands.BotMissingPermissions) or isinstance(original, discord.Forbidden):
        await safe_send_error(
            interaction,
            "❌ **Missing Permissions:** Check that Proxima's role is above the team/staff roles in Server Settings → Roles and that it can post in the contract channel.",
        )
    elif isinstance(error, app_commands.MissingPermissions):
        await safe_send_error(interaction, "❌ You don't have permission to use this command.")
    elif isinstance(original, discord.NotFound):
        # Expired interaction token or deleted message/channel
        print(f"⚠️ Discord NotFound in /{interaction.command.name if interaction.command else 'unknown'}: {original}")
    elif isinstance(original, asyncpg.PostgresError):
        print(f"⚠️ Database error in /{interaction.command.name if interaction.command else 'unknown'}: {original}\n{traceback.format_exc()}")
        await safe_send_error(
            interaction,
            "⚠️ **Database Busy:** The database is waking up or temporarily unavailable. Please retry in a few seconds.",
        )
    elif isinstance(original, discord.HTTPException):
        print(f"⚠️ Discord HTTP error in /{interaction.command.name if interaction.command else 'unknown'}: {original}")
        await safe_send_error(
            interaction,
            "⚠️ **Discord API Error:** Please wait a moment and try again.",
        )
    else:
        cmd_name = interaction.command.name if interaction.command else "unknown"
        print(f"⚠️ Unhandled error in /{cmd_name}: {original}\n{traceback.format_exc()}")
        await safe_send_error(
            interaction,
            "⚠️ **Something went wrong** running that command. Please try again in a moment.",
        )


# --- STARTUP ---
print("System: Loading Proxima V19.2 (Hardened Error Handling + Channel Lock + Async Cards)...")
if TOKEN:
    try:
        keep_alive()
        client.run(TOKEN)
    except Exception as e:
        print(f"❌ Error: {e}")
