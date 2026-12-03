"""PostgreSQL storage: per-chat conversation history for the Gemini assistant."""

import os

import asyncpg

DATABASE_URL = os.environ.get("DATABASE_URL")
HISTORY_LIMIT = 10

_pool: asyncpg.Pool | None = None


async def init_pool() -> None:
    global _pool
    if not DATABASE_URL or _pool is not None:
        return
    _pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with _pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id BIGINT PRIMARY KEY,
                username TEXT,
                first_seen TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL REFERENCES users(chat_id),
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )


async def touch_user(chat_id: int, username: str | None) -> None:
    if _pool is None:
        return
    async with _pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (chat_id, username) VALUES ($1, $2)
            ON CONFLICT (chat_id) DO UPDATE SET username = EXCLUDED.username
            """,
            chat_id,
            username,
        )


async def get_history(chat_id: int) -> list[tuple[str, str]]:
    if _pool is None:
        return []
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT role, content FROM messages
            WHERE chat_id = $1
            ORDER BY id DESC
            LIMIT $2
            """,
            chat_id,
            HISTORY_LIMIT,
        )
    return [(row["role"], row["content"]) for row in reversed(rows)]


async def save_message(chat_id: int, role: str, content: str) -> None:
    if _pool is None:
        return
    async with _pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO messages (chat_id, role, content) VALUES ($1, $2, $3)",
            chat_id,
            role,
            content,
        )
