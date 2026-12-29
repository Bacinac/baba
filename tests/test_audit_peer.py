"""A change a peer makes is in the audit log under the peer's name: it has no
users row, and the row was once refused by the foreign key it could not meet."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import asyncpg
from baba_api.auth import AuthUser
from baba_api.routes_audit import list_audit
from baba_api.routes_site import Site, put_site

DIDA = AuthUser(id=UUID(int=0), username="peer:dida", role="viewer")


def test_the_houses_write_is_in_the_log_under_its_name(pg):
    async def main():
        pool = await asyncpg.create_pool(pg, min_size=1, max_size=2)
        try:
            state = SimpleNamespace(pool=pool, lamp_rails_wake=asyncio.Event())
            request = SimpleNamespace(app=SimpleNamespace(state=state))
            await put_site(Site(lat=45.8, lon=16.0), request, DIDA)
            row = await pool.fetchrow("SELECT user_id, actor, resource_type, op FROM admin_audit")
            assert dict(row) == {
                "user_id": None,
                "actor": "peer:dida",
                "resource_type": "settings",
                "op": "update",
            }
            shown = await list_audit(request, None, None, None, None, None, None, 200)
            assert [e.username for e in shown] == ["peer:dida"]
        finally:
            await pool.close()

    asyncio.run(main())
