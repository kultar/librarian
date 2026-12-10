"""Command-line interface: `librarian serve | learn | call | doctor | registry ...`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Annotated, Any

import typer

from librarian.approvals import ApprovalError
from librarian.calls import Caller, CallRequest
from librarian.config import Settings
from librarian.doctor import examine
from librarian.drift import told
from librarian.executor import CredentialMissing, PolicyDenied
from librarian.registry.models import Access
from librarian.service import SOURCE_LABELS, Librarian, LibrarianError

# librarian is a server/CLI: keep Pydantic AI's interactive banner out of its output.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

app = typer.Typer(
    help="An A2A agent that learns APIs and serves them read-only.", no_args_is_help=True
)
registry_app = typer.Typer(help="Inspect and validate the registry.", no_args_is_help=True)
app.add_typer(registry_app, name="registry")
grants_app = typer.Typer(help="List and revoke write grants.", no_args_is_help=True)
app.add_typer(grants_app, name="grants")
approvals_app = typer.Typer(help="Inspect write approvals.", no_args_is_help=True)
app.add_typer(approvals_app, name="approvals")

ConfigOption = Annotated[
    Path | None, typer.Option("--config", "-c", help="YAML config file", exists=True)
]


def _settings(config: Path | None) -> Settings:
    return Settings.load(config)


@app.command()
def serve(
    config: ConfigOption = None,
    host: Annotated[str | None, typer.Option(help="Bind address")] = None,
    port: Annotated[int | None, typer.Option(help="Port")] = None,
    log_level: str = "info",
) -> None:
    """Run the A2A server."""
    import uvicorn

    from librarian.server import create_app, create_pages_app

    logging.basicConfig(level=log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    from librarian.telemetry import asgi_middleware, setup_telemetry

    settings = _settings(config)
    if settings.otel_enabled:
        setup_telemetry(settings.otel_service_name)
    librarian = Librarian(settings)
    separate = settings.pages_port is not None
    app_: Any = create_app(librarian, surface="a2a" if separate else "all")
    if settings.otel_enabled:
        app_ = asgi_middleware(app_)
    main = uvicorn.Config(
        app_, host=host or settings.host, port=port or settings.port, log_level=log_level
    )
    if not separate:
        uvicorn.Server(main).run()
        return
    pages = uvicorn.Config(
        create_pages_app(librarian),
        host=settings.pages_host,
        port=settings.pages_port or 8081,
        log_level=log_level,
        lifespan="off",
    )

    async def both() -> None:
        await asyncio.gather(uvicorn.Server(main).serve(), uvicorn.Server(pages).serve())

    asyncio.run(both())


@app.command()
def learn(
    api_id: Annotated[str, typer.Argument(help="Registry id for the API, e.g. 'jira'")],
    spec_url: Annotated[str | None, typer.Option(help="URL of the OpenAPI/Swagger spec")] = None,
    base_url: Annotated[
        str | None, typer.Option(help="API base URL (spec auto-discovered if no spec_url)")
    ] = None,
    docs_url: Annotated[
        str | None,
        typer.Option(
            help="Documentation page to learn from when there is no spec (needs base_url)"
        ),
    ] = None,
    name: Annotated[str | None, typer.Option(help="Display name")] = None,
    config: ConfigOption = None,
) -> None:
    """Learn an API (spec, docs, or model knowledge) and save a provisional entry."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()  # registry incl. learned APIs (database), durable state
        try:
            outcome = await librarian.onboard(
                api_id, spec_url=spec_url, base_url=base_url, docs_url=docs_url, name=name
            )
        finally:
            await librarian.aclose()
        typer.echo(
            f"Saved {_where(outcome.path)}: {len(outcome.entry.operations)} operations, "
            f"{outcome.read_operations} read, {outcome.needs_review} need review "
            f"(auth: {outcome.entry.auth.type}, "
            f"learned from {SOURCE_LABELS[outcome.entry.source.kind]})"
        )
        if outcome.entry.source.kind in ("docs", "inferred"):
            typer.echo(
                "Operations are unconfirmed until a real call succeeds; ones that keep "
                "failing are suspended."
            )
        if outcome.review:
            typer.echo("Approvers were asked to approve it (see the console).")

    _run(run())


@app.command()
def call(
    api: str,
    operation: str,
    arg: Annotated[
        list[str] | None, typer.Option("--arg", "-a", help="Argument as name=value (repeatable)")
    ] = None,
    pages: int = 1,
    select: Annotated[
        list[str] | None,
        typer.Option("--select", "-s", help="Keep only this dotted path (repeatable)"),
    ] = None,
    accept: Annotated[
        str | None,
        typer.Option(help="Ask the API for this media type in place of JSON"),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Run one read operation locally (same policy as the server)."""
    args: dict[str, str] = {}
    for item in arg or []:
        key, sep, value = item.partition("=")
        if not sep:
            raise typer.BadParameter(f"expected name=value, got {item!r}")
        args[key] = value

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()  # registry incl. learned APIs (database), durable state
        try:
            request = CallRequest(
                api=api,
                operation=operation,
                args=dict(args),
                max_pages=pages,
                select=select or [],
                accept=accept,
            )
            result = await librarian.executor.execute(request, Caller(agent="cli"))
        finally:
            await librarian.aclose()
        typer.echo(json.dumps(result.model_dump(mode="json"), indent=2, default=str))

    _run(run())


@app.command()
def ask(
    intent: Annotated[str, typer.Argument(help="Plain-language request")],
    model: Annotated[str | None, typer.Option(help="Override the configured model")] = None,
    config: ConfigOption = None,
) -> None:
    """Run the `fetch` skill locally: plan and run policy-checked reads with the LLM."""
    settings = _settings(config)
    if model is not None:
        settings = settings.model_copy(update={"model": model})

    async def run() -> None:
        librarian = Librarian(settings)
        await librarian.start()  # durable state: saved recipes, credentials, approvals
        try:
            outcome = await librarian.fetch(intent, Caller(agent="cli"))
        finally:
            await librarian.aclose()
        if outcome.recipe:
            typer.echo(f"(answered from saved recipe {outcome.recipe}, no model call)")
        typer.echo(outcome.answer.summary)
        if outcome.answer.unresolved:
            typer.echo(f"\nUnresolved: {outcome.answer.unresolved}")
        for result in outcome.results:
            p = result.provenance
            typer.echo(f"  - {p.api}.{p.operation} → HTTP {result.status_code} ({p.url})")

    _run(run())


@app.command()
def discover(api: str, config: ConfigOption = None) -> None:
    """Run an API's discovery reads (e.g. Jira custom field names) into its glossary."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()  # registry incl. learned APIs (database), durable state
        try:
            count = await librarian.discover(api)
        finally:
            await librarian.aclose()
        typer.echo(f"{api}: {count} glossary entries")

    _run(run())


github_app_cli = typer.Typer(
    help="Set up the GitHub App librarian writes its record with.", no_args_is_help=True
)
app.add_typer(github_app_cli, name="github-app")


@github_app_cli.command("create")
def github_app_create(
    repo: Annotated[str, typer.Option(help="Registry repository, owner/name")],
    key_file: Annotated[
        Path, typer.Option(help="Where to save the App's private key (owner-only file)")
    ] = Path(".librarian/github-app.pem"),
    name: Annotated[str | None, typer.Option(help="App name (default librarian-<owner>)")] = None,
    port: Annotated[int, typer.Option(help="Local port for the one-time browser callback")] = 8977,
    init_repo: Annotated[
        bool,
        typer.Option(
            "--init-repo",
            help="If the repo has no commits yet, make the first one (a README) as the App",
        ),
    ] = False,
    oauth_callback: Annotated[
        str | None,
        typer.Option(
            help="Also let the App sign people in to GitHub's API (per-person OAuth): "
            "librarian's callback URL, <public_url>/oauth/callback. Saves the client secret "
            "next to the key."
        ),
    ] = None,
) -> None:
    """Create a GitHub App for the record repository in one step (GitHub's manifest flow)."""
    import webbrowser

    import httpx

    from librarian.github_app import GitHubAppAuth, GitHubAppError, create_app
    from librarian.github_app import init_repo as first_commit

    async def run() -> None:
        async with httpx.AsyncClient(timeout=30) as client:
            try:
                created, installation = await create_app(
                    repo,
                    key_file,
                    name=name,
                    port=port,
                    callback_url=oauth_callback,
                    client=client,
                    echo=typer.echo,
                    on_ready=webbrowser.open,
                )
            except TimeoutError as exc:
                raise typer.BadParameter(
                    "timed out waiting for the browser step; run the command again and open "
                    "the local page it prints"
                ) from exc
            except GitHubAppError as exc:
                raise typer.BadParameter(str(exc)) from exc
            if init_repo:
                auth = GitHubAppAuth(
                    str(created.app_id),
                    key_file.read_text("utf-8"),
                    repo,
                    installation_id=installation,
                    client=client,
                )
                try:
                    made = await first_commit(auth)
                except GitHubAppError as exc:
                    raise typer.BadParameter(str(exc)) from exc
                typer.echo(
                    f"First commit (README.md) made in {repo} as the App."
                    if made
                    else f"{repo} already has commits; nothing to initialise."
                )
        if created.client_secret_file is not None:
            typer.echo(
                f"\nOAuth client for per-person sign-in: client id {created.client_id}; "
                f"client secret saved to {created.client_secret_file} (put it in the secret "
                "store, e.g. as github/oauth-client). In a verified registry entry:\n"
                "  auth:\n    type: oauth2_user\n"
                "    authorization_url: https://github.com/login/oauth/authorize\n"
                "    token_url: https://github.com/login/oauth/access_token\n"
                f"    client_id: {created.client_id}\n"
                "    client_secret_ref: github/oauth-client\n"
                "    scopes: []    # GitHub Apps use the App's permissions, not scopes\n"
            )
        typer.echo(
            "\nlibrarian config:\n"
            f"  publish:\n    type: github\n    repo: {repo}\n    github_app:\n"
            f'      app_id: "{created.app_id}"\n      installation_id: {installation}\n'
            f"      private_key_file: {key_file}\n"
            "\nHelm:\n"
            "  kubectl create secret generic librarian-github-app "
            f"--from-file=private-key.pem={key_file}\n"
            f'  githubApp: {{enabled: true, repo: {repo}, appId: "{created.app_id}", '
            f'installationId: "{installation}", secretName: librarian-github-app}}'
        )

    _run(run())


@github_app_cli.command("init-repo")
def github_app_init_repo(
    repo: Annotated[str, typer.Option(help="Registry repository, owner/name")],
    app_id: Annotated[str, typer.Option(help="The App's id")],
    key_file: Annotated[Path, typer.Option(help="The App's private key file", exists=True)],
) -> None:
    """Make the first commit (a README) in an empty record repository, as the App.

    Commits need a branch to exist. Creates `main`, so it works unless a ruleset restricts
    creating the default branch."""
    import httpx

    from librarian.github_app import GitHubAppAuth, GitHubAppError, init_repo

    async def run() -> None:
        async with httpx.AsyncClient(timeout=30) as client:
            auth = GitHubAppAuth(app_id, key_file.read_text("utf-8"), repo, client=client)
            try:
                made = await init_repo(auth)
            except GitHubAppError as exc:
                raise typer.BadParameter(str(exc)) from exc
        typer.echo(
            f"First commit (README.md) made in {repo} as the App."
            if made
            else f"{repo} already has commits; nothing to do."
        )

    _run(run())


@github_app_cli.command("check")
def github_app_check(
    repo: Annotated[str, typer.Option(help="Registry repository, owner/name")],
    app_id: Annotated[str, typer.Option(help="The App's id")],
    key_file: Annotated[Path, typer.Option(help="The App's private key file", exists=True)],
) -> None:
    """Check the App can mint a token and reach the record repository."""
    import httpx

    from librarian.github_app import GitHubAppAuth, GitHubAppError

    async def run() -> None:
        async with httpx.AsyncClient(timeout=30) as client:
            auth = GitHubAppAuth(app_id, key_file.read_text("utf-8"), repo, client=client)
            try:
                token = await auth.token()
            except GitHubAppError as exc:
                raise typer.BadParameter(str(exc)) from exc
            response = await client.get(
                f"https://api.github.com/repos/{repo}",
                headers={"Authorization": f"Bearer {token}"},
            )
        if response.status_code != 200:
            raise typer.BadParameter(
                f"token minted, but reading {repo} gave HTTP {response.status_code}"
            )
        typer.echo(f"OK: installation {auth.installation_id} can read and write {repo}")

    _run(run())


@app.command()
def doctor(
    redact: Annotated[
        bool,
        typer.Option(
            "--redact", help="Replace the credentials found in the database with a marker"
        ),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON")] = False,
    config: ConfigOption = None,
) -> None:
    """Look for credentials where they must never be, and for ones that cannot be used.

    Compares every credential in the secret store with every row of the database and
    every line of the audit file, in each form a credential can take there. A credential
    that is found was readable by whoever can read that table or file: replace it at the
    API, then run again with --redact to remove the copies from the database. Never
    prints a credential; exits 1 while anything is left to do."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            report = await examine(librarian, redact=redact)
        finally:
            await librarian.aclose()
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "secrets": report.secrets,
                        "rows": report.rows,
                        "listed": report.listed,
                        "findings": [
                            {
                                "kind": f.kind,
                                "secret": f.secret,
                                "where": f.where,
                                "redacted": f.redacted,
                            }
                            for f in report.findings
                        ],
                    },
                    indent=2,
                )
            )
        else:
            typer.echo(f"Compared {report.secrets} credentials with {report.rows} database rows.")
            if not report.listed:
                typer.echo(
                    "The secret store would not list its secrets, so only the ones the "
                    "registry and the configuration name were looked for."
                )
            words = {
                "stored": "is stored in",
                "unusable": "cannot be used:",
                "unreadable": "could not be read:",
            }
            for f in report.findings:
                done = "  [now redacted]" if f.redacted else ""
                typer.echo(f"  {f.secret} {words[f.kind]} {f.where}{done}")
            stored = [f for f in report.findings if f.kind == "stored"]
            if stored:
                typer.echo(
                    "A credential that was stored was readable by whoever can read that "
                    "table or file: replace it at the API."
                    + ("" if redact else " Then run again with --redact to remove the copies.")
                )
            if not report.findings:
                typer.echo("Nothing found.")
        if report.open:
            raise typer.Exit(code=1)

    _run(run())


recipes_app = typer.Typer(help="Saved plans replayed without the LLM.", no_args_is_help=True)
app.add_typer(recipes_app, name="recipes")


@recipes_app.command("list")
def recipes_list(config: ConfigOption = None) -> None:
    """Saved recipes, most used first."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            for r in sorted(librarian.recipes.values(), key=lambda r: -r.uses):
                steps = ", ".join(f"{s.api}.{s.operation}" for s in r.steps)
                typer.echo(f"{r.id}  uses={r.uses:<4} '{r.template}' -> {steps}")
        finally:
            await librarian.aclose()

    _run(run())


@recipes_app.command("delete")
def recipes_delete(recipe_id: str, config: ConfigOption = None) -> None:
    """Forget a recipe (the planner will be used again for such requests)."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            await librarian.delete_recipe(recipe_id)
        finally:
            await librarian.aclose()
        typer.echo(f"deleted {recipe_id}")

    _run(run())


@registry_app.command("recheck")
def registry_recheck(
    api_id: Annotated[str | None, typer.Argument(help="One API (default: all)")] = None,
    config: ConfigOption = None,
) -> None:
    """Re-read APIs' specs or docs now and report (and handle) any changes.

    A description is read again in full even where it has not changed, so an API learned
    by an earlier version gets what this one reads from it (what request bodies hold).
    """

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            ids = [api_id] if api_id else [e.id for e in librarian.registry.all()]
            for item in ids:
                report = await librarian.recheck(item, reread=True)
                typer.echo(
                    f"{report.api:<24} {report.status}"
                    + (f"  {report.detail}" if report.detail else "")
                )
                for line in told(report.changes):
                    typer.echo(f"    {line}")
                for action in report.actions:
                    typer.echo(f"    -> {action}")
                if report.review:
                    typer.echo("    an approver decides on the update (see the console)")
        finally:
            await librarian.aclose()

    _run(run())


@registry_app.command("clear")
def registry_clear(
    api_id: str,
    operation: str,
    config: ConfigOption = None,
) -> None:
    """Lift a suspension or warning on one operation after checking it by hand."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            entry = librarian.registry.get(api_id)
            op = entry.operation(operation) if entry is not None else None
            if entry is None or op is None:
                raise typer.BadParameter(f"unknown operation {api_id}.{operation}")
            if op.suspended:
                typer.echo(
                    "This suspension is in the registry entry itself; remove `suspended` "
                    "there (via review).",
                    err=True,
                )
            cleared = await librarian.observations.clear(entry, op)
        finally:
            await librarian.aclose()
        typer.echo("cleared" if cleared else "nothing to clear")

    _run(run())


@registry_app.command("list")
def registry_list(config: ConfigOption = None) -> None:
    """List registered APIs, including those learned on demand."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            for entry in librarian.registry.all():
                reads = sum(1 for op in entry.operations if op.access is Access.READ)
                typer.echo(
                    f"{entry.id:<24} {entry.status.value:<12} {reads:>4} reads  {entry.base_url}"
                )
            for name, error in librarian.registry.errors.items():
                typer.echo(f"INVALID {name}: {error}", err=True)
        finally:
            await librarian.aclose()

    _run(run())


@registry_app.command("validate")
def registry_validate(config: ConfigOption = None) -> None:
    """Validate every registry file; exits non-zero on errors (use in CI). Files only:
    APIs learned on demand are in the database."""
    librarian = Librarian(_settings(config))
    librarian.load()
    errors = librarian.registry.errors
    for name, error in errors.items():
        typer.echo(f"{name}: {error}", err=True)
    typer.echo(f"{len(librarian.registry.all())} valid, {len(errors)} invalid")
    raise typer.Exit(code=1 if errors else 0)


@registry_app.command("restore")
def registry_restore(
    replace: Annotated[
        bool,
        typer.Option(
            "--replace", help="Also overwrite APIs the database already has with the record's"
        ),
    ] = False,
    by: Annotated[str, typer.Option(help="Who is restoring (for the audit log)")] = "cli",
    config: ConfigOption = None,
) -> None:
    """Bring the entries in the external record (the repository under `publish`) into
    the database: after losing the database, or when moving to a new one.

    This is the only time the record is read. APIs the database already has are left
    alone unless --replace."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            report = await librarian.restore_from_record(by, replace=replace)
        finally:
            await librarian.aclose()
        for api_id in report["restored"]:
            typer.echo(f"restored {api_id}")
        for api_id in report["kept"]:
            typer.echo(f"kept     {api_id} (already in the database)")
        for name, error in report["unreadable"].items():
            typer.echo(f"UNREADABLE {name}: {error}", err=True)
        typer.echo(
            f"{len(report['restored'])} restored, {len(report['kept'])} kept, "
            f"{len(report['unreadable'])} unreadable"
        )

    _run(run())


def _where(path: Path) -> str:
    text = str(path)
    if text.startswith("db:"):
        return f"{text.rsplit('/', 1)[-1]} (in the database)"
    return text


def _run(coro: object) -> None:
    try:
        asyncio.run(coro)  # type: ignore[arg-type]
    except (LibrarianError, PolicyDenied, CredentialMissing, ApprovalError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@grants_app.command("list")
def grants_list(
    all_: Annotated[bool, typer.Option("--all", help="Include expired/revoked grants")] = False,
    config: ConfigOption = None,
) -> None:
    """Standing write permissions (from approvals and from config)."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            for g in librarian.approvals.grants(include_inactive=all_):
                limits = []
                if g.max_uses is not None:
                    limits.append(f"{g.uses}/{g.max_uses} uses")
                if g.max_uses_per_day is not None:
                    limits.append(f"{g.uses_today}/{g.max_uses_per_day} today")
                if g.expires_at is not None:
                    limits.append(f"until {g.expires_at:%Y-%m-%d %H:%M}")
                state = "revoked" if g.revoked else "active"
                held = "; ".join(
                    f"{name} in {', '.join(where)}" for name, _, where in g.keeps() if where
                )
                typer.echo(
                    f"{g.id}  {state:<8} {g.agent} → {g.scope} "
                    f"pinned={g.pinned_args or '{}'}{f' [{held}]' if held else ''} "
                    f"({', '.join(limits) or 'no limits'}; by {g.created_by}, {g.source})"
                )
        finally:
            await librarian.aclose()

    _run(run())


@grants_app.command("revoke")
def grants_revoke(
    grant_id: str,
    by: Annotated[str, typer.Option(help="Who is revoking (for the audit log)")] = "cli",
    config: ConfigOption = None,
) -> None:
    """Revoke a grant at once (the kill switch for an agent's unattended writes)."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            grant = await librarian.approvals.revoke_grant(grant_id, by)
        finally:
            await librarian.aclose()
        note = (
            " (it stays revoked while the config declares it unchanged; to be rid of it, "
            "remove it there)"
            if (grant.source == "config")
            else ""
        )
        typer.echo(f"revoked {grant.id}: {grant.agent} → {grant.scope}{note}")

    _run(run())


@approvals_app.command("list")
def approvals_list(config: ConfigOption = None) -> None:
    """Pending write approvals."""

    async def run() -> None:
        librarian = Librarian(_settings(config))
        await librarian.start()
        try:
            for a in librarian.approvals.pending():
                what = f"{a.api}.{a.operation} args={a.request.args}"
                if a.steps:
                    names = ", ".join(step.operation for step in a.steps)
                    what = f"{a.api}: plan of {len(a.steps)} writes ({names})"
                typer.echo(
                    f"{a.id}  {a.agent} → {what} "
                    f"for={a.principal or '-'} expires {a.expires_at:%Y-%m-%d %H:%M}"
                )
                typer.echo(f"    {librarian.approvals.link(a)}")
        finally:
            await librarian.aclose()

    _run(run())
