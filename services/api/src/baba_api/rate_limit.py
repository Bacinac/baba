"""The login limits, keyed on a client address the caller cannot write, and the
work budgets, keyed on who is signed in.

X-Forwarded-For counts only from the peers named in BABA_TRUSTED_PROXIES (the
web proxy in front). Trust is per peer, not a global switch: the api port stays
published on the LAN (DIDA reads it there), so a header honoured from anyone
would let any LAN host rotate fake addresses past the login limit.

A work budget sits on a route whose answer costs the server far more than the
request costs the caller: a model forward pass, a provider call that is billed,
an ffmpeg re-encode. Those routes are behind a session, so the budget belongs
to the account (a peer key is its own account), not to an address.
"""

from __future__ import annotations

import logging
import math
import os

from fastapi import Depends, HTTPException
from home_core.rate_limit import LoginLimits, TokenBucketLimiter, TrustedPeers

from baba_api.auth import AuthUser, current_user

log = logging.getLogger(__name__)

TRUSTED_PROXIES = TrustedPeers(os.environ.get("BABA_TRUSTED_PROXIES", ""))

LOGIN = LoginLimits(TRUSTED_PROXIES)


class WorkBudget:
    """`burst` calls at once, then `per_minute` sustained, per account."""

    def __init__(self, name: str, *, burst: int, per_minute: float) -> None:
        self.name = name
        self._bucket = TokenBucketLimiter(
            capacity=burst, refill_per_s=per_minute / 60.0, max_keys=1_000
        )
        self._retry_after = {"Retry-After": str(math.ceil(60.0 / per_minute))}

    def spend(self, user: AuthUser) -> None:
        if not self._bucket.take(f"{user.id}:{user.username}"):
            log.warning("rate limit: %s budget exhausted for %s", self.name, user.username)
            raise HTTPException(
                429, f"too many {self.name} requests; try again shortly", headers=self._retry_after
            )

    async def __call__(self, user: AuthUser = Depends(current_user)) -> None:
        self.spend(user)

    def clear(self) -> None:
        self._bucket.clear()


# A forward pass of a model loaded in this process: visual search, SAM2 clicks
# in the zone editor (a person clicks a polygon out in a few seconds).
INFERENCE = WorkBudget("inference", burst=20, per_minute=20)
# A call to the configured AI provider, billed per request.
PROVIDER = WorkBudget("AI provider", burst=5, per_minute=6)
# A clip that has to be re-encoded rather than cut; a cached or copied clip is free.
TRANSCODE = WorkBudget("clip re-encode", burst=10, per_minute=12)
