import os
import asyncpg

pool: asyncpg.Pool | None = None


def _get_database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL environment variable is not set. "
            "Add your Neon PostgreSQL connection string in Render Environment settings."
        )
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return url


async def init_db() -> None:
    """Initialize the asyncpg connection pool and create/migrate all tables."""
    global pool
    if pool is not None:
        return

    dsn = _get_database_url()
    ssl_arg = None
    if "sslmode=" not in dsn and "localhost" not in dsn and "127.0.0.1" not in dsn:
        ssl_arg = "require"

    # Recycle idle connections before Neon's 5-minute scale-to-zero cutoff
    pool = await asyncpg.create_pool(
        dsn=dsn,
        ssl=ssl_arg,
        min_size=1,
        max_size=5,
        command_timeout=30,
        max_inactive_connection_lifetime=240,
    )

    async with pool.acquire() as conn:
        # 1. Global Settings (now owns roster_limit, team_loan_limit, player_loan_limit)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS global_config (
                guild_id BIGINT PRIMARY KEY,
                manager_role_id BIGINT,
                asst_role_id BIGINT,
                contract_channel_id BIGINT,
                free_agent_role_id BIGINT,
                window_open INTEGER DEFAULT 1,
                demand_limit INTEGER DEFAULT 3,
                roster_limit INTEGER DEFAULT 20,
                team_loan_limit INTEGER DEFAULT 3,
                player_loan_limit INTEGER DEFAULT 3
            )
            """
        )

        # 2. Teams Table (scoped by guild_id; roster_limit moved to global_config)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS teams (
                team_role_id BIGINT PRIMARY KEY,
                guild_id BIGINT NOT NULL DEFAULT 0,
                logo TEXT,
                transaction_image TEXT,
                transaction_image_data BYTEA
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_teams_guild_id ON teams (guild_id)"
        )

        # 3. Free Agents (composite key for multi-server isolation)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS free_agents (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                region TEXT,
                position TEXT,
                description TEXT,
                timestamp TEXT,
                PRIMARY KEY (guild_id, user_id)
            )
            """
        )

        # 4. Player Stats (tracks cumulative demands & cumulative player loans)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS player_stats (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                transfers INTEGER DEFAULT 0,
                demands INTEGER DEFAULT 0,
                loans_used INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
            """
        )

        # 5. Team Loan Stats (cumulative loan count per team)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS team_loan_stats (
                guild_id BIGINT NOT NULL,
                team_role_id BIGINT NOT NULL,
                loans_used INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, team_role_id)
            )
            """
        )

        # 6. Pending Transfers (direct TM/AM -> Player DM offers, 24h expiry)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_transfers (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                player_id BIGINT NOT NULL,
                from_team_id BIGINT NOT NULL,
                to_team_id BIGINT NOT NULL,
                to_manager_id BIGINT NOT NULL,
                logo TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
            """
        )

        # 7. Pending Loans (contract-channel approval offers, 24h expiry)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_loans (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                player_id BIGINT NOT NULL,
                to_team_id BIGINT NOT NULL,
                to_manager_id BIGINT NOT NULL,
                logo TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
            """
        )

        # 8. Active Loans (6-hour temporary roles; supports simultaneous loans to different teams)
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_loans (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                team_role_id BIGINT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                UNIQUE (guild_id, user_id, team_role_id)
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_active_loans_expires ON active_loans (expires_at)"
        )

        # Safe forward migrations for existing V18.x databases
        migrations = [
            "ALTER TABLE global_config ADD COLUMN IF NOT EXISTS free_agent_role_id BIGINT",
            "ALTER TABLE global_config ADD COLUMN IF NOT EXISTS window_open INTEGER DEFAULT 1",
            "ALTER TABLE global_config ADD COLUMN IF NOT EXISTS demand_limit INTEGER DEFAULT 3",
            "ALTER TABLE global_config ADD COLUMN IF NOT EXISTS roster_limit INTEGER DEFAULT 20",
            "ALTER TABLE global_config ADD COLUMN IF NOT EXISTS team_loan_limit INTEGER DEFAULT 3",
            "ALTER TABLE global_config ADD COLUMN IF NOT EXISTS player_loan_limit INTEGER DEFAULT 3",
            "ALTER TABLE teams ADD COLUMN IF NOT EXISTS guild_id BIGINT NOT NULL DEFAULT 0",
            "ALTER TABLE teams ADD COLUMN IF NOT EXISTS transaction_image TEXT",
            "ALTER TABLE teams ADD COLUMN IF NOT EXISTS transaction_image_data BYTEA",
            "ALTER TABLE player_stats ADD COLUMN IF NOT EXISTS loans_used INTEGER DEFAULT 0",
            "ALTER TABLE teams DROP COLUMN IF EXISTS roster_limit",
        ]
        for stmt in migrations:
            await conn.execute(stmt)

        # Purge expired pending offers on startup
        await conn.execute(
            "DELETE FROM pending_transfers WHERE created_at < NOW() - INTERVAL '24 hours'"
        )
        await conn.execute(
            "DELETE FROM pending_loans WHERE created_at < NOW() - INTERVAL '24 hours'"
        )


async def close_db() -> None:
    """Gracefully close the connection pool on bot shutdown."""
    global pool
    if pool is not None:
        await pool.close()
        pool = None


def _require_pool() -> asyncpg.Pool:
    if pool is None:
        raise RuntimeError("Database pool is not initialized. Call init_db() first.")
    return pool


# --- GLOBAL CONFIG ---

async def get_global_config(guild_id: int):
    """
    Returns tuple:
    (guild_id, manager_role_id, asst_role_id, contract_channel_id,
     free_agent_role_id, window_open, demand_limit, roster_limit,
     team_loan_limit, player_loan_limit)
    """
    row = await _require_pool().fetchrow(
        """
        SELECT guild_id, manager_role_id, asst_role_id, contract_channel_id,
               free_agent_role_id, window_open, demand_limit,
               COALESCE(roster_limit, 20),
               COALESCE(team_loan_limit, 3),
               COALESCE(player_loan_limit, 3)
        FROM global_config
        WHERE guild_id = $1
        """,
        guild_id,
    )
    return tuple(row) if row else None


async def upsert_global_config(
    guild_id: int,
    manager_role_id: int,
    asst_role_id: int,
    contract_channel_id: int,
    free_agent_role_id: int,
    window_open: int,
    demand_limit: int,
    roster_limit: int,
    team_loan_limit: int,
    player_loan_limit: int,
) -> None:
    await _require_pool().execute(
        """
        INSERT INTO global_config (
            guild_id, manager_role_id, asst_role_id, contract_channel_id,
            free_agent_role_id, window_open, demand_limit,
            roster_limit, team_loan_limit, player_loan_limit
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        ON CONFLICT (guild_id) DO UPDATE SET
            manager_role_id = EXCLUDED.manager_role_id,
            asst_role_id = EXCLUDED.asst_role_id,
            contract_channel_id = EXCLUDED.contract_channel_id,
            free_agent_role_id = EXCLUDED.free_agent_role_id,
            window_open = EXCLUDED.window_open,
            demand_limit = EXCLUDED.demand_limit,
            roster_limit = EXCLUDED.roster_limit,
            team_loan_limit = EXCLUDED.team_loan_limit,
            player_loan_limit = EXCLUDED.player_loan_limit
        """,
        guild_id,
        manager_role_id,
        asst_role_id,
        contract_channel_id,
        free_agent_role_id,
        window_open,
        demand_limit,
        roster_limit,
        team_loan_limit,
        player_loan_limit,
    )


async def reset_server_data(guild_id: int) -> None:
    """Wipes all configuration, teams, free agents, counters, and loans for a server."""
    async with _require_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM active_loans WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM pending_loans WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM pending_transfers WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM team_loan_stats WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM player_stats WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM free_agents WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM teams WHERE guild_id = $1", guild_id)
            await conn.execute("DELETE FROM global_config WHERE guild_id = $1", guild_id)


async def set_window_open(guild_id: int, status: int) -> None:
    await _require_pool().execute(
        "UPDATE global_config SET window_open = $1 WHERE guild_id = $2",
        status,
        guild_id,
    )


# --- TEAMS ---

async def get_team_data(role_id: int):
    row = await _require_pool().fetchrow(
        """
        SELECT team_role_id, logo, transaction_image, transaction_image_data
        FROM teams
        WHERE team_role_id = $1
        """,
        role_id,
    )
    return tuple(row) if row else None


async def get_all_teams(guild_id: int):
    rows = await _require_pool().fetch(
        """
        SELECT team_role_id, logo, transaction_image, transaction_image_data
        FROM teams
        WHERE guild_id = $1
        """,
        guild_id,
    )
    return [tuple(r) for r in rows]


async def upsert_team(
    team_role_id: int,
    guild_id: int,
    logo: str,
    transaction_image: str | None,
    transaction_image_data: bytes | None = None,
) -> None:
    await _require_pool().execute(
        """
        INSERT INTO teams (
            team_role_id, guild_id, logo,
            transaction_image, transaction_image_data
        )
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (team_role_id) DO UPDATE SET
            guild_id = EXCLUDED.guild_id,
            logo = EXCLUDED.logo,
            transaction_image = EXCLUDED.transaction_image,
            transaction_image_data = EXCLUDED.transaction_image_data
        """,
        team_role_id,
        guild_id,
        logo,
        transaction_image,
        transaction_image_data,
    )


async def delete_team(team_role_id: int) -> None:
    await _require_pool().execute(
        "DELETE FROM teams WHERE team_role_id = $1",
        team_role_id,
    )


async def set_team_transaction_image(
    team_role_id: int,
    image_url: str | None,
    image_data: bytes | None = None,
) -> None:
    await _require_pool().execute(
        """
        UPDATE teams
        SET transaction_image = $1, transaction_image_data = $2
        WHERE team_role_id = $3
        """,
        image_url,
        image_data,
        team_role_id,
    )


# --- FREE AGENTS ---

async def upsert_free_agent(
    guild_id: int,
    user_id: int,
    region: str,
    position: str,
    description: str,
    timestamp: str,
) -> None:
    await _require_pool().execute(
        """
        INSERT INTO free_agents (guild_id, user_id, region, position, description, timestamp)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (guild_id, user_id) DO UPDATE SET
            region = EXCLUDED.region,
            position = EXCLUDED.position,
            description = EXCLUDED.description,
            timestamp = EXCLUDED.timestamp
        """,
        guild_id,
        user_id,
        region,
        position,
        description,
        timestamp,
    )


async def delete_free_agent(guild_id: int, user_id: int) -> None:
    await _require_pool().execute(
        "DELETE FROM free_agents WHERE guild_id = $1 AND user_id = $2",
        guild_id,
        user_id,
    )


async def get_free_agents(guild_id: int):
    rows = await _require_pool().fetch(
        """
        SELECT user_id, region, position, description, timestamp
        FROM free_agents
        WHERE guild_id = $1
        ORDER BY timestamp DESC
        """,
        guild_id,
    )
    return [tuple(r) for r in rows]


# --- PLAYER STATS (DEMANDS & PLAYER LOANS) ---

async def get_player_stats(guild_id: int, user_id: int):
    """Returns (user_id, demands, loans_used)."""
    p = _require_pool()
    row = await p.fetchrow(
        """
        SELECT user_id, COALESCE(demands, 0), COALESCE(loans_used, 0)
        FROM player_stats
        WHERE guild_id = $1 AND user_id = $2
        """,
        guild_id,
        user_id,
    )
    if not row:
        await p.execute(
            """
            INSERT INTO player_stats (guild_id, user_id, transfers, demands, loans_used)
            VALUES ($1, $2, 0, 0, 0)
            ON CONFLICT (guild_id, user_id) DO NOTHING
            """,
            guild_id,
            user_id,
        )
        return (user_id, 0, 0)
    return tuple(row)


async def increment_demand(guild_id: int, user_id: int, amount: int = 1) -> int:
    """Increments player's demand count and returns the new total."""
    await get_player_stats(guild_id, user_id)
    row = await _require_pool().fetchrow(
        """
        UPDATE player_stats
        SET demands = COALESCE(demands, 0) + $1
        WHERE guild_id = $2 AND user_id = $3
        RETURNING demands
        """,
        amount,
        guild_id,
        user_id,
    )
    return row["demands"]


async def increment_player_loans(guild_id: int, user_id: int, amount: int = 1) -> int:
    """Increments player's cumulative loan count and returns the new total."""
    await get_player_stats(guild_id, user_id)
    row = await _require_pool().fetchrow(
        """
        UPDATE player_stats
        SET loans_used = COALESCE(loans_used, 0) + $1
        WHERE guild_id = $2 AND user_id = $3
        RETURNING loans_used
        """,
        amount,
        guild_id,
        user_id,
    )
    return row["loans_used"]


# --- TEAM LOAN STATS ---

async def get_team_loans_used(guild_id: int, team_role_id: int) -> int:
    row = await _require_pool().fetchrow(
        """
        SELECT COALESCE(loans_used, 0) AS loans_used
        FROM team_loan_stats
        WHERE guild_id = $1 AND team_role_id = $2
        """,
        guild_id,
        team_role_id,
    )
    return row["loans_used"] if row else 0


async def increment_team_loans(guild_id: int, team_role_id: int, amount: int = 1) -> int:
    row = await _require_pool().fetchrow(
        """
        INSERT INTO team_loan_stats (guild_id, team_role_id, loans_used)
        VALUES ($1, $2, $3)
        ON CONFLICT (guild_id, team_role_id) DO UPDATE SET
            loans_used = team_loan_stats.loans_used + EXCLUDED.loans_used
        RETURNING loans_used
        """,
        guild_id,
        team_role_id,
        amount,
    )
    return row["loans_used"]


# --- PENDING TRANSFERS ---

async def cleanup_expired_transfers() -> None:
    await _require_pool().execute(
        "DELETE FROM pending_transfers WHERE created_at < NOW() - INTERVAL '24 hours'"
    )


async def create_pending_transfer(
    guild_id: int,
    player_id: int,
    from_team_id: int,
    to_team_id: int,
    to_manager_id: int,
    logo: str,
) -> int:
    await cleanup_expired_transfers()
    row = await _require_pool().fetchrow(
        """
        INSERT INTO pending_transfers (
            guild_id, player_id, from_team_id, to_team_id, to_manager_id, logo
        )
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING id
        """,
        guild_id,
        player_id,
        from_team_id,
        to_team_id,
        to_manager_id,
        logo,
    )
    return row["id"]


async def get_pending_transfer(transfer_id: int):
    row = await _require_pool().fetchrow(
        """
        SELECT id, guild_id, player_id, from_team_id, to_team_id, to_manager_id, logo, created_at
        FROM pending_transfers
        WHERE id = $1
        """,
        transfer_id,
    )
    return tuple(row) if row else None


async def claim_pending_transfer(transfer_id: int):
    row = await _require_pool().fetchrow(
        """
        DELETE FROM pending_transfers
        WHERE id = $1
        RETURNING id, guild_id, player_id, from_team_id, to_team_id, to_manager_id, logo, created_at
        """,
        transfer_id,
    )
    return tuple(row) if row else None


async def delete_pending_transfer(transfer_id: int) -> None:
    await _require_pool().execute(
        "DELETE FROM pending_transfers WHERE id = $1",
        transfer_id,
    )


# --- PENDING LOANS ---

async def cleanup_expired_pending_loans() -> None:
    await _require_pool().execute(
        "DELETE FROM pending_loans WHERE created_at < NOW() - INTERVAL '24 hours'"
    )


async def create_pending_loan(
    guild_id: int,
    player_id: int,
    to_team_id: int,
    to_manager_id: int,
    logo: str,
) -> int:
    await cleanup_expired_pending_loans()
    row = await _require_pool().fetchrow(
        """
        INSERT INTO pending_loans (
            guild_id, player_id, to_team_id, to_manager_id, logo
        )
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
        """,
        guild_id,
        player_id,
        to_team_id,
        to_manager_id,
        logo,
    )
    return row["id"]


async def get_pending_loan(loan_id: int):
    row = await _require_pool().fetchrow(
        """
        SELECT id, guild_id, player_id, to_team_id, to_manager_id, logo, created_at
        FROM pending_loans
        WHERE id = $1
        """,
        loan_id,
    )
    return tuple(row) if row else None


async def claim_pending_loan(loan_id: int):
    row = await _require_pool().fetchrow(
        """
        DELETE FROM pending_loans
        WHERE id = $1
        RETURNING id, guild_id, player_id, to_team_id, to_manager_id, logo, created_at
        """,
        loan_id,
    )
    return tuple(row) if row else None


async def delete_pending_loan(loan_id: int) -> None:
    await _require_pool().execute(
        "DELETE FROM pending_loans WHERE id = $1",
        loan_id,
    )


# --- ACTIVE LOANS (6-HOUR TIMER) ---

async def create_active_loan(
    guild_id: int,
    user_id: int,
    team_role_id: int,
    duration_hours: int = 6,
):
    row = await _require_pool().fetchrow(
        """
        INSERT INTO active_loans (guild_id, user_id, team_role_id, expires_at)
        VALUES ($1, $2, $3, NOW() + ($4 || ' hours')::INTERVAL)
        ON CONFLICT (guild_id, user_id, team_role_id) DO UPDATE SET
            expires_at = EXCLUDED.expires_at
        RETURNING id, expires_at
        """,
        guild_id,
        user_id,
        team_role_id,
        str(duration_hours),
    )
    return tuple(row)


async def get_active_loan_role_ids_for_user(guild_id: int, user_id: int) -> set[int]:
    rows = await _require_pool().fetch(
        """
        SELECT team_role_id
        FROM active_loans
        WHERE guild_id = $1 AND user_id = $2 AND expires_at > NOW()
        """,
        guild_id,
        user_id,
    )
    return {r["team_role_id"] for r in rows}


async def get_active_loan_user_ids_for_team(guild_id: int, team_role_id: int) -> set[int]:
    rows = await _require_pool().fetch(
        """
        SELECT user_id
        FROM active_loans
        WHERE guild_id = $1 AND team_role_id = $2 AND expires_at > NOW()
        """,
        guild_id,
        team_role_id,
    )
    return {r["user_id"] for r in rows}


async def get_expired_loans():
    rows = await _require_pool().fetch(
        """
        SELECT id, guild_id, user_id, team_role_id
        FROM active_loans
        WHERE expires_at <= NOW()
        """
    )
    return [tuple(r) for r in rows]


async def delete_active_loan(active_loan_id: int) -> None:
    await _require_pool().execute(
        "DELETE FROM active_loans WHERE id = $1",
        active_loan_id,
    )
