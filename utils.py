import asyncio
import datetime
import io
import os
import random
import urllib.request

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont

import db

DEFAULT_BG_FILE = "proxima_default.jpg"
BANNERS_DIR = "banners"
BANNER_EXTS = (".png", ".jpg", ".jpeg", ".webp")
MAX_UPLOAD_BYTES = 8 * 1024 * 1024   # 8 MB upload cap for /decorate_transactions
MAX_FA_DESCRIPTION_LEN = 250         # Keeps /free_agents embed under Discord's 6,000-char cap
LOAN_DURATION_HOURS = 6

# In-memory shuffle queue so random banners never repeat back-to-back
_banner_queue: list[str] = []
_last_banner: str | None = None


def check_and_download_font() -> None:
    if not os.path.exists("font.ttf"):
        print("System: Font missing. Downloading Roboto-Bold...")
        try:
            url = "https://github.com/google/fonts/raw/main/apache/roboto/Roboto-Bold.ttf"
            urllib.request.urlretrieve(url, "font.ttf")
            print("System: Font downloaded successfully!")
        except Exception as e:
            print(f"System: Could not download font. Text will be small. Error: {e}")


def _pick_random_banner() -> str | None:
    """Picks the next banner from banners/ using a shuffle queue to avoid back-to-back repeats."""
    global _banner_queue, _last_banner
    if not os.path.isdir(BANNERS_DIR):
        return None

    available = [
        os.path.join(BANNERS_DIR, f)
        for f in os.listdir(BANNERS_DIR)
        if f.lower().endswith(BANNER_EXTS) and os.path.isfile(os.path.join(BANNERS_DIR, f))
    ]
    if not available:
        _banner_queue.clear()
        return None

    # Keep only still-existing files in the queue
    available_set = set(available)
    _banner_queue = [p for p in _banner_queue if p in available_set]

    if not _banner_queue:
        _banner_queue = list(available)
        random.shuffle(_banner_queue)
        # Prevent immediate repeat across reshuffle boundary when 2+ banners exist
        if len(_banner_queue) > 1 and _banner_queue[-1] == _last_banner:
            _banner_queue[0], _banner_queue[-1] = _banner_queue[-1], _banner_queue[0]

    chosen = _banner_queue.pop()
    _last_banner = chosen
    return chosen


# --- ROLE & PERMISSION HELPERS ---

def is_staff(interaction: discord.Interaction) -> bool:
    return interaction.user.guild_permissions.administrator


def is_team_manager(member: discord.Member, g_config) -> bool:
    if not g_config or not g_config[1]:
        return False
    return any(r.id == g_config[1] for r in member.roles)


def is_asst_manager(member: discord.Member, g_config) -> bool:
    if not g_config or not g_config[2]:
        return False
    return any(r.id == g_config[2] for r in member.roles)


def is_manager_or_asst(member: discord.Member, g_config) -> bool:
    return is_team_manager(member, g_config) or is_asst_manager(member, g_config)


async def is_window_open(guild_id: int) -> bool:
    config = await db.get_global_config(guild_id)
    if not config:
        return True
    try:
        return config[5] == 1
    except IndexError:
        return True


def get_roster_limit(g_config) -> int:
    if not g_config or len(g_config) < 8 or g_config[7] is None:
        return 20
    return g_config[7]


def get_demand_limit(g_config) -> int:
    if not g_config or len(g_config) < 7 or g_config[6] is None:
        return 3
    return g_config[6]


def get_team_loan_limit(g_config) -> int:
    if not g_config or len(g_config) < 9 or g_config[8] is None:
        return 3
    return g_config[8]


def get_player_loan_limit(g_config) -> int:
    if not g_config or len(g_config) < 10 or g_config[9] is None:
        return 3
    return g_config[9]


async def find_user_team(member: discord.Member):
    """
    Returns the member's PERMANENT registered team:
    (team_role, logo, transaction_image, transaction_image_data) or None.
    Excludes any team role currently held only via an active 6-hour loan.
    """
    loaned_role_ids = await db.get_active_loan_role_ids_for_user(member.guild.id, member.id)
    for role in member.roles:
        if role.id in loaned_role_ids:
            continue
        data = await db.get_team_data(role.id)
        if data:
            trans_img = data[2] if len(data) > 2 else None
            trans_img_data = data[3] if len(data) > 3 else None
            return (role, data[1], trans_img, trans_img_data)
    return None


async def get_permanent_members(guild_id: int, team_role: discord.Role) -> list[discord.Member]:
    """Returns permanent roster members of a team, excluding active loaned players."""
    loaned_user_ids = await db.get_active_loan_user_ids_for_team(guild_id, team_role.id)
    if not loaned_user_ids:
        return list(team_role.members)
    return [m for m in team_role.members if m.id not in loaned_user_ids]


async def get_managers_of_team(guild: discord.Guild, team_role: discord.Role):
    config = await db.get_global_config(guild.id)
    if not config:
        return ([], [])
    mgr_id, asst_id = config[1], config[2]
    permanent_members = await get_permanent_members(guild.id, team_role)
    head_managers, assistants = [], []
    for member in permanent_members:
        r_ids = [r.id for r in member.roles]
        if mgr_id in r_ids:
            head_managers.append(member)
        elif asst_id in r_ids:
            assistants.append(member)
    return (head_managers, assistants)


async def strip_team_staff_roles(guild: discord.Guild, member: discord.Member, g_config) -> None:
    if not g_config:
        return
    roles_to_remove = []
    for role_id in (g_config[1], g_config[2]):
        if role_id:
            role = guild.get_role(role_id)
            if role and role in member.roles:
                roles_to_remove.append(role)
    if roles_to_remove:
        try:
            await member.remove_roles(*roles_to_remove)
        except Exception:
            pass


async def assign_free_agent_role(guild: discord.Guild, member: discord.Member, g_config) -> None:
    if g_config and g_config[4]:
        fa_role = guild.get_role(g_config[4])
        if fa_role and fa_role not in member.roles:
            try:
                await member.add_roles(fa_role)
            except Exception:
                pass


async def cleanup_free_agent(guild: discord.Guild, member: discord.Member) -> None:
    await db.delete_free_agent(guild.id, member.id)
    config = await db.get_global_config(guild.id)
    if config and config[4]:
        role = guild.get_role(config[4])
        if role and role in member.roles:
            try:
                await member.remove_roles(role)
            except Exception:
                pass


def format_roster_list(members, mgr_id: int, asst_id: int) -> list[str]:
    formatted_list = []
    for m in members:
        r_ids = [r.id for r in m.roles]
        name = m.mention
        if mgr_id in r_ids:
            name += " **(TM)**"
        elif asst_id in r_ids:
            name += " **(AM)**"
        formatted_list.append(name)
    return formatted_list


async def check_and_alert_low_demands(
    member: discord.Member,
    new_demands: int,
    demand_limit: int,
) -> None:
    """DMs the player an alert when they have exactly 1 demand left (or 0 left)."""
    remaining = max(0, demand_limit - new_demands)
    if remaining == 1:
        await send_dm(
            member,
            content=(
                f"⚠️ **Low Demand Alert ({new_demands}/{demand_limit} used):** "
                f"You only have **1 demand left**! After your next `/demand`, `/release`, or `/transfer`, "
                f"you will not be able to join another team."
            ),
        )
    elif remaining == 0:
        await send_dm(
            member,
            content=(
                f"🚫 **Demand Limit Reached ({new_demands}/{demand_limit} used):** "
                f"You have **0 demands left** and can no longer join or transfer to another team."
            ),
        )


# --- MESSAGING & EMBED HELPERS ---

def create_transaction_embed(
    guild: discord.Guild,
    title: str,
    description: str,
    color: discord.Color,
    team_role: discord.Role,
    logo: str,
    coach,
    roster_count: int | None,
    limit: int | None,
    footer_text: str = "Official Transaction",
) -> discord.Embed:
    embed = discord.Embed(description=description, color=color, timestamp=datetime.datetime.now())
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    embed.title = title
    if logo and "http" in logo:
        embed.set_thumbnail(url=logo)
    if coach:
        embed.add_field(name="Coach:", value=f"👔 {coach.mention}", inline=False)
    if roster_count is not None and limit is not None:
        roster_text = f"{roster_count}/{limit}" if limit > 0 else f"{roster_count} (No Limit)"
        embed.add_field(name="Roster:", value=f"👥 {roster_text}", inline=False)
    embed.set_footer(text=footer_text)
    return embed


async def send_to_channel(guild: discord.Guild, embed: discord.Embed, file=None, content=None, view=None):
    config = await db.get_global_config(guild.id)
    if config and config[3]:
        channel = guild.get_channel(config[3])
        if channel:
            return await channel.send(content=content, embed=embed, file=file, view=view)
    return None


async def send_dm(user, content=None, embed=None, view=None, file=None) -> bool:
    try:
        await user.send(content=content, embed=embed, view=view, file=file)
        return True
    except Exception:
        return False


# --- PAGINATION VIEW ---

class PaginatorView(discord.ui.View):
    def __init__(self, embeds: list[discord.Embed], timeout: int = 90):
        super().__init__(timeout=timeout)
        self.embeds = embeds
        self.current_page = 0
        self.update_buttons()

    def update_buttons(self) -> None:
        self.previous.disabled = self.current_page == 0
        self.next.disabled = self.current_page == len(self.embeds) - 1

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.primary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page -= 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page += 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)


# --- CARD GENERATOR (THEMED BANNERS + SMOOTH GRADIENT + TEAM-COLORED PFP RING) ---

_http_session: aiohttp.ClientSession | None = None


async def _get_http_session() -> aiohttp.ClientSession:
    """Lazily creates and reuses a single aiohttp session to reduce TLS overhead and RAM spikes."""
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    return _http_session


async def close_http_session() -> None:
    """Closes the shared aiohttp session cleanly on bot shutdown."""
    global _http_session
    if _http_session is not None and not _http_session.closed:
        await _http_session.close()
    _http_session = None


def _apply_bg_overlay(
    bg_img: Image.Image,
    width: int,
    height: int,
    fade_start_y: int = 210,
    max_alpha: int = 160,
) -> Image.Image:
    """Resizes background and applies a smooth vertical dark fade from y=210 to bottom."""
    img = bg_img.convert("RGB").resize((width, height))
    grad_strip = Image.new("RGBA", (1, height), (0, 0, 0, 0))
    span = max(1, height - fade_start_y)
    for y in range(fade_start_y, height):
        alpha = int(max_alpha * ((y - fade_start_y) / span))
        grad_strip.putpixel((0, y), (0, 0, 0, alpha))
    overlay = grad_strip.resize((width, height))
    img.paste(overlay, (0, 0), mask=overlay)
    return img


def process_uploaded_bg(raw_bytes: bytes) -> bytes:
    bg_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB").resize((800, 400))
    buf = io.BytesIO()
    bg_img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _is_light_color(rgb: tuple[int, int, int]) -> bool:
    """Computes perceived luminance (Rec. 601) to decide dark vs. light foreground ink."""
    r, g, b = rgb
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    return luminance > 165


def _render_card_sync(
    player_name: str,
    team_rgb: tuple[int, int, int],
    title_text: str,
    custom_bg_data: bytes | None,
    fetched_bg_bytes: bytes | None,
    banner_path: str | None,
    avatar_bytes: bytes | None,
) -> bytes:
    """Runs synchronous Pillow image compositing off the Discord event loop."""
    W, H = 800, 400
    img = None
    fg_color = "white"
    # Team-colored PFP ring on image/banner backgrounds (white fallback if black/default)
    border_color = team_rgb if team_rgb != (0, 0, 0) else "white"

    # Priority 1a: Team's custom uploaded DB background (BYTEA)
    if custom_bg_data:
        try:
            with Image.open(io.BytesIO(custom_bg_data)) as bg_img:
                img = _apply_bg_overlay(bg_img, W, H)
        except Exception:
            img = None

    # Priority 1b: Team's custom URL background (pre-fetched asynchronously)
    if img is None and fetched_bg_bytes:
        try:
            with Image.open(io.BytesIO(fetched_bg_bytes)) as bg_img:
                img = _apply_bg_overlay(bg_img, W, H)
        except Exception:
            img = None

    # Priority 2: Random themed banner from local banners/ folder (shuffle queue)
    if img is None and banner_path:
        try:
            with Image.open(banner_path) as bg_img:
                img = _apply_bg_overlay(bg_img, W, H)
        except Exception:
            img = None

    # Optional fallback: Legacy local default file if banners/ is empty
    if img is None and os.path.exists(DEFAULT_BG_FILE):
        try:
            with Image.open(DEFAULT_BG_FILE) as bg_img:
                img = _apply_bg_overlay(bg_img, W, H)
        except Exception:
            img = None

    # Priority 3: Solid team-color fallback (with automatic luminance contrast for white/light roles)
    if img is None:
        bg_color = team_rgb if team_rgb != (0, 0, 0) else (44, 47, 51)
        img = Image.new("RGB", (W, H), color=bg_color)

        if _is_light_color(bg_color):
            fg_color = "#111827"
            border_color = "#111827"
            grad_strip = Image.new("RGBA", (1, H), (0, 0, 0, 0))
            for y in range(210, H):
                alpha = int(32 * ((y - 210) / (H - 210)))
                grad_strip.putpixel((0, y), (17, 24, 39, alpha))
            overlay = grad_strip.resize((W, H))
            img.paste(overlay, (0, 0), mask=overlay)
        else:
            border_color = "white"
            img = _apply_bg_overlay(img, W, H, fade_start_y=210, max_alpha=85)

    draw = ImageDraw.Draw(img)

    # Avatar with 4 px circular ring
    if avatar_bytes:
        try:
            with Image.open(io.BytesIO(avatar_bytes)) as av_raw:
                avatar = av_raw.convert("RGBA").resize((200, 200))
            mask = Image.new("L", (200, 200), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, 200, 200), fill=255)
            img.paste(avatar, (300, 50), mask=mask)
            draw.ellipse((300, 50, 500, 250), outline=border_color, width=4)
        except Exception:
            pass

    # Text
    try:
        font_large = ImageFont.truetype("font.ttf", 60)
        font_small = ImageFont.truetype("font.ttf", 40)
    except Exception:
        font_large = ImageFont.load_default()
        font_small = ImageFont.load_default()

    draw.text((W / 2, 290), title_text, fill=fg_color, font=font_small, anchor="mm")
    draw.text((W / 2, 350), player_name.upper(), fill=fg_color, font=font_large, anchor="mm")

    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


async def generate_transaction_card_bytes(
    player: discord.Member,
    team_name: str,
    team_color: discord.Color,
    title_text: str = "OFFICIAL SIGNING",
    custom_bg_url: str | None = None,
    custom_bg_data: bytes | None = None,
) -> bytes:
    session = await _get_http_session()

    fetched_bg_bytes: bytes | None = None
    if not custom_bg_data and custom_bg_url:
        try:
            async with session.get(custom_bg_url) as resp:
                if resp.status == 200:
                    fetched_bg_bytes = await resp.read()
        except (asyncio.TimeoutError, aiohttp.ClientError, Exception):
            fetched_bg_bytes = None

    banner_path: str | None = None
    if not custom_bg_data and not fetched_bg_bytes:
        banner_path = _pick_random_banner()

    avatar_bytes: bytes | None = None
    try:
        avatar_url = player.display_avatar.with_size(256).url
        async with session.get(avatar_url) as resp:
            if resp.status == 200:
                avatar_bytes = await resp.read()
    except (asyncio.TimeoutError, aiohttp.ClientError, Exception):
        avatar_bytes = None

    return await asyncio.to_thread(
        _render_card_sync,
        player.name,
        team_color.to_rgb(),
        title_text,
        custom_bg_data,
        fetched_bg_bytes,
        banner_path,
        avatar_bytes,
    )


async def generate_transaction_card(
    player: discord.Member,
    team_name: str,
    team_color: discord.Color,
    title_text: str = "OFFICIAL SIGNING",
    custom_bg_url: str | None = None,
    custom_bg_data: bytes | None = None,
) -> discord.File:
    card_bytes = await generate_transaction_card_bytes(
        player, team_name, team_color, title_text, custom_bg_url, custom_bg_data
    )
    return discord.File(io.BytesIO(card_bytes), filename="transaction.png")
