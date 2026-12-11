"""One request waits in a place, across replicas.

Each replica has a memory of its own, and one database between them. Where a request
waits on a person (a write to approve, a sign-in, a key to add), the same request asked
for through another replica has to find the one that waits, not open a second: the
person would get two messages, and answering one would leave the other waiting.

A place is a small document in the database, named after what is asked for. Its state is
the start of the id of the request that holds it, its data that id. Only one replica can
create it, and only one can take it over from a request that no longer waits. Two
replicas asked at the same moment therefore open one request between them, as one replica
asked twice does.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol


class PlaceStore(Protocol):
    async def create_doc_if_absent(self, kind: str, doc_id: str, state: str, data: str) -> bool: ...
    async def get_doc(self, kind: str, doc_id: str) -> str | None: ...
    async def transition_doc(
        self, kind: str, doc_id: str, from_state: str, to_state: str, data: str
    ) -> bool: ...


async def take_place[T](
    store: PlaceStore,
    kind: str,
    place: str,
    mine: str,
    *,
    load: Callable[[str], Awaitable[T | None]],
    waits: Callable[[T], bool],
) -> T | None:
    """Take the place for the request with the id `mine`. None: it has the place now.
    Otherwise the request that holds it and still waits, which is the one to join.

    `load` gets a request by its id as the database has it (None: not kept yet, because
    its replica took the place a moment ago and is saving it). `waits` says whether a
    request still waits for its person."""
    state = mine[:16]
    if await store.create_doc_if_absent(kind, place, state, mine):
        return None
    for _ in range(4):
        holder_id = await store.get_doc(kind, place) or ""
        holder: T | None = None
        for _ in range(10):
            holder = await load(holder_id)
            if holder is not None:
                break
            await asyncio.sleep(0.05)  # its replica has the place and is saving it
        if holder is not None and waits(holder):
            return holder
        if await store.transition_doc(kind, place, holder_id[:16], state, mine):
            return None
    return None  # the place changed hands four times while we looked: ask anyway
