"""Write approvals and grants.

Every write is either approved by a human for that exact request, or matches a
*grant*: a bounded, expiring, revocable permission (same agent, same API and
operation, pinned argument values). Grants come from "approve and allow similar"
on the approval page, or from operator config (for autonomous agents).

Agents never approve anything: approvals come only from the approval page.

With a database, several replicas share all of it, and none trusts its own memory of
it: a grant is read from the database when a write asks for one, its uses are counted
there, and a revoke is written so that no replica's older copy can undo it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, model_validator

from librarian import telemetry
from librarian.audit import AuditEvent, AuditSink
from librarian.calls import ArgValue, Caller, WriteRequest
from librarian.plans import PlannedStep, PlanRequest, Ref
from librarian.registry.models import ApiEntry, Operation

log = logging.getLogger(__name__)

POLL_SECONDS = 2.0
# How long after a replica took a write it counts as interrupted. A write is one request
# with a time limit of a minute or two; this leaves a wide margin.
INTERRUPTED_AFTER = timedelta(minutes=15)

ApproverMode = Literal["requester", "group", "requester_or_group"]


class ApprovalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    EXECUTING = "executing"  # claimed by one replica; never run twice
    DENIED = "denied"
    EXPIRED = "expired"
    EXECUTED = "executed"
    FAILED = "failed"


class WriteApproval(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    fingerprint: str
    api: str
    api_name: str
    host: str
    operation: str
    method: str
    path: str  # the operation's path template
    summary: str = ""
    request: WriteRequest
    agent: str
    principal: str | None = None
    # Who the agent's platform says it is working for, unproven (`Caller.claimed_for`):
    # for the approver to read. Never among the requesters.
    claimed_for: str | None = None
    requesters: list[str] = Field(default_factory=list[str])  # principal and/or owner
    rememberable: bool = True
    state: ApprovalState = ApprovalState.PENDING
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime
    decided_by: str | None = None
    decision: Literal["once", "grant"] | None = None
    grant_id: str | None = None
    note: str | None = None
    result: dict[str, Any] | None = None  # CallResult as JSON once executed
    executed_at: datetime | None = None  # when the write ran (the result is as of then)
    claimed_at: datetime | None = None  # when a replica took it to run it
    # A plan: several writes on this API, approved as one and run in order (then
    # `operation` is "plan" and `request` only carries the reason and idempotency key).
    steps: list[PlannedStep] = Field(default_factory=list[PlannedStep])
    # What each step answered, in order, as far as the plan has got (CallResult as JSON).
    step_results: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    progressed_at: datetime | None = None  # when the replica running a plan last recorded a step
    # The step of a plan that may or may not have reached the API: it got no answer, or
    # librarian stopped while sending it.
    step_unknown: str | None = None
    # Requested by a caller that does not wait (e.g. MCP): librarian runs the write
    # itself once approved, and the caller polls for the outcome.
    detached: bool = False
    # A plan nobody was asked about, because each of its writes was allowed already: by a
    # grant ("grant"; `grant_id` is the first of them) or by automatic approval alone
    # ("auto"). Each step says which (`PlannedStep.allowed_by`).
    ran_under: Literal["grant", "auto"] | None = None
    channel: str | None = None
    approver_group: str | None = None
    notifier_ref: dict[str, str] = Field(default_factory=dict[str, str])


class Grant(BaseModel):
    """Standing permission for one agent to make some kinds of write on one API,
    alone or as the steps of a plan."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    agent: str
    principal: str | None = None  # None = any principal (or none)
    api: str
    # The operations it covers. Until 0.25 a grant covered exactly one: `operation` is
    # still the first of them, which is all that a replica of an older version reads
    # (to it, such a grant is narrower than it is).
    operation: str = ""
    operations: list[str] = Field(default_factory=list[str])
    # Argument values that must match exactly; unpinned arguments are free.
    pinned_args: dict[str, str] = Field(default_factory=dict[str, str])
    # Where a pinned argument is checked, for one that only some of the operations take
    # (the branch that the last write of a flow moves): those operations. An argument not
    # named here is checked in every operation, as in every grant until 0.25. A replica of
    # an older version does not read this and checks each pinned argument in every
    # request: to it such a grant covers less, never more.
    pinned_in: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])
    expires_at: datetime | None = None
    max_uses: int | None = None
    max_uses_per_day: int | None = None
    uses: int = 0
    uses_today: int = 0
    day: str = ""
    created_by: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source: Literal["approval", "config"] = "approval"
    revoked: bool = False
    notify_owner: bool = True  # post a notice each time the grant is used

    @model_validator(mode="after")
    def _names_its_operations(self) -> Grant:
        named = list(dict.fromkeys(self.operations or [self.operation]))
        if not all(named):
            raise ValueError("a grant names the operations it covers")
        self.operations, self.operation = named, named[0]
        # Kept only where it says something: for an argument this grant pins, some but
        # not all of its operations. Anything else (an operation the grant does not
        # cover, say) leaves the argument checked everywhere, which is the narrow reading.
        self.pinned_in = {
            name: held
            for name, where in self.pinned_in.items()
            if name in self.pinned_args
            and (held := [op for op in named if op in where])
            and len(held) < len(named)
        }
        return self

    @property
    def scope(self) -> str:
        """What it covers, in a line: `jira.addLabel`, or `github: op, op, op`."""
        if len(self.operations) == 1:
            return f"{self.api}.{self.operation}"
        return f"{self.api}: {', '.join(self.operations)}"

    def in_force(self, now: datetime) -> bool:
        """Neither revoked nor expired: whether it has uses left is another matter."""
        return not self.revoked and (self.expires_at is None or now < self.expires_at)

    def usable(self, now: datetime) -> bool:
        if not self.in_force(now):
            return False
        if self.max_uses is not None and self.uses >= self.max_uses:
            return False
        today = now.date().isoformat()
        used_today = self.uses_today if self.day == today else 0
        return not (self.max_uses_per_day is not None and used_today >= self.max_uses_per_day)

    def matches(self, request: WriteRequest, caller: Caller, now: datetime) -> bool:
        if not self.usable(now):
            return False
        if (self.agent, self.api) != (caller.agent, request.api):
            return False
        if request.operation not in self.operations:
            return False
        if (
            self.principal is not None
            and self.principal.lower() != (caller.principal or "").lower()
        ):
            return False
        for name, value in self.pinned_args.items():
            where = self.pinned_in.get(name)
            if where is not None and request.operation not in where:
                continue  # pinned in other operations of this grant: this one has no such argument
            if _arg_text(request.args.get(name)) != value:
                return False
        return True

    def keeps(self) -> list[tuple[str, str, list[str]]]:
        """Each argument it keeps fixed: the name, the value, and the operations it is
        checked in (none named: all of them)."""
        return [
            (name, value, self.pinned_in.get(name, [])) for name, value in self.pinned_args.items()
        ]


# Which approval waits for a request, by the request's fingerprint: across replicas there
# is one (document kind; the state is the first 16 characters of that approval's id).
WAITING = "approval-open"


def _kept_as(grant: Grant) -> str:
    """The name under which the database keeps what it knows of a grant.

    A grant an approver made: its id. A grant from the config file: what it allows, not
    where it stands in the file (its id, `config-<position>`). So it keeps its revoke
    and the day's count when the list around it changes, and declared anew with other
    bounds it is another grant, with neither."""
    if grant.source == "approval":
        return grant.id
    allows = json.dumps(
        [
            grant.agent,
            grant.principal,
            grant.api,
            grant.operation,
            sorted(grant.pinned_args.items()),
            grant.max_uses_per_day,
        ]
    )
    return "config:" + hashlib.sha256(allows.encode()).hexdigest()[:40]


def _uses_key(grant: Grant) -> str:
    """Where the uses of a grant are counted, for all replicas together."""
    return f"grant:{_kept_as(grant)}"


def _day_key(grant: Grant) -> str:
    return f"grant-day:{_kept_as(grant)}"


def fixable_args(steps: Sequence[PlannedStep]) -> dict[str, tuple[str, list[str]]]:
    """What a grant for plans like this one can keep fixed: each argument the plan gives
    one value for, written out, with the operations whose steps give it. `owner` and
    `repo`, where every step is about one repository; and the `ref` of the one step that
    moves a branch, so that the grant is for that branch and not for every branch.

    Not among them: an argument two steps give different values for, one a step takes
    from an earlier step's answer, and one that a step of those operations leaves out. A
    grant could not hold such a step to it."""
    values: dict[str, set[str | None]] = {}
    where: dict[str, list[str]] = {}
    for step in steps:
        for name, value in step.args.items():
            values.setdefault(name, set()).add(None if isinstance(value, Ref) else _arg_text(value))
            if step.operation not in where.setdefault(name, []):
                where[name].append(step.operation)
    fixable: dict[str, tuple[str, list[str]]] = {}
    for name, found in values.items():
        [text] = found if len(found) == 1 else [None]
        given_by_all = all(name in step.args for step in steps if step.operation in where[name])
        if text is not None and given_by_all:
            fixable[name] = (text, where[name])
    return fixable


def _arg_text(value: ArgValue | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, list):
        return ",".join(str(v) for v in value)
    return str(value)


def _interrupted_plan(approval: WriteApproval) -> tuple[ApprovalState, str]:
    """How a plan ends that a replica took and never finished: by what it recorded step
    by step. Sets which step, if any, nobody can tell about."""
    steps, done = approval.steps, len(approval.step_results)
    made = ", ".join(step.id for step in steps[:done])
    if done and not approval.step_results[-1].get("ok"):
        before = ", ".join(step.id for step in steps[: done - 1])
        return ApprovalState.FAILED, (
            f"step {done} of {len(steps)} ({steps[done - 1].id}) did not succeed, and "
            "librarian stopped before it could record the end. "
            + (
                f"The steps before it were made and are not undone: {before}."
                if before
                else "No step was made before it."
            )
        )
    if done == len(steps):
        return ApprovalState.EXECUTED, (
            f"done: {done} writes in order (librarian stopped before it could record the end)"
        )
    approval.step_unknown = steps[done].id
    return ApprovalState.FAILED, (
        f"interrupted: librarian stopped during this plan. Of its {len(steps)} steps, "
        f"{done} had answered ({made or 'none'}); step {done + 1} ({steps[done].id}) may or "
        f"may not have reached {approval.api_name}, and nothing is undone. Check before "
        "sending anything again."
    )


class ApprovalStore(Protocol):
    async def save_doc(self, kind: str, doc_id: str, state: str, data: str) -> None: ...
    async def create_doc_if_absent(self, kind: str, doc_id: str, state: str, data: str) -> bool: ...
    async def transition_doc(
        self, kind: str, doc_id: str, from_state: str, to_state: str, data: str
    ) -> bool: ...
    async def get_doc(self, kind: str, doc_id: str) -> str | None: ...
    async def list_docs(self, kind: str, state: str | None = None) -> list[str]: ...
    async def count_hit(self, key: str, window: int) -> int: ...
    async def hits(self, keys: Sequence[str]) -> dict[str, tuple[int, int]]: ...


class WriteNotifier(Protocol):
    async def write_opened(self, approval: WriteApproval, link: str) -> None: ...
    async def write_closed(self, approval: WriteApproval) -> None: ...
    async def grant_used(self, grant: Grant, approval_like: WriteApproval) -> None: ...


class ApprovalError(Exception):
    pass


class ApprovalBroker:
    def __init__(
        self,
        notifier: WriteNotifier,
        audit: AuditSink,
        *,
        public_url: str,
        signing_key: bytes,
        approver_mode: ApproverMode = "requester_or_group",
        expire_after: timedelta = timedelta(hours=24),
        default_channel: str | None = None,
        default_approver_group: str | None = None,
        deciding_group: str | None = None,
        max_grant_days: int | None = None,
        store: ApprovalStore | None = None,
        config_grants: list[Grant] | None = None,
    ) -> None:
        self.notifier = notifier
        self.audit = audit
        self.public_url = public_url.rstrip("/")
        self._signing_key = signing_key
        self.approver_mode: ApproverMode = approver_mode
        self.expire_after = expire_after
        self.default_channel = default_channel
        # Who gets pinged (a Slack user group, for the card)...
        self.default_approver_group = default_approver_group
        # ...and who may decide: the identity provider's group (`approvers.group`), as the
        # auth proxy sends it. None: no group can approve; only requesters.
        self.deciding_group = deciding_group
        # Ceiling on grant length (`writes.max_grant_days`); None: until revoked is allowed.
        self.max_grant_days = max_grant_days
        # How long a write may be "executing" before it is taken for interrupted. Far
        # longer than one request can take; the service raises it when requests are
        # allowed to take longer than usual.
        self.interrupted_after = INTERRUPTED_AFTER
        self.store = store
        self._approvals: dict[str, WriteApproval] = {}
        # The approvals this replica is sending right now. Its own copy of one is ahead
        # of the database until it is finished, and is not replaced by what is read back.
        self._running: set[str] = set()
        self._events: dict[str, asyncio.Event] = {}
        # The grants as last read from the database (`refresh_grants`), and those of
        # this replica's config file. Never the place a decision is made from without
        # reading again: another replica may have made, changed or revoked one.
        self._grants: dict[str, Grant] = {g.id: g for g in (config_grants or [])}
        # Uses that versions before 0.24.1 counted in a grant's own record, by grant id.
        # They stay there, and what is counted since (beside the record) comes on top.
        self._counted_before: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def set_signing_key(self, key: bytes) -> None:
        self._signing_key = key

    # -- persistence -------------------------------------------------------------

    async def restore(self) -> None:
        if self.store is None:
            return
        for state in (ApprovalState.PENDING, ApprovalState.APPROVED):
            for data in await self.store.list_docs("approval", state.value):
                approval = WriteApproval.model_validate_json(data)
                self._approvals[approval.id] = approval
                self._events.setdefault(approval.id, asyncio.Event())
        await self.refresh_grants()

    async def refresh(self) -> None:
        """What other replicas know and this one may not: the writes and plans waiting
        for a person, and the grants. The console lists both."""
        await self.refresh_pending()
        await self.refresh_grants()

    async def refresh_pending(self) -> None:
        """Pick up the approvals opened through other replicas, and what was decided
        there about the ones this replica still has as waiting."""
        if self.store is None:
            return
        waiting: set[str] = set()
        for data in await self.store.list_docs("approval", ApprovalState.PENDING.value):
            stored = WriteApproval.model_validate_json(data)
            waiting.add(stored.id)
            if stored.id not in self._approvals:
                self._approvals[stored.id] = stored
                self._events.setdefault(stored.id, asyncio.Event())
        for approval in list(self._approvals.values()):
            if approval.state is ApprovalState.PENDING and approval.id not in waiting:
                await self.load(approval.id)  # decided through another replica

    async def refresh_grants(self) -> None:
        """Read the grants again from the database, with how often each has been used:
        one made, changed or revoked through another replica is known here from then on.

        Grants from the config file stay as this replica's config has them. Of those
        the database keeps one thing: that someone revoked it (see `revoke_grant`).
        """
        if self.store is None:
            return
        stored: dict[str, Grant] = {}
        switched_off: set[str] = set()  # the config grants someone revoked
        for data in await self.store.list_docs("grant"):
            grant = Grant.model_validate_json(data)
            if grant.source == "approval":
                stored[grant.id] = grant
            elif grant.revoked:
                switched_off.add(_kept_as(grant))
        grants = {g.id: g for g in self._grants.values() if g.source == "config"}
        for grant in grants.values():
            grant.revoked = _kept_as(grant) in switched_off
        before = {grant.id: grant.uses for grant in stored.values()}
        grants.update(stored)
        counted = await self.store.hits(
            [key for grant in grants.values() for key in (_uses_key(grant), _day_key(grant))]
        )
        today = datetime.now(UTC).date()
        for grant in grants.values():
            uses = before.get(grant.id, 0) + counted.get(_uses_key(grant), (0, 0))[1]
            day, used = counted.get(_day_key(grant), (0, 0))
            used = used if day == today.toordinal() else 0
            # A count runs past its cap when the grant is asked for after it is used up.
            grant.uses = uses if grant.max_uses is None else min(uses, grant.max_uses)
            grant.uses_today = (
                used if grant.max_uses_per_day is None else min(used, grant.max_uses_per_day)
            )
            grant.day = today.isoformat()
        self._counted_before = before
        self._grants = grants

    async def _save(self, approval: WriteApproval) -> None:
        if self.store is not None:
            await self.store.save_doc(
                "approval", approval.id, approval.state.value, approval.model_dump_json()
            )

    def _record(self, grant: Grant) -> str:
        """A grant as the database keeps it. Its uses are not in it: they are counted
        beside it (`_take_use`), so that using a grant never writes the grant, and a
        replica's older copy can never replace a revoke or a new expiry."""
        return grant.model_copy(
            update={"uses": self._counted_before.get(grant.id, 0), "uses_today": 0, "day": ""}
        ).model_dump_json()

    async def add_grant(self, grant: Grant) -> Grant:
        """Keep a new grant. With a database every replica honours it from its next
        write on."""
        self._grants[grant.id] = grant
        if self.store is not None and grant.source == "approval":
            await self.store.save_doc("grant", grant.id, "active", self._record(grant))
        return grant

    async def _change_grant(self, grant: Grant) -> None:
        """Write a change to an active grant. Never onto a revoked one: a grant revoked
        through another replica a moment ago stays revoked."""
        if self.store is None or grant.source != "approval":
            return
        if not await self.store.transition_doc(
            "grant", grant.id, "active", "active", self._record(grant)
        ):
            await self.refresh_grants()
            raise ApprovalError("this grant is no longer active")

    async def load(self, approval_id: str) -> WriteApproval | None:
        """The approval as the database has it now (another replica may have decided or
        run it), merged into this replica's copy.

        Not while this replica is sending it: then its own copy is the newest there is,
        and what the database has is behind. Replacing the copy with that (someone asks
        how the write stands, and the answer arrives a moment late) would take back what
        the replica has recorded since, such as a step of a plan that has just answered.
        """
        if approval_id in self._running:
            return self._approvals.get(approval_id)
        if self.store is not None:
            data = await self.store.get_doc("approval", approval_id)
            if data is not None:
                stored = WriteApproval.model_validate_json(data)
                current = self._approvals.get(approval_id)
                if current is None:
                    self._approvals[approval_id] = stored
                    self._events.setdefault(approval_id, asyncio.Event())
                    return stored
                if approval_id in self._running:
                    return current  # taken to be sent here while the read was on its way
                for name in WriteApproval.model_fields:
                    setattr(current, name, getattr(stored, name))
                return current
        return self._approvals.get(approval_id)

    # -- grants ----------------------------------------------------------------------

    def grants(self, include_inactive: bool = False) -> list[Grant]:
        now = datetime.now(UTC)
        return sorted(
            (g for g in self._grants.values() if include_inactive or g.usable(now)),
            key=lambda g: g.created_at,
        )

    def find_grant(self, request: WriteRequest, caller: Caller) -> Grant | None:
        """The grant that covers this write, as far as this replica knows since it last
        read them. To run a write under a grant, `take_grant`."""
        now = datetime.now(UTC)
        return next((g for g in self.grants() if g.matches(request, caller, now)), None)

    async def take_grant(
        self, request: WriteRequest, caller: Caller, *, rememberable: bool = True
    ) -> Grant | None:
        """The grant this write may run under, with one use of it taken. None: a person
        has to decide.

        The grants are read from the database for this: one made through another replica
        counts at once, and so does a revoke. `rememberable` is the operation's: a write
        of a kind that is approved each time (a DELETE) runs under no grant, wherever
        the grant comes from."""
        if not rememberable:
            return None
        await self.refresh_grants()
        now = datetime.now(UTC)
        for grant in self.grants():
            if grant.matches(request, caller, now) and await self._take_use(grant, now):
                return grant
        return None

    async def take_use(self, grant: Grant) -> bool:
        """One more use of a grant a write is about to run under (a step of a plan).
        False: it has none left."""
        return await self._take_use(grant, datetime.now(UTC))

    async def grant_in_force(self, grant_id: str) -> Grant | None:
        """The grant, as the database has it now, if it is neither revoked nor expired."""
        await self.refresh_grants()
        grant = self._grants.get(grant_id)
        return grant if grant is not None and grant.in_force(datetime.now(UTC)) else None

    async def _take_use(self, grant: Grant, now: datetime) -> bool:
        """Count one use of this grant. False: it has none left (today, or at all).

        With a database the uses are counted there, one count for all replicas: two of
        them cannot both take the last one. The day's cap is counted first, so that a
        write refused for today does not use up one of the grant's uses in all."""
        day = now.date()
        if self.store is None:
            if grant.day != day.isoformat():
                grant.day, grant.uses_today = day.isoformat(), 0
            grant.uses += 1
            grant.uses_today += 1
            return True  # `matches` saw that it has uses left, and nobody else counts
        if grant.max_uses_per_day is not None:
            used = await self.store.count_hit(_day_key(grant), day.toordinal())
            if used > grant.max_uses_per_day:
                return False
            grant.day, grant.uses_today = day.isoformat(), used
        uses = self._counted_before.get(grant.id, 0) + await self.store.count_hit(
            _uses_key(grant), 0
        )
        if grant.max_uses is not None and uses > grant.max_uses:
            return False
        grant.uses = uses
        return True

    def grant_expiry(self, days: int | None) -> datetime | None:
        """When a grant of `days` (None: until revoked) expires, within the ceiling."""
        if days is not None and days < 1:
            raise ApprovalError("a grant lasts at least a day")
        if self.max_grant_days is not None and (days is None or days > self.max_grant_days):
            raise ApprovalError(
                f"grants here last at most {self.max_grant_days} days (writes.max_grant_days)"
            )
        return None if days is None else datetime.now(UTC) + timedelta(days=days)

    async def _grant(self, grant_id: str) -> Grant:
        """The grant as the database has it now, not as this replica last saw it."""
        await self.refresh_grants()
        grant = self._grants.get(grant_id)
        if grant is None:
            raise ApprovalError(f"unknown grant {grant_id!r}")
        return grant

    async def adjust_grant(self, grant_id: str, by: str, *, days: int | None) -> Grant:
        """Give an active grant a new expiry: `days` from now, or None for until revoked."""
        grant = await self._grant(grant_id)
        if grant.source == "config":
            raise ApprovalError("this grant comes from the config file; change it there")
        if not grant.usable(datetime.now(UTC)):
            raise ApprovalError("this grant is no longer active")
        grant.expires_at = self.grant_expiry(days)
        await self._change_grant(grant)
        await self.audit.record(
            AuditEvent(
                event="grant_adjusted",
                api=grant.api,
                operation=grant.operation,
                caller=by,
                detail=f"grant {grant.id} for {grant.agent}: "
                + (f"expires in {days} days" if days is not None else "until revoked"),
                extra={"days": days},
            )
        )
        return grant

    async def set_grant_notices(self, grant_id: str, by: str, *, on: bool) -> Grant:
        """Whether each use of this grant is posted to the channel (writes.announce_grants
        must be on too)."""
        grant = await self._grant(grant_id)
        if grant.source == "config":
            raise ApprovalError("this grant comes from the config file; change it there")
        grant.notify_owner = on
        await self._change_grant(grant)
        await self.audit.record(
            AuditEvent(
                event="grant_adjusted",
                api=grant.api,
                operation=grant.operation,
                caller=by,
                detail=f"grant {grant.id} for {grant.agent}: notices " + ("on" if on else "off"),
                extra={"notify_owner": on},
            )
        )
        return grant

    async def revoke_grant(self, grant_id: str, by: str) -> Grant:
        """The kill switch. With a database it holds on every replica from its next
        write on, and nothing a replica does afterwards takes it back.

        A grant from the config file is revoked the same way: the database keeps that it
        was, for as long as the config declares the same grant, wherever in the file.
        Changed there in any way that changes what it allows, it is another grant and is
        not revoked."""
        grant = await self._grant(grant_id)
        grant.revoked = True
        if self.store is not None:
            await self.store.save_doc("grant", _kept_as(grant), "revoked", self._record(grant))
        await self.audit.record(
            AuditEvent(
                event="grant_revoked",
                api=grant.api,
                operation=grant.operation,
                caller=by,
                detail=f"grant {grant.id} for {grant.agent}",
            )
        )
        return grant

    # -- approvals -----------------------------------------------------------------

    def pending(self) -> list[WriteApproval]:
        return sorted(
            (a for a in self._approvals.values() if a.state is ApprovalState.PENDING),
            key=lambda a: a.created_at,
        )

    def detached_unfinished(self) -> list[WriteApproval]:
        return [
            a
            for a in self._approvals.values()
            if a.detached and a.state in (ApprovalState.PENDING, ApprovalState.APPROVED)
        ]

    @staticmethod
    def _key_doc(agent: str, idempotency_key: str) -> str:
        return hashlib.sha256(f"{agent}\0{idempotency_key}".encode()).hexdigest()[:32]

    async def _remember_key(self, approval: WriteApproval) -> None:
        """Index the approval by (agent, idempotency key) so every replica finds it."""
        key = approval.request.idempotency_key
        if key and self.store is not None:
            await self.store.save_doc(
                "idempotency", self._key_doc(approval.agent, key), approval.state.value, approval.id
            )

    async def find_by_key(self, caller: Caller, idempotency_key: str) -> WriteApproval | None:
        """The live or executed write this agent already made with this key, if any
        (pending, approved, running or executed; on any replica)."""
        live = (
            ApprovalState.PENDING,
            ApprovalState.APPROVED,
            ApprovalState.EXECUTING,
            ApprovalState.EXECUTED,
        )
        found = next(
            (
                a
                for a in self._approvals.values()
                if a.agent == caller.agent
                and a.request.idempotency_key == idempotency_key
                and a.state in live
            ),
            None,
        )
        if found is None and self.store is not None:
            approval_id = await self.store.get_doc(
                "idempotency", self._key_doc(caller.agent, idempotency_key)
            )
            if approval_id:
                stored = await self.load(approval_id)
                if stored is not None and stored.agent == caller.agent and stored.state in live:
                    found = stored
        return found

    async def record_executed(
        self, notice: WriteApproval, result: dict[str, Any], note: str
    ) -> WriteApproval:
        """Keep a write that ran without a decision (a grant, automatic approval) like any
        other executed write: `write_status` finds it and a repeat with the same
        idempotency key returns this result."""
        notice.state = ApprovalState.EXECUTED
        notice.result = result
        notice.note = note
        notice.executed_at = datetime.now(UTC)
        self._approvals[notice.id] = notice
        self._events.setdefault(notice.id, asyncio.Event())
        await self._save(notice)
        await self._remember_key(notice)
        return notice

    async def open(
        self, entry: ApiEntry, op: Operation, request: WriteRequest, caller: Caller
    ) -> WriteApproval:
        approval = WriteApproval(
            fingerprint=request.fingerprint(caller),
            api=entry.id,
            api_name=entry.name,
            host=entry.host,
            operation=op.id,
            method=op.method,
            path=op.path,
            summary=op.summary,
            request=request,
            agent=caller.agent,
            principal=caller.principal,
            claimed_for=caller.claimed_for,
            requesters=sorted(caller.requesters()),
            rememberable=bool(op.rememberable),
            expires_at=datetime.now(UTC) + self.expire_after,
            channel=entry.owners.channel or self.default_channel,
            approver_group=entry.owners.approver_group or self.default_approver_group,
        )
        return await self._open(approval, caller, {"args": request.args})

    async def _open(
        self, approval: WriteApproval, caller: Caller, extra: dict[str, Any]
    ) -> WriteApproval:
        """Put an approval in front of a person, unless the same request is waiting for
        one already: then that approval is the answer, whichever replica was asked."""
        async with self._lock:
            existing = next(
                (
                    a
                    for a in self._approvals.values()
                    if a.fingerprint == approval.fingerprint and a.state is ApprovalState.PENDING
                ),
                None,
            )
            if existing is not None:
                # As far as this replica knows. It may have been decided through another
                # one a moment ago: then this is a new request.
                existing = await self.load(existing.id)
            if existing is None or existing.state is not ApprovalState.PENDING:
                existing = await self._waiting_elsewhere(approval)
            if existing is not None:
                return existing
            self._approvals[approval.id] = approval
            self._events[approval.id] = asyncio.Event()
            await self._save(approval)
            await self._remember_key(approval)
        await self._announce(approval, caller, extra)
        return approval

    async def _waiting_elsewhere(self, approval: WriteApproval) -> WriteApproval | None:
        """Across replicas one approval waits for a request. Take that place for this
        approval (None), or return the one that has it.

        The place is a document named by the request's fingerprint; only one replica can
        create it, and only one can take it over from an approval that no longer waits.
        Two replicas asked for the same write at the same moment therefore open one
        approval between them, as one replica asked twice does."""
        if self.store is None:
            return None
        mine = approval.id[:16]
        if await self.store.create_doc_if_absent(WAITING, approval.fingerprint, mine, approval.id):
            return None
        for _ in range(4):
            holder_id = await self.store.get_doc(WAITING, approval.fingerprint) or ""
            holder: WriteApproval | None = None
            for _ in range(10):
                holder = await self.load(holder_id)
                if holder is not None:
                    break
                await asyncio.sleep(0.05)  # its replica has the place and is saving it
            if holder is not None and holder.state is ApprovalState.PENDING:
                return holder
            if await self.store.transition_doc(
                WAITING, approval.fingerprint, holder_id[:16], mine, approval.id
            ):
                return None
        return None  # the place changed hands four times while we looked: ask anyway

    async def open_plan(
        self,
        entry: ApiEntry,
        steps: list[PlannedStep],
        plan: PlanRequest,
        caller: Caller,
        *,
        rememberable: bool = False,
    ) -> WriteApproval:
        """One approval for several writes, to be run in order once someone approves
        exactly these. `rememberable`: whether the approver may also allow plans like
        it from now on. Not when one of its steps is approved each time (a DELETE)."""
        approval = self._plan(entry, steps, plan, caller)
        approval.rememberable = rememberable
        return await self._open(approval, caller, {"steps": [step.operation for step in steps]})

    async def allowed_plan(
        self,
        entry: ApiEntry,
        steps: list[PlannedStep],
        plan: PlanRequest,
        caller: Caller,
        *,
        ran_under: Literal["grant", "auto"],
        grant_id: str | None,
    ) -> WriteApproval:
        """The record of a plan nobody has to be asked about: each of its writes is
        allowed already. It is kept as an approved plan is, so that it is run, recorded
        step by step, closed if librarian stops in the middle, and found by
        `write_status` in the same way. No card is posted for it."""
        approval = self._plan(entry, steps, plan, caller)
        approval.state = ApprovalState.APPROVED
        approval.ran_under, approval.grant_id = ran_under, grant_id
        approval.note = "every write of it was allowed already"
        self._approvals[approval.id] = approval
        self._events[approval.id] = asyncio.Event()
        await self._save(approval)
        await self._remember_key(approval)
        telemetry.write_requests.add(
            1, {"librarian.api": approval.api, "outcome": "granted" if grant_id else "auto"}
        )
        await self.audit.record(
            AuditEvent(
                event="plan_allowed",
                caller=caller.agent,
                principal=caller.principal,
                api=approval.api,
                operation="plan",
                detail=plan.reason or None,
                extra={
                    "approval": approval.id,
                    "steps": [step.operation for step in steps],
                    "allowed_by": [step.allowed_by for step in steps],
                    **({"claimed_for": caller.claimed_for} if caller.claimed_for else {}),
                },
            )
        )
        return approval

    def _plan(
        self, entry: ApiEntry, steps: list[PlannedStep], plan: PlanRequest, caller: Caller
    ) -> WriteApproval:
        names = ", ".join(step.operation for step in steps)
        return WriteApproval(
            fingerprint=plan.fingerprint(caller),
            api=entry.id,
            api_name=entry.name,
            host=entry.host,
            operation="plan",
            method="PLAN",
            path=f"{len(steps)} writes in order",
            summary=f"{len(steps)} writes in order: {names}"[:500],
            request=WriteRequest(
                api=entry.id,
                operation="plan",
                reason=plan.reason,
                idempotency_key=plan.idempotency_key,
            ),
            agent=caller.agent,
            principal=caller.principal,
            claimed_for=caller.claimed_for,
            requesters=sorted(caller.requesters()),
            rememberable=False,
            expires_at=datetime.now(UTC) + self.expire_after,
            channel=entry.owners.channel or self.default_channel,
            approver_group=entry.owners.approver_group or self.default_approver_group,
            steps=steps,
        )

    async def _announce(
        self, approval: WriteApproval, caller: Caller, extra: dict[str, Any]
    ) -> None:
        telemetry.write_requests.add(
            1, {"librarian.api": approval.api, "outcome": "approval_requested"}
        )
        await self.audit.record(
            AuditEvent(
                event="write_requested",
                caller=caller.agent,
                principal=caller.principal,
                api=approval.api,
                operation=approval.operation,
                detail=approval.request.reason or None,
                extra={
                    "approval": approval.id,
                    **extra,
                    **({"claimed_for": caller.claimed_for} if caller.claimed_for else {}),
                },
            )
        )
        await self.notifier.write_opened(approval, self.link(approval))
        await self._save_notifier_ref(approval)

    async def progress(self, approval: WriteApproval) -> bool:
        """Keep how far a plan has got, and that this replica is still at work on it.

        If the replica stops in the middle, the record then says which steps were made.
        And a plan takes as long as all its steps together, so each recorded step
        restarts the clock by which `close_interrupted` tells a stopped replica from a
        slow API.

        False: by the record the plan is no longer being run (this replica was not
        answering for so long that the plan was closed as interrupted, and someone may
        have acted on that). Nothing more of it may be sent.
        """
        approval.progressed_at = datetime.now(UTC)
        if self.store is None:
            return True
        executing = ApprovalState.EXECUTING.value
        return await self.store.transition_doc(
            "approval", approval.id, executing, executing, approval.model_dump_json()
        )

    async def _save_notifier_ref(self, approval: WriteApproval) -> None:
        """Store where the notifier posted, so the replica that closes the approval can
        update that message. Only while still pending: never overwrites a decision."""
        if self.store is None or not approval.notifier_ref:
            return
        data = await self.store.get_doc("approval", approval.id)
        stored = WriteApproval.model_validate_json(data) if data else approval
        stored.notifier_ref = dict(approval.notifier_ref)
        pending = ApprovalState.PENDING.value
        await self.store.transition_doc(
            "approval", approval.id, pending, pending, stored.model_dump_json()
        )

    async def wait(self, approval_id: str, max_wait: float | None = None) -> WriteApproval:
        approval = self._approvals[approval_id]
        event = self._events[approval_id]
        loop = asyncio.get_running_loop()
        remaining = (approval.expires_at - datetime.now(UTC)).total_seconds()
        limit = remaining if max_wait is None else min(max_wait, remaining)
        deadline = loop.time() + max(limit, 0)
        while approval.state is ApprovalState.PENDING:
            left = deadline - loop.time()
            if left <= 0:
                if datetime.now(UTC) >= approval.expires_at:
                    with contextlib.suppress(LookupError):  # decided at the last moment
                        await self._decide(
                            approval, ApprovalState.EXPIRED, None, "no one approved in time"
                        )
                break
            try:
                await asyncio.wait_for(event.wait(), timeout=min(left, POLL_SECONDS))
            except TimeoutError:
                await self.load(approval_id)
        return approval

    def approval_route(self, requesters: set[str], *, link_holders: bool = False) -> str | None:
        """Why no human could approve such a write, or None if someone can.

        Checked before opening an approval so a write nobody can approve is refused
        at once instead of waiting until it expires (e.g. an autonomous agent with no
        owner when only requesters may approve). `link_holders`: approver pages are
        in token mode, so whoever holds the link decides and a group is not needed.
        """
        mode = self.approver_mode
        has_requester = bool(requesters)
        has_group = self.deciding_group is not None or link_holders
        if mode == "requester" and not has_requester:
            return "no one can approve: this agent has no owner and acts for no person"
        if mode == "group" and not has_group:
            return "no one can approve: no approver group is configured (approvers.group)"
        if mode == "requester_or_group" and not (has_requester or has_group):
            return (
                "no one can approve: set an owner for this agent or configure an approver "
                "group (approvers.group)"
            )
        return None

    def may_approve(
        self, approval: WriteApproval, identity: str | None, groups: set[str]
    ) -> str | None:
        """Return None if `identity` may approve, else the reason it may not."""
        if identity is None:  # token mode: link possession (local use only)
            return None
        is_requester = identity.lower() in approval.requesters
        in_group = self.deciding_group is not None and self.deciding_group in groups
        mode = self.approver_mode
        if mode == "requester" and is_requester:
            return None
        if mode == "group" and in_group:
            return None
        if mode == "requester_or_group" and (is_requester or in_group):
            return None
        requester = "the requester" + (
            f" ({', '.join(approval.requesters)})" if approval.requesters else ""
        )
        group = (
            f"members of {self.deciding_group}"
            if self.deciding_group is not None
            else "the approver group"
        )
        who = {
            "requester": requester,
            "group": group,
            "requester_or_group": f"{requester} or {group}",
        }[mode]
        why = f"Only {who} can approve this write."
        if mode == "requester" and not approval.requesters:
            why = "No one can approve this write: the agent has no owner and acts for no person."
        elif mode != "requester" and self.deciding_group is None:
            why += " No approver group is configured (approvers.group)."
        return why

    async def approve(
        self,
        approval_id: str,
        approver: str,
        *,
        remember: bool = False,
        pin: list[str] | None = None,
        grant_days: int | None = 7,
        grant_uses: int | None = None,
        grant_uses_per_day: int | None = None,
    ) -> WriteApproval:
        """`remember`: also allow writes like this one from now on (for a plan: its
        operations, alone or in a plan). `pin`: the arguments to keep fixed.
        `grant_days`: how long the grant lasts; None means until revoked."""
        approval = await self._require_pending(approval_id)
        grant: Grant | None = None
        pinned: dict[str, str] = {}
        if remember:
            if not approval.rememberable:
                raise ApprovalError(
                    "a plan with a step that is approved each time can only be approved as it is"
                    if approval.steps
                    else "this operation can only be approved once"
                )
            expires_at = self.grant_expiry(grant_days)
            pinned_in: dict[str, list[str]] = {}
            if approval.steps:
                operations = [step.operation for step in approval.steps]
                fixable = fixable_args(approval.steps)
                pinned = {name: fixable[name][0] for name in (pin or []) if name in fixable}
                pinned_in = {name: fixable[name][1] for name in pinned}
            else:
                operations = [approval.operation]
                given = {
                    name: text
                    for name, value in approval.request.args.items()
                    if (text := _arg_text(value)) is not None
                }
                pinned = {name: given[name] for name in (pin or []) if name in given}
            grant = Grant(
                agent=approval.agent,
                principal=approval.principal,
                api=approval.api,
                operations=operations,
                pinned_args=pinned,
                pinned_in=pinned_in,
                expires_at=expires_at,
                max_uses=grant_uses,
                max_uses_per_day=grant_uses_per_day,
                created_by=approver,
            )
        # The decision first: a grant is only kept for an approval this approver made
        # (another replica may have decided the request a moment ago).
        await self._decide(
            approval,
            ApprovalState.APPROVED,
            approver,
            "approved",
            decision="grant" if grant is not None else "once",
            grant_id=grant.id if grant is not None else None,
        )
        if grant is not None:
            await self.add_grant(grant)
            await self.audit.record(
                AuditEvent(
                    event="grant_created",
                    api=grant.api,
                    operation=grant.operation,
                    caller=approver,
                    detail=f"grant {grant.id} for {grant.agent}",
                    extra={
                        "operations": grant.operations,
                        "pinned": pinned,
                        "pinned_in": grant.pinned_in,
                        "days": grant_days,
                        "max_uses": grant_uses,
                        "max_uses_per_day": grant_uses_per_day,
                    },
                )
            )
        return approval

    async def deny(self, approval_id: str, approver: str) -> WriteApproval:
        approval = await self._require_pending(approval_id)
        await self._decide(approval, ApprovalState.DENIED, approver, "denied by approver")
        return approval

    async def expire(self, approval_id: str, note: str) -> None:
        approval = self._approvals.get(approval_id)
        if approval is not None and approval.state is ApprovalState.PENDING:
            with contextlib.suppress(LookupError):  # decided at this very moment: so be it
                await self._decide(approval, ApprovalState.EXPIRED, None, note)

    async def mark_detached(self, approval: WriteApproval) -> None:
        """Note that librarian itself makes this write once it is approved (its caller
        does not wait). Written only while the approval still waits: this replica's copy
        may be a moment old, and must not replace a decision made since."""
        if approval.detached:
            return
        approval.detached = True
        if self.store is None:
            return
        # Onto the approval as the database has it now (the replica that opened it may
        # have noted since where its card was posted), and only while it still waits.
        data = await self.store.get_doc("approval", approval.id)
        stored = WriteApproval.model_validate_json(data) if data else approval
        stored.detached = True
        pending = ApprovalState.PENDING.value
        if stored.state is not ApprovalState.PENDING or not await self.store.transition_doc(
            "approval", approval.id, pending, pending, stored.model_dump_json()
        ):
            await self.load(approval.id)  # decided meanwhile: take that

    async def claim(self, approval: WriteApproval) -> bool:
        """Move an approved write to EXECUTING, exactly once across all replicas."""
        if approval.state is not ApprovalState.APPROVED:
            return False
        approval.state = ApprovalState.EXECUTING
        approval.claimed_at = datetime.now(UTC)
        self._running.add(approval.id)  # from here on this replica's copy is the newest
        if self.store is None:
            return True
        try:
            claimed = await self.store.transition_doc(
                "approval",
                approval.id,
                ApprovalState.APPROVED.value,
                ApprovalState.EXECUTING.value,
                approval.model_dump_json(),
            )
        except BaseException:
            self._running.discard(approval.id)
            raise
        if not claimed:
            self._running.discard(approval.id)
            await self.load(approval.id)  # someone else claimed it; refresh our copy
        return claimed

    async def close_interrupted(self, older_than: timedelta | None = None) -> int:
        """End the writes a replica took and never finished (it was stopped, or lost the
        database, in the middle).

        Such a write stays "executing" for ever otherwise, and nobody can tell whether it
        was made. It may have been: so it is closed as failed with exactly that said,
        never run again here. `older_than` (by default `interrupted_after`) is far longer
        than a write can take, so a write another replica is making right now is left
        alone; a plan is measured from the last step it recorded.
        """
        if self.store is None:
            return 0
        if older_than is None:
            older_than = self.interrupted_after
        closed = 0
        now = datetime.now(UTC)
        executing = ApprovalState.EXECUTING.value
        for data in await self.store.list_docs("approval", executing):
            approval = WriteApproval.model_validate_json(data)
            last_seen = approval.progressed_at or approval.claimed_at or approval.created_at
            if now - last_seen < older_than:
                continue
            approval.state = ApprovalState.FAILED
            approval.note = (
                "interrupted: librarian stopped while this write was being sent, so it "
                f"may or may not have reached {approval.api_name}. Check before sending "
                "it again."
            )
            if approval.steps:
                approval.state, approval.note = _interrupted_plan(approval)
            approval.executed_at = now
            if not await self.store.transition_doc(
                "approval", approval.id, executing, approval.state.value, approval.model_dump_json()
            ):
                continue  # it finished, or another replica closed it, in the meantime
            closed += 1
            self._running.discard(approval.id)
            self._approvals[approval.id] = approval
            self._events.setdefault(approval.id, asyncio.Event()).set()
            log.warning("write %s was interrupted and is closed as failed", approval.id)
            await self.audit.record(
                AuditEvent(
                    event="write_interrupted",
                    caller=approval.agent,
                    principal=approval.principal,
                    api=approval.api,
                    operation=approval.operation,
                    detail=approval.note,
                    extra={"approval": approval.id},
                )
            )
            await self.notifier.write_closed(approval)
        return closed

    async def finish(
        self, approval: WriteApproval, ok: bool, result: dict[str, Any] | None, note: str
    ) -> None:
        approval.state = ApprovalState.EXECUTED if ok else ApprovalState.FAILED
        approval.result = result
        approval.note = note
        approval.executed_at = datetime.now(UTC)
        try:
            await self._save(approval)
        finally:
            self._running.discard(approval.id)  # the database has the newest copy again
        await self.notifier.write_closed(approval)

    async def _require_pending(self, approval_id: str) -> WriteApproval:
        approval = await self.load(approval_id)
        if approval is None or approval.state is not ApprovalState.PENDING:
            raise LookupError("this approval is no longer pending")
        if datetime.now(UTC) >= approval.expires_at:
            raise LookupError("this approval has expired")
        return approval

    async def _decide(
        self,
        approval: WriteApproval,
        state: ApprovalState,
        by: str | None,
        note: str,
        **more: Any,
    ) -> None:
        """End an approval's wait. `more`: what else the decision sets on it.

        Only an approval that still waits is decided. Of two decisions made through two
        replicas at the same moment, the first to reach the database is the decision;
        the other raises LookupError, and nothing of it is kept.
        """
        # Store first, then update the shared copy: a waiter that wakes in between must
        # not try to claim a write the database still shows as pending.
        said = {"state": state, "decided_by": by, "note": note, **more}
        decided = approval.model_copy(update=said)
        if self.store is not None and not await self.store.transition_doc(
            "approval",
            approval.id,
            ApprovalState.PENDING.value,
            state.value,
            decided.model_dump_json(),
        ):
            await self.load(approval.id)
            raise LookupError("this approval is no longer pending")
        for name, value in said.items():
            setattr(approval, name, value)
        self._events.setdefault(approval.id, asyncio.Event()).set()
        await self.audit.record(
            AuditEvent(
                event="write_decided",
                api=approval.api,
                operation=approval.operation,
                caller=by,
                detail=f"{state}: {note}",
                extra={"approval": approval.id},
            )
        )
        if state is not ApprovalState.APPROVED:
            await self.notifier.write_closed(approval)

    # -- one-time links --------------------------------------------------------------

    def link(self, approval: WriteApproval) -> str:
        return f"{self.public_url}/approvals/{approval.id}?t={self.token_for(approval)}"

    def page_token(self, purpose: str, subject: str) -> str:
        """A token for a form on a page (e.g. the console), bound to the signed-in person,
        so a request from another site cannot act for them."""
        message = f"{purpose}:{subject}".encode()
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()[:40]

    def token_for(self, approval: WriteApproval) -> str:
        message = f"write:{approval.id}:{approval.fingerprint}".encode()
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()[:40]

    def check_token(self, approval: WriteApproval, token: str) -> bool:
        if not token or approval.state is not ApprovalState.PENDING:
            return False
        if datetime.now(UTC) >= approval.expires_at:
            return False
        return hmac.compare_digest(self.token_for(approval), token)
