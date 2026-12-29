"""A library token or key is kept sealed: a row that still holds it in the clear
is sealed when the api starts, and nothing reads a plaintext one."""

import asyncio
import json

import asyncpg
from baba_api import immich, opus
from baba_api.crypto import seal_plaintext_settings

SECRET = "a-secret-of-the-test"


def test_a_plaintext_secret_is_not_read():
    assert opus.OpusConfig.from_row({"base_url": "http://o", "token": "t"}, SECRET) is None
    assert immich.ImmichConfig.from_row({"base_url": "http://i", "api_key": "k"}, SECRET) is None


def test_start_seals_what_was_stored_in_the_clear(pg):
    async def main():
        pool = await asyncpg.create_pool(pg, min_size=1, max_size=2)
        try:
            await pool.executemany(
                "INSERT INTO app_settings (key, value) VALUES ($1, $2::jsonb)",
                [
                    ("opus", json.dumps({"base_url": "http://o", "token": "t"})),
                    ("immich", json.dumps({"base_url": "http://i", "api_key": "k"})),
                ],
            )
            assert await seal_plaintext_settings(pool, SECRET) == ["opus", "immich"]
            stored = await pool.fetchval("SELECT string_agg(value::text, ' ') FROM app_settings")
            assert '"token"' not in stored and '"api_key"' not in stored
            assert await opus.load_config(pool, SECRET) == opus.OpusConfig("http://o", "t")
            assert await immich.load_config(pool, SECRET) == immich.ImmichConfig("http://i", "k")
            assert await seal_plaintext_settings(pool, SECRET) == []
        finally:
            await pool.close()

    asyncio.run(main())
