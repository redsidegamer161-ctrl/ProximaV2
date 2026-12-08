import os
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
utils.check_and_download_font()


class LeagueBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.all())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await db.init_db()
        print("✅ Connected to PostgreSQL database.")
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
            if custom_id.startswith(("transfer_accept:", "transfer_decline:")):
                await handle_transfer_button(self, interaction, custom_id)
            elif custom_id.startswith(("loan_accept:", "loan_decline:")):
                await handle_loan_button(self, interaction, custom_id)

    async def close(self):
        if self.loan_expiry_loop.is_running():
            self.loan_expiry_loop.cancel()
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
    if isinstance(error, app_commands.CommandOnCooldown):
        await interaction.response.send_message(
            f"⏳ **Take a breather!** Try again in {int(error.retry_after)}s.",
            ephemeral=True,
        )
    elif isinstance(error, app_commands.BotMissingPermissions):
        await interaction.response.send_message(
            "❌ I don't have permission to do that here.",
            ephemeral=True,
        )
    else:
        print(f"⚠️ ERROR: {error}")
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "⚠️ **System Busy:** Please wait a moment and try again.",
                    ephemeral=True,
                )
        except Exception:
            pass


# --- STARTUP ---
print("System: Loading Proxima V19 (Modular Revamp + Loans & Demand Economy)...")
if TOKEN:
    try:
        keep_alive()
        client.run(TOKEN)
    except Exception as e:
        print(f"❌ Error: {e}")
