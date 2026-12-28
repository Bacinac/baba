"""The site's position belongs to whoever keeps it: the house over its peer key,
or a person where no house speaks for this install."""

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from baba_api import routes_site
from baba_api.auth import AuthUser
from baba_api.routes_site import Site, StoredSite, get_site, put_site, release_site
from fastapi import HTTPException

DIDA = AuthUser(id=UUID(int=0), username="peer:dida", role="viewer")
ADMIN = AuthUser(id=UUID(int=7), username="admin", role="admin")
HOME = Site(lat=45.8, lon=16.0)


class _Pool:
    def __init__(self) -> None:
        self.value: str | None = None
        self.writes = 0

    async def fetchval(self, _sql: str, _key: str) -> str | None:
        return self.value

    async def execute(self, _sql: str, _key: str, value: str) -> None:
        self.value = value
        self.writes += 1


@pytest.fixture
def request_(monkeypatch):
    async def no_audit(*_a, **_k) -> None:
        return None

    monkeypatch.setattr(routes_site, "write_audit", no_audit)
    state = SimpleNamespace(pool=_Pool(), lamp_rails_wake=asyncio.Event())
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _run(coro):
    return asyncio.run(coro)


def test_the_house_keeps_the_position_and_names_itself(request_):
    site = _run(put_site(HOME, request_, DIDA))
    assert site == StoredSite(lat=HOME.lat, lon=HOME.lon, source="dida")
    assert json.loads(request_.app.state.pool.value)["source"] == "dida"
    assert request_.app.state.lamp_rails_wake.is_set()


def test_the_house_repeating_itself_writes_nothing(request_):
    _run(put_site(HOME, request_, DIDA))
    request_.app.state.lamp_rails_wake.clear()
    _run(put_site(HOME, request_, DIDA))
    assert request_.app.state.pool.writes == 1
    assert not request_.app.state.lamp_rails_wake.is_set()


def test_a_person_cannot_overwrite_what_the_house_keeps(request_):
    _run(put_site(HOME, request_, DIDA))
    with pytest.raises(HTTPException) as refused:
        _run(put_site(Site(lat=43.8, lon=15.6), request_, ADMIN))
    assert refused.value.status_code == 409
    assert _run(get_site(request_)).source == "dida"


def test_released_the_position_stays_and_is_a_persons_again(request_):
    _run(put_site(HOME, request_, DIDA))
    assert _run(release_site(request_, DIDA)) == StoredSite(lat=HOME.lat, lon=HOME.lon)
    moved = _run(put_site(Site(lat=43.8, lon=15.6), request_, ADMIN))
    assert moved.source is None
