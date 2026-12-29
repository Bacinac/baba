"""How large a request body the api reads, decided before it reads it.

FastAPI reads the whole body before a route's dependencies run, the sign-in
check among them, and nothing in uvicorn bounds it: 200 MB posted to
`/auth/login` with no credentials took the process from 96 to 498 MB. So the
bound stands in front of the app. Every body is held to `DEFAULT_LIMIT`; the
two routes that take photographs get what their own checks allow, and only for
a caller whose session cookie or peer key is genuine.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from uuid import UUID

from fastapi import HTTPException
from home_core.auth import decode_session_token
from starlette.datastructures import Headers
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from baba_api.auth import PEER_HEADER, SESSION_COOKIE, _peer_from_key
from baba_api.routes_identities._reference_photos import (
    _MAX_PHOTO_BYTES,
    _MAX_PHOTOS_PER_REQUEST,
)
from baba_api.routes_search import _MAX_QUERY_BYTES

DEFAULT_LIMIT = 1024 * 1024
# What a multipart envelope adds around each file: boundary and part headers.
_PART_OVERHEAD = 4096

_UPLOADS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^/search/visual$"), _MAX_QUERY_BYTES + _PART_OVERHEAD),
    (
        re.compile(r"^/identities/[^/]+/reference-photos$"),
        _MAX_PHOTOS_PER_REQUEST * (_MAX_PHOTO_BYTES + _PART_OVERHEAD),
    ),
)


def _upload_limit(path: str) -> int | None:
    for pattern, limit in _UPLOADS:
        if pattern.match(path):
            return limit
    return None


def _signed(headers: Headers, secret_key: str | None) -> bool:
    """Whether the caller holds a genuine peer key or session token. The token's
    signature and expiry are enough here: this decides how much to read, and
    the route's own gate still decides whether the caller may be there."""
    presented = headers.get(PEER_HEADER)
    if presented:
        return _peer_from_key(presented) is not None
    token = cookie_parser(headers.get("cookie", "")).get(SESSION_COOKIE.name)
    if not token or not secret_key:
        return False
    try:
        decode_session_token(token, secret_key, UUID)
    except HTTPException:
        return False
    return True


class BodyLimit:
    def __init__(self, app: ASGIApp, secret_key: Callable[[], str | None]) -> None:
        self._app = app
        self._secret_key = secret_key

    def _limit(self, scope: Scope, headers: Headers) -> int:
        upload = _upload_limit(scope["path"])
        if upload is not None and _signed(headers, self._secret_key()):
            return upload
        return DEFAULT_LIMIT

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        limit = self._limit(scope, headers)
        declared = headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            await _refused(limit)(scope, receive, send)
            return
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    # A body sent in chunks declares no length. The route is
                    # reading it inside the app's exception handling, which
                    # answers this as it answers any refusal.
                    raise HTTPException(413, _detail(limit))
            return message

        await self._app(scope, counted, send)


def _detail(limit: int) -> str:
    return f"request body over {limit} bytes"


def _refused(limit: int) -> JSONResponse:
    return JSONResponse({"detail": _detail(limit)}, status_code=413)
