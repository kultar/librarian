"""A feed: one API's reads for a while, for code that holds no identity.

A link (`librarian.links`) brings one download to code that must not be the agent. Some
of what such code needs is not one download. A package manager restores what a build
depends on from a registry, and that is a conversation: an index that says where the
packages are, then each of them. So the agent asks for a feed: an address that stands in
for one API for some minutes. Whoever holds it makes that API's reads through it, with no
key. Each read runs as the agent that asked, under its rules and on its record, and what
the API answers comes back with the API's own address replaced by the feed's, so that
the next request comes here as well.

A feed is for reads only, of one API that a person has named for feeds
(`files.feed_apis`), and of that API only what its registry entry holds as a read. Unlike
a link it is good many times, which is what a registry's client needs, so it is held to
one API and to minutes. Its token is not kept: only its SHA-256, which is what a feed is
found by.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import unquote

from pydantic import BaseModel, Field

from librarian.calls import ArgValue, Caller, CallRequest
from librarian.errors import LibrarianError
from librarian.registry.models import Access, ApiEntry, Operation, ParamLocation

# How many feeds one agent may have open at a time.
FEEDS_AT_ONCE = 5
# How long a feed is still known after its time: it is then said to have run out, where
# it would otherwise be said never to have been.
REMEMBERED = timedelta(hours=1)
# A token as `secrets.token_urlsafe(32)` makes it.
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_PLACE = re.compile(r"\{([^{}/]+)\}")
# A feed as a store hands it back: what it stands for (the `Feed`, as JSON; empty once
# its time is over) and until when it is good.
Found = tuple[str, datetime]


class FeedError(LibrarianError):
    """A feed was not made, or cannot be read through. `status` is the HTTP status that
    says so."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class Feed(BaseModel):
    """What is kept of a feed: which API it stands in for, and as whom. Never its token."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    caller: Caller
    api: str
    expires_at: datetime


class FeedStore(Protocol):
    async def save_feed(
        self, feed_id: str, token_sha256: str, agent: str, data: str, expires_at: datetime
    ) -> None: ...
    async def find_feed(self, token_sha256: str) -> Found | None: ...
    async def live_feeds(self, agent: str, now: datetime) -> int: ...
    async def drop_feeds(self, now: datetime, forgotten: datetime) -> int: ...


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class _Kept:
    """A feed as this process's own memory keeps it, where there is no database."""

    agent: str
    data: str
    until: datetime


class Feeds:
    """Makes feeds, and says what a feed's token stands for while its time lasts."""

    def __init__(self, store: FeedStore | None) -> None:
        self.store = store
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)
        # Without a database: this process's own memory (one replica, lost on restart),
        # by the token's SHA-256.
        self._kept: dict[str, _Kept] = {}

    async def make(self, api: str, caller: Caller, keep: timedelta) -> tuple[str, Feed]:
        """A feed of this API as this caller, good for `keep`. Returns its token, which
        is told to the caller and kept nowhere, and what is kept."""
        if keep <= timedelta(0):
            raise FeedError("feeds are switched off here (files.feed_minutes is 0)", 404)
        now = self.clock()
        # Counted before the feed is kept, as an agent's links are: of two replicas
        # asked at the very same moment, each may let one through.
        if await self._live(caller.agent, now) >= FEEDS_AT_ONCE:
            raise FeedError(
                f"{caller.agent} has {FEEDS_AT_ONCE} feeds open already: one is free again "
                "when its time is over",
                429,
            )
        feed = Feed(caller=caller, api=api, expires_at=now + keep)
        token = secrets.token_urlsafe(32)
        if self.store is None:
            self._kept[_sha256(token)] = _Kept(
                caller.agent, feed.model_dump_json(), feed.expires_at
            )
        else:
            await self.store.save_feed(
                feed.id, _sha256(token), caller.agent, feed.model_dump_json(), feed.expires_at
            )
        return token, feed

    async def _live(self, agent: str, now: datetime) -> int:
        if self.store is not None:
            return await self.store.live_feeds(agent, now)
        return sum(1 for kept in self._kept.values() if kept.agent == agent and kept.until > now)

    async def known(self, token: str) -> Feed:
        """The feed this token is for, while its time lasts."""
        key = _sha256(token)
        found: Found | None = None
        if not _TOKEN.fullmatch(token):
            pass  # not a token at all: nothing is looked up
        elif self.store is not None:
            found = await self.store.find_feed(key)
        elif (kept := self._kept.get(key)) is not None:
            found = (kept.data, kept.until)
        if found is None:
            raise FeedError(
                "there is no such feed: it was never made, or its time was over long ago", 404
            )
        data, until = found
        if until <= self.clock():
            raise FeedError(
                f"this feed's time was over at {until.isoformat(timespec='seconds')}: "
                "ask for a new one",
                410,
            )
        try:
            return Feed.model_validate_json(data)
        except ValueError:  # written by another version of librarian
            raise FeedError(
                "what this feed stands for cannot be read here: ask for a new one", 410
            ) from None

    async def sweep(self) -> int:
        """Forget what the feeds past their time stood for, and after a while the feeds
        themselves. Returns how many feeds went."""
        now = self.clock()
        if self.store is not None:
            return await self.store.drop_feeds(now, now - REMEMBERED)
        gone = [key for key, kept in self._kept.items() if kept.until <= now - REMEMBERED]
        for key in gone:
            del self._kept[key]
        for kept in self._kept.values():
            if kept.until <= now:
                kept.data = ""
        return len(gone)


def _fits(op: Operation, path: str) -> tuple[int, dict[str, str]] | None:
    """Whether `path` is one this operation reads: how much of the operation's own path
    is written out (the more, the closer the fit) and what the rest gives for its
    parameters in the path; or None."""
    slashes = {p.name for p in op.parameters if p.location is ParamLocation.PATH and p.allow_slash}
    pattern, written, at = "", 0, 0
    for place in _PLACE.finditer(op.path):
        pattern += re.escape(op.path[at : place.start()])
        written += place.start() - at
        pattern += "(.+)" if place.group(1) in slashes else "([^/]+)"
        at = place.end()
    pattern += re.escape(op.path[at:])
    written += len(op.path) - at
    found = re.fullmatch(pattern, path)
    if found is None:
        return None
    names = [place.group(1) for place in _PLACE.finditer(op.path)]
    return written, dict(zip(names, found.groups(), strict=True))


def read_for(entry: ApiEntry, path: str, query: Mapping[str, str]) -> CallRequest | None:
    """The read of this API that a GET of `path` is, or None where the API's entry holds
    no such read. `path` is as it arrived: each part of it that an operation leaves to a
    parameter is decoded here, once. Of several operations that fit, the one whose own
    path is written out the furthest. What the query gives is passed on only for the
    parameters that operation has in the query."""
    best: tuple[int, Operation, dict[str, str]] | None = None
    for op in entry.operations:
        if op.method.upper() != "GET" or op.access is not Access.READ:
            continue
        fit = _fits(op, path)
        if fit is not None and (best is None or fit[0] > best[0]):
            best = (fit[0], op, fit[1])
    if best is None:
        return None
    _, op, in_path = best
    args: dict[str, ArgValue] = {name: unquote(value) for name, value in in_path.items()}
    for param in op.parameters:
        if param.location is ParamLocation.QUERY and param.name in query:
            args[param.name] = query[param.name]
    # One answer as it came, whatever its type: a registry's index and its packages both.
    return CallRequest(api=entry.id, operation=op.id, args=args, accept="*/*")
