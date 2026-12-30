"""A link to one raw download, for code that holds no identity.

Code beside an agent gets a read's bytes from `/v1/raw`, as the agent. Some code must
not be the agent: a sandbox that runs what nobody has reviewed (the tests of a pull
request) may not ask librarian for anything, and still needs one thing brought to it,
such as a repository's archive at one commit. So the agent asks for a link to that one
read and hands it over. Whoever holds the link collects the answer once, within
minutes, with no key; the read runs as the agent that asked.

A link is its token, and the token is not kept: only its SHA-256, which is what a link
is found by. What is written down of a link anywhere else (the audit trail, a refusal)
names it by an id that has nothing to do with the token.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from pydantic import BaseModel, Field

from librarian.calls import Caller, CallRequest
from librarian.errors import LibrarianError

# How many links one agent may have waiting to be collected.
LINKS_AT_ONCE = 20
# How long a link is still known after its time: it is then said to have run out, or to
# have been used, where it would otherwise be said never to have been.
REMEMBERED = timedelta(hours=1)
# A token as `secrets.token_urlsafe(32)` makes it.
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
USED = "this link was used already, and a link is good for one collection: ask for a new one"
# A link as a store hands it back: what it stands for (the `Link`, as JSON; empty once it
# is used or past its time), until when it is good, and when it was used.
Found = tuple[str, datetime, datetime | None]


class LinkError(LibrarianError):
    """A link was not made, or cannot be collected. `status` is the HTTP status that
    says so."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class Link(BaseModel):
    """What is kept of a link: what it reads, and as whom. Never its token."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    caller: Caller
    request: CallRequest
    expires_at: datetime


class LinkStore(Protocol):
    async def save_link(
        self, link_id: str, token_sha256: str, agent: str, data: str, expires_at: datetime
    ) -> None: ...
    async def find_link(self, token_sha256: str) -> Found | None: ...
    async def use_link(self, token_sha256: str, now: datetime) -> bool: ...
    async def live_links(self, agent: str, now: datetime) -> int: ...
    async def drop_links(self, now: datetime, forgotten: datetime) -> int: ...


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class _Kept:
    """A link as this process's own memory keeps it, where there is no database."""

    agent: str
    data: str
    until: datetime
    used: datetime | None = None


class Links:
    """Makes links, and gives each one out once."""

    def __init__(self, store: LinkStore | None) -> None:
        self.store = store
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        # Without a database: this process's own memory (one replica, lost on restart),
        # by the token's SHA-256.
        self._kept: dict[str, _Kept] = {}

    async def make(self, request: CallRequest, caller: Caller, keep: timedelta) -> tuple[str, Link]:
        """A link to this read as this caller, good once and for `keep`. Returns its
        token, which is told to the caller and kept nowhere, and what is kept."""
        if keep <= timedelta(0):
            raise LinkError("links are switched off here (files.link_minutes is 0)", 404)
        now = self.clock()
        # Counted before the link is kept, as an agent's uploads are: of two replicas
        # asked at the very same moment, each may let one through.
        if await self._live(caller.agent, now) >= LINKS_AT_ONCE:
            raise LinkError(
                f"{caller.agent} has {LINKS_AT_ONCE} links waiting to be collected already: "
                "one is free again when it has been collected or its time is over",
                429,
            )
        link = Link(caller=caller, request=request, expires_at=now + keep)
        token = secrets.token_urlsafe(32)
        if self.store is None:
            self._kept[_sha256(token)] = _Kept(
                caller.agent, link.model_dump_json(), link.expires_at
            )
        else:
            await self.store.save_link(
                link.id, _sha256(token), caller.agent, link.model_dump_json(), link.expires_at
            )
        return token, link

    async def _live(self, agent: str, now: datetime) -> int:
        if self.store is not None:
            return await self.store.live_links(agent, now)
        return sum(
            1
            for kept in self._kept.values()
            if kept.agent == agent and kept.used is None and kept.until > now
        )

    async def known(self, token: str) -> Link:
        """The link this token is for, while it can still be collected. Nothing is used
        up by looking."""
        key = _sha256(token)
        found: Found | None = None
        if not _TOKEN.fullmatch(token):
            pass  # not a token at all: nothing is looked up
        elif self.store is not None:
            found = await self.store.find_link(key)
        elif (kept := self._kept.get(key)) is not None:
            found = (kept.data, kept.until, kept.used)
        if found is None:
            raise LinkError(
                "there is no such link: it was never made, or its time was over long ago", 404
            )
        data, until, used = found
        if used is not None:
            raise LinkError(USED, 410)
        if until <= self.clock():
            raise LinkError(
                f"this link's time was over at {until.isoformat(timespec='seconds')}: "
                "ask for a new one",
                410,
            )
        try:
            return Link.model_validate_json(data)
        except ValueError:  # written by another version of librarian
            raise LinkError(
                "what this link stands for cannot be read here: ask for a new one", 410
            ) from None

    async def take(self, token: str) -> Link:
        """The link this token is for, used up by this call: the next call, and one made
        at the same moment through another replica, is told that it was used."""
        link = await self.known(token)
        if not await self._use(_sha256(token), self.clock()):
            raise LinkError(USED, 410)  # another collection got there first
        return link

    async def _use(self, key: str, now: datetime) -> bool:
        if self.store is not None:
            return await self.store.use_link(key, now)
        kept = self._kept.get(key)
        if kept is None or kept.used is not None or kept.until <= now:
            return False
        kept.data, kept.used = "", now
        return True

    async def sweep(self) -> int:
        """Forget what the links past their time stood for, and after a while the links
        themselves. Returns how many links went."""
        now = self.clock()
        if self.store is not None:
            return await self.store.drop_links(now, now - REMEMBERED)
        gone = [key for key, kept in self._kept.items() if kept.until <= now - REMEMBERED]
        for key in gone:
            del self._kept[key]
        for kept in self._kept.values():
            if kept.until <= now:
                kept.data = ""
        return len(gone)
