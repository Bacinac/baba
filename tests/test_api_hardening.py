"""What the api shows a stranger, and what a signed-in caller may make it spend.

The schema and its two viewers are not served at all. A route that runs a model,
calls a billed provider or re-encodes video has a budget per account, and the
budget is in the request path, not merely defined. An oversized visual-search
upload is refused without being read whole. A camera that does not answer says
how it did not answer. A body is bounded before it is read, whoever sends it.
"""

import logging
from uuid import UUID

import httpx
import pytest
from baba_api import auth, rate_limit
from baba_api.__main__ import build_app
from baba_api.auth import AuthUser, current_user
from baba_api.body_limit import DEFAULT_LIMIT
from baba_api.config import ApiConfig
from baba_api.rate_limit import WorkBudget
from baba_api.routes_camera_light import _light_error
from baba_api.routes_search import _MAX_QUERY_BYTES, search_router
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ALICE = AuthUser(id=UUID(int=1), username="alice", role="operator")
BOB = AuthUser(id=UUID(int=2), username="bob", role="operator")


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("POSTGRES_PASSWORD", "unused")
        built = build_app(ApiConfig.from_env())
    yield built


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_the_schema_and_its_viewers_are_not_served(app, path):
    assert TestClient(app).get(path).status_code == 404


@pytest.mark.parametrize(
    ("raw", "secure"), [("true", True), ("false", False), (" TRUE ", True), ("", None)]
)
def test_cookie_secure_is_read_one_way(monkeypatch, raw, secure):
    if raw:
        monkeypatch.setenv("BABA_COOKIE_SECURE", raw)
    else:
        monkeypatch.delenv("BABA_COOKIE_SECURE", raising=False)
    assert auth._cookie_secure() is (secure if secure is not None else False)


@pytest.mark.parametrize("raw", ["1", "yes", "on"])
def test_a_cookie_secure_spelling_it_does_not_take_fails_at_start(monkeypatch, raw):
    monkeypatch.setenv("BABA_COOKIE_SECURE", raw)
    with pytest.raises(RuntimeError, match="BABA_COOKIE_SECURE"):
        auth._cookie_secure()


def test_a_budget_is_per_account_and_says_when_to_come_back():
    budget = WorkBudget("test", burst=2, per_minute=6)
    budget.spend(ALICE)
    budget.spend(ALICE)
    with pytest.raises(HTTPException) as refused:
        budget.spend(ALICE)
    assert refused.value.status_code == 429
    assert refused.value.headers == {"Retry-After": "10"}
    budget.spend(BOB)


def test_two_peers_do_not_share_one_budget():
    budget = WorkBudget("test", burst=1, per_minute=1)
    budget.spend(AuthUser(id=UUID(int=0), username="peer:dida", role="viewer"))
    budget.spend(AuthUser(id=UUID(int=0), username="peer:other", role="viewer"))


class _Backend:
    def embed(self, _crops):
        raise AssertionError("an image that was refused must not reach the model")


@pytest.fixture
def search_app():
    app = FastAPI()
    app.include_router(search_router)
    app.dependency_overrides[current_user] = lambda: ALICE
    app.state.embedder_backend = _Backend()
    rate_limit.INFERENCE.clear()
    yield app
    rate_limit.INFERENCE.clear()


def _search(client, payload: bytes):
    return client.post("/search/visual", files={"file": ("q.jpg", payload, "image/jpeg")})


def test_an_oversized_query_image_is_refused(search_app):
    r = _search(TestClient(search_app), b"\0" * (_MAX_QUERY_BYTES + 1))
    assert r.status_code == 400
    assert "too large" in r.json()["detail"]


def test_visual_search_spends_the_inference_budget(search_app):
    client = TestClient(search_app)
    codes = [_search(client, b"not an image").status_code for _ in range(21)]
    assert codes == [400] * 20 + [429]


ADMIN = AuthUser(id=UUID(int=3), username="admin", role="admin")
_ID = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    ("budget", "path"),
    [
        (rate_limit.INFERENCE, "/search/visual"),
        (rate_limit.INFERENCE, f"/ai/segment-at-point/{_ID}"),
        (rate_limit.PROVIDER, f"/ai/suggest-zones/{_ID}"),
        (rate_limit.PROVIDER, f"/ai/classify-polygon/{_ID}"),
        (rate_limit.PROVIDER, f"/ai/tune-zone-rules/{_ID}"),
        (rate_limit.PROVIDER, f"/identities/{_ID}/ai-describe"),
        (rate_limit.PROVIDER, f"/telemetry/incidents/{_ID}/analyze"),
    ],
)
def test_a_spent_budget_stops_the_route_before_its_work(app, budget, path):
    budget.clear()
    with pytest.raises(HTTPException):
        for _ in range(100):
            budget.spend(ADMIN)
    app.dependency_overrides[current_user] = lambda: ADMIN
    try:
        r = TestClient(app).post(path, json={})
    finally:
        app.dependency_overrides.clear()
        budget.clear()
    assert r.status_code == 429


def test_a_silent_camera_says_what_kind_of_silence(caplog):
    with caplog.at_level(logging.WARNING, logger="baba_api.routes_camera_light"):
        err = _light_error("south", httpx.ReadTimeout(""), started=0.0)
    assert err.status_code == 502
    assert err.detail == "camera did not answer: ReadTimeout"
    assert "did not answer after" in caplog.text
    assert caplog.text.rstrip().endswith("ReadTimeout")


def test_a_camera_error_with_text_keeps_both(caplog):
    with caplog.at_level(logging.WARNING, logger="baba_api.routes_camera_light"):
        err = _light_error("south", RuntimeError("GetWhiteLed: -6"), started=0.0)
    assert err.detail == "camera did not answer: RuntimeError: GetWhiteLed: -6"


def test_a_stranger_cannot_make_the_api_read_a_large_body(app):
    r = TestClient(app).post("/auth/login", content=b"x" * (DEFAULT_LIMIT + 1))
    assert r.status_code == 413


def test_a_body_sent_in_chunks_is_cut_at_the_same_bound(app):
    def chunks():
        for _ in range(DEFAULT_LIMIT // 65536 + 2):
            yield b"x" * 65536

    r = TestClient(app).post(
        "/auth/login", content=chunks(), headers={"content-type": "application/json"}
    )
    assert r.status_code == 413


def test_an_upload_route_gives_a_stranger_no_more_room(app):
    r = TestClient(app).post(
        "/search/visual", files={"file": ("q.jpg", b"x" * (DEFAULT_LIMIT + 1), "image/jpeg")}
    )
    assert r.status_code == 413


def test_an_ordinary_body_passes_the_bound(app):
    # A malformed body the route itself refuses: it got through the bound.
    r = TestClient(app).post("/auth/login", content=b"x" * 1024)
    assert r.status_code == 422
