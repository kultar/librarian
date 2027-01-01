<p align="center"><a href="https://librarian-agent.com/"><picture>
<source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/banner-dark.svg">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/banner.svg" alt="librarian: one agent that learns APIs on demand and keeps the keys" width="760">
</picture></a></p>

**An A2A agent that learns APIs on demand and gives other agents safe, audited access to them: reads freely within policy, writes only with human approval.**

Agents shouldn't each carry their own Jira token, GitHub token and API client. With librarian,
agents ask one specialist, over [A2A](https://a2a-protocol.org), for the data they need. The
librarian learns the API the first time it is needed (from its OpenAPI spec, or from its
documentation when there is no spec), asks a human for a
credential (once, out of band), and from then on serves every agent, without ever handing the
credential out.

<p align="center"><a href="https://librarian-agent.com/#run"><picture>
<source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/demo/kagent-change-dark.gif">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/demo/kagent-change.gif" alt="An agent on kagent with no credentials asks librarian for a change; a person approves it on librarian's page; the agent reports it done" width="760">
</picture></a></p>

<p align="center"><em>A real run: an agent on <a href="examples/kagent">kagent</a> that holds no credentials asks for a change, a person approves it on librarian's page, and the agent is told it is done. <a href="https://librarian-agent.com/#run">The full minute</a> also shows librarian learning an API on the spot.</em></p>

```
 your agents ──A2A / MCP──► librarian ──(policy engine)──► Jira, GitHub, internal APIs, ...
                               │
                               ├── registry (its database): what each API is, and what people decided
                               ├── secret store: credentials (agents only ever see references)
                               ├── the record (GitHub, optional): a commit for every decision
                               └── planner (Pydantic AI, optional) ──► any model / LiteLLM
```

> Status: **alpha (v0.30)**. Expect breaking changes. Website: [librarian-agent.com](https://librarian-agent.com/).

<!-- mcp-name: io.github.kultar/librarian -->

## Why

- **One choke point.** Every call from every agent goes through one deterministic policy engine and
  lands in one audit log.
- **Credentials never travel through agents.** Secrets enter via a one-time secure page, straight
  into the secret store. Agents, messages, logs and the LLM only see references like `jira/readonly`.
  If an API sends the key back in its answer, librarian removes it first.
- **Learn once, reuse everywhere.** The first agent that needs an API triggers onboarding; every
  agent after that benefits.
- **The LLM proposes, code decides.** The optional planner can suggest any call, but only the rule
  engine (no LLM) can approve it. No prompt can talk its way into a write.
- **Decisions are made in one place.** What agents may do is decided by signed-in approvers on
  librarian's own pages and stored in its database, in effect at once. GitHub receives a commit
  for every decision and is never asked.
- **Agents can run without any key.** On [Agent Substrate and kagent](docs/integrations.md#agent-substrate-and-kagent)
  an agent's sandbox holds no credentials, not even one for librarian: the platform's gateway
  signs each call, and librarian knows which agent is calling.
- **Access is held three ways, and none of them by an agent.** A shared read-only key an
  approver adds once; a separate write credential, used only after a person approves the write;
  or, for APIs where what you see depends on who you are, each person's own OAuth sign-in,
  done once in their browser and used only for their requests (see
  [Acting as the person](#acting-as-the-person-per-person-oauth)).
- **Where the API allows it, no long-lived key is sent at all.** librarian makes what a call
  goes out with: an OAuth token that expires by itself, a GitHub App token for the one
  repository the call names (read-only for a read), or an AWS signature that fits one request
  (see [Credentials made for each call](#credentials-made-for-each-call)).

### What your agents save

- **Seven tools instead of hundreds.** An agent with direct access to an API carries that API's
  tool definitions in its context on every request (GitHub's spec has 1,242 operations). Through
  librarian an agent sees seven tools and asks `capabilities` for the handful it needs.
- **Learning is paid once.** Reading an API's documentation, searching for it and extracting its
  operations is the expensive model work. It runs once per API, with a model of your choice
  (`learning.model`), then serves every agent.
- **Most calls use no model at all.** `execute` with a known operation is plain code: policy
  check, HTTP call, provenance. Plain-language `fetch` costs one planner call, and a successful
  plan is saved as a recipe and replayed without the model next time.
- **Smaller answers.** Field selection and a response-size cap return the fields an agent asked
  for, not a whole payload into its context; pagination is handled on librarian's side.
- **Operations exist once.** Credentials, rotation, retries, change detection and the audit
  trail live in one place instead of in every agent.

What it does not shrink is an agent's own reasoning: librarian removes the overhead around the
call, not the thinking before and after it. The audit log records every call with its byte count
and whether a model was involved, so a week of real traffic shows the split.

## Get started

| I want to... | Go to |
|---|---|
| Try it on my laptop (10 minutes, Docker) | [docs/getting-started.md](docs/getting-started.md) |
| Try it with kagent (10 minutes, a kind cluster or your own) | [examples/kagent](examples/kagent) |
| Try it behind agentgateway (5 minutes, Docker) | [examples/agentgateway](examples/agentgateway) |
| Run it for my team (Kubernetes, step by step) | [docs/deploy.md](docs/deploy.md) (no internet exposure needed: [network](docs/deploy.md#network-what-must-reach-what)) |
| Connect agents (LiteLLM, agentgateway, kagent and Agent Substrate, MCP clients, A2A) | [docs/integrations.md](docs/integrations.md) |
| Fix something | [docs/troubleshooting.md](docs/troubleshooting.md) |

```bash
pip install librarian-a2a                  # the CLI and import are `librarian`
uvx librarian-a2a serve                    # or run it without installing (same CLI)
docker pull ghcr.io/kultar/librarian:0.30.0
```

### What happens on a request

1. An agent asks for data from an API librarian doesn't know yet.
2. librarian learns it: from its OpenAPI spec, else its documentation (found by itself if
   needed), else the model's knowledge. The API is usable for reads at once, and approvers are
   asked to review it: approving makes it verified, there and then.
3. If the API needs a key, the agent's task waits and approvers get a Slack card. Someone follows
   the link, signs in and adds the key (it goes straight to your secret store), and the task
   carries on by itself. If the API needs the *person's own* sign-in (OAuth), the person
   behind the agent gets the link instead, signs in to the provider once, and every later
   request for them carries their own token.
4. Writes wait for a person's approval every time, unless a grant covers them (an approver
   allowed that agent some writes of that API, for a time) or an approver chose automatic
   approval for that operation (capped per day). A DELETE is always approved by a person.
   A write nobody has enabled yet is not refused silently: approvers are asked to enable it,
   from Slack or the console, and their decision is in effect at once.

Nothing is set up per API in advance: the registry fills itself as agents need things.

**Where decisions live.** librarian's database is the source of truth: every API it knows and
every decision a person made about it (approved, writes enabled, blocked) is saved there and is
in effect on every replica the moment it is made. So that this also lives somewhere outside the
database, librarian can write each approved entry and each later decision to a GitHub
repository, one commit per decision, saying who decided ([the record](#the-registry)).
GitHub is written to, never asked: nothing merged or edited there changes what agents may do.

## Skills (A2A)

| Skill | What it does | LLM? |
|---|---|---|
| `execute` | Run one read operation: `{"skill":"execute","api":"jira","operation":"getIssue","args":{"issueIdOrKey":"ABC-1"}}`. Optional `select` (dotted paths, e.g. `["fields.summary"]`), `max_pages`, and `accept` (one media type to ask the API for in place of JSON: `"application/vnd.github.raw"` gives a file from GitHub as text). Of an answer that is text, `lines` (`[first, last]`) gives those lines and `find` the lines that contain a text ([more](#big-apis)) | No |
| `capabilities` | List APIs and read operations, each with the arguments it takes (`args`; `team?` may be left out): `{"skill":"capabilities","query":"issues"}`, with `"api":"jira"` that API alone, and with `"api"` and `"operation"` that operation in full, with what its body holds. An agent that may ask for writes on an API also gets its `write_operations`, each with whether writes through it are `enabled`. An answer too large for an agent's context is shortened and says how to see the rest ([more](#big-apis)) | No |
| `onboard` | Learn an API: `{"skill":"onboard","api":"jira","spec_url":"https://..."}`, `"base_url"` to auto-discover, or `"docs_url"` + `"base_url"` when there is no spec | No |
| `write` | Change data, with human approval or a grant: `{"skill":"write","api":"jira","operation":"addComment","args":{...},"body":{...},"reason":"why"}`. Optional `idempotency_key`: a repeat returns the first result instead of running again. The answer says how it ran (approved by whom, under which grant, or automatically) | No |
| `plan` | Several writes on one API, approved as one and made in order: `{"skill":"plan","api":"github","reason":"why","steps":[{"id":"blob","operation":"...","args":{...},"body":{...}}, ...]}`. A later step takes a value an earlier one returned with `{"$from":"blob.sha"}`. Where a grant covers each of its writes, nobody is asked ([more](#several-writes-as-one-plan)) | No |
| `fetch` | Plain language: *"open bugs assigned to the payments team"* (only when a model is configured) | Yes |

The same skills are available as **MCP tools** at `/mcp` (Streamable HTTP, same caller keys):
`capabilities`, `execute`, `fetch`, `write`, `write_plan`, `write_status`, `enable_status`,
`onboard`. MCP calls do not wait on a human unless the agent asks: writes and plans return
`pending_approval` and librarian finishes them once approved (`write_status` reports where a
write stands and, once run, its result dated as of execution; for a plan, every step),
`executed` straight away where a grant or automatic approval covers them, or
`write_not_enabled` when nobody has enabled that operation yet (approvers are asked;
`enable_status` says where the request stands). An agent that wants the outcome within its
turn asks `write_status` with `wait_seconds`: it answers as soon as the write has ended, or
after that time (at most `mcp_max_wait_seconds`, 50) with where it stands. librarian
works behind the **LiteLLM** and **agentgateway** gateways as both an MCP server and an A2A
agent, and as the tool server of **kagent** agents: see
[In the stack you already run](#in-the-stack-you-already-run).

Results are A2A artifacts with the data plus **provenance**: which API and operation, the URL
(secrets redacted), when, for which calling agent and principal, and which credential reference.

When a credential is missing, the task enters A2A's `TASK_STATE_AUTH_REQUIRED`, approvers are
notified (Slack by default), and the task **resumes on its own** once someone adds the key. The
caller polls or subscribes to the task as usual.

## Configuration

Settings come from a YAML file (`--config`) and/or `LIBRARIAN_*` environment variables (env wins;
nested keys use `__`, e.g. `LIBRARIAN_NOTIFIER__SLACK__BOT_TOKEN`). Every setting is listed
under [Settings](#settings); [`examples/librarian.yaml`](examples/librarian.yaml) is a
commented example.

**Models / LiteLLM.** `fetch` needs a model. Use any Pydantic AI model string
(`model: anthropic:claude-sonnet-5-5`, with the provider's usual API-key env var), or point at any
OpenAI-compatible gateway such as LiteLLM:

```yaml
model: claude-sonnet-5-5            # the model name your gateway serves
model_base_url: http://litellm:4000/v1
model_api_key: sk-litellm-...       # or LIBRARIAN_MODEL_API_KEY
```

**Secrets.** Choose a backend with `secrets_backend`:

- `file` (default): one `0600` file per secret, good locally or on a mounted volume.
- `aws`: AWS Secrets Manager (`uv sync --extra aws`). `jira/readonly` maps to the secret
  `<prefix>jira/readonly`; append `#key` to read one key of a JSON secret
  (`service/jira#api_token`). Values are cached briefly (`aws_secrets.cache_seconds`).

Environment variables are always checked last (`jira/readonly` → `LIBRARIAN_SECRET_JIRA_READONLY`).
Internal secrets (caller keys, the link-signing key) live under the reserved `librarian/` prefix.

**Internal APIs.** URLs that agents supply (onboarding) and the entries learned from them may
only reach public addresses, so no agent can point librarian at your network. List the internal
domains agents may learn on demand:

```yaml
internal_hosts: ["*.internal.example.com", "jira.corp"]   # or LIBRARIAN_INTERNAL_HOSTS='["*.internal.example.com"]'
```

A matching host may resolve to private addresses (never loopback or link-local, i.e. cloud
metadata), with the same DNS pinning as public hosts; everything else stays public-only. The
review page and the audit log say when an API was learned under one of these patterns.
`allow_private_networks: true` allows everything and is for a laptop.

**State.** The registry (every API and the decisions made about it), credential requests,
approvals and A2A tasks are stored in SQLite by default (`.librarian/librarian.db`), so they
survive restarts. For several replicas use
Postgres (`database_url: postgresql+asyncpg://...`, the `postgres` extra; in the image) and
`secrets_backend: aws`: then every replica shares everything, an API learned through one is usable
through the others at once, and pods need no volume. Set `replicas` (the Helm chart does) and
librarian refuses to start with per-replica state. Rate limits are counted in the database
too, so every replica enforces the same limit together. So are a grant's uses and the day's
automatic writes. A grant is read from the database whenever a write asks for one: made or
revoked through one replica, it holds on all of them from their next write.

**Writes and plain-language requests.** `fetch_timeout_seconds` (100) stops a plain-language
request and returns what it has, marked partial, before the caller's own timeout;
`max_calls_per_fetch` (8) caps its API calls.

**Caller authentication.** List agents and the secret holding each one's key:

```yaml
callers:
  - agent: release-notes-agent
    key_ref: librarian/callers/release-notes-agent   # internal secrets live under librarian/
    apis: ["jira", "github-*"]                       # glob patterns; default ["*"]
    can_onboard: false                               # may this agent teach new APIs?
```

An agent only sees and uses the APIs its patterns allow, in `capabilities`, `execute` and `fetch`.

With no callers configured the server is open: fine on a laptop, never in a shared deployment.

Agents running on [Agent Substrate](https://github.com/agent-substrate/substrate) or kagent need
no key at all. Their sandboxes hold no credentials; the platform's egress gateway puts a signed
token naming the agent into each request, librarian verifies it against the cluster's issuer,
and a rule says what that agent may do:

```yaml
substrate:
  issuer: https://idp.ate-system.svc
  kagent_url: http://kagent-controller.kagent.svc:8083
  rules:
    - match: {namespace: payments}
      write_apis: [github]
      owner: payments-leads@example.com
    - match: {}                           # every other agent: reads and learning
```

See [integrations](docs/integrations.md#agent-substrate-and-kagent); the Helm chart sets it up
with `substrate.enabled`.

## In the stack you already run

librarian is one more server behind whatever already carries your agents' traffic. Nothing
in that stack changes to try it, and what you add is small. For each way agents reach it
there is something to run, and the last column says how it is tested: by what, and how often.

| Your agents run on | What you add | Try it | How it is tested |
|---|---|---|---|
| **[Any MCP client](docs/integrations.md#any-mcp-client)** (Claude Code, an IDE, your own harness) | One MCP server: librarian's address and the agent's key | [Getting started](docs/getting-started.md#5-connect-a-real-agent), on your laptop | With every commit, by the official MCP SDK's client over HTTP |
| **[Any A2A client](docs/integrations.md#any-a2a-client)** | The address of librarian's agent card and the agent's key | [`examples/client`](examples/client/ask_librarian.py) | With every commit, by the official A2A SDK's client |
| **[LiteLLM](docs/integrations.md#litellm-agent-gateway)** | An `mcp_servers` entry, an agent entry, or both; the gateway holds one key for librarian. LiteLLM can be librarian's own model gateway too | [The weekly run's stack](tests/integration/litellm); as a model gateway, [`examples/compose`](examples/compose) | Every week against a real LiteLLM (`tests/integration/litellm`), and in a real deployment |
| **[agentgateway](docs/integrations.md#agentgateway)** | Two routes. Each agent's own key passes through, or the gateway signs people in and librarian checks the same token itself. On Kubernetes the Helm chart attaches librarian to your Gateway (`agentgateway.enabled`) | [`examples/agentgateway`](examples/agentgateway): five minutes with Docker | Every week against agentgateway v1.7.0 (`tests/integration/agentgateway`); the chart option by hand on kind |
| **[kagent and Agent Substrate](docs/integrations.md#agent-substrate-and-kagent)** | `substrate.enabled` and a rule per Agent in librarian's chart, which registers librarian as a `RemoteMCPServer`; one `tools` entry in the Agent. Agents hold no key at all (above). Plans, a subset of the tools per agent, kagent's own approval in front of librarian's | [`examples/kagent`](examples/kagent): ten minutes on kind | By hand, not on a schedule: [the ten-minute path](examples/kagent) on 2026-11-17 with kagent 1.0.1 and Agent Substrate 1.0.0 on kind, and [a longer run](tests/integration/substrate) before it. With every commit: the token checks and the rules, against a stand-in. [What is and is not tested](docs/integrations.md#how-this-is-tested) |

Three things keep it well-behaved behind any of them:

- **An answer never breaks on the way.** Gateways and MCP clients stop at a megabyte or two
  and say only that a message could not be sent. A tool result that large is never sent: the
  agent gets the answer's outline and asks for less, or reads a large text a part at a time
  (`mcp_max_result_bytes`, under [Big APIs](#big-apis)).
- **The first answer fits in an agent's context.** `capabilities` is what an agent asks
  first, and agent clients warn about a tool result of tens of thousands of tokens, put it
  aside in a file, or refuse it. Its answer stays under `capabilities_max_bytes` however many
  APIs there are, and says how to see what it left out ([Big APIs](#big-apis)).
- **An agent can wait for a person.** Where nothing can wake an agent when an approval
  arrives (a kagent session, a chat turn), it asks `write_status` with `wait_seconds` and has
  the outcome in the same turn (`mcp_max_wait_seconds`).

Two things help an agent find librarian and use it well:

- **A skill.** [`skills/librarian`](skills/librarian/SKILL.md) is an Agent Skill: one
  `SKILL.md` that tells an agent how to read through librarian, how to ask for a change and
  wait for the person, and what to do with each answer (`too_large`, `pending_approval`,
  `write_not_enabled`, a refusal). It is in librarian's image as well, which is where a
  kagent Agent takes it from, by digest ([integrations](docs/integrations.md#the-skill)); any
  harness that reads Agent Skills can use the folder.
- **The MCP Registry.** librarian is listed in the
  [MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.kultar/librarian`,
  from [`server.json`](server.json), with every release: the PyPI package
  (`uvx librarian-a2a serve`) and the image, each serving MCP at `http://127.0.0.1:8080/mcp`.

Through kagent librarian knows the agent, not the person behind it (kagent sends an MCP server
one or the other). A rule's `owner` approves that agent's writes; APIs that use each person's
own sign-in, and "only the requester may approve", need a person and do not work there yet.
What kagent can add is the signed-in user's name in a header nothing signs. With
`substrate.claimed_user_header: X-User-Id` librarian shows it to the approver and records it,
worded as what it is ("the agent's platform names kim@example.com: nothing signs that"), and
uses it for nothing else.

## Observability

Set `otel_enabled: true` (install the `otel` extra; the Docker image has it) and the standard
`OTEL_EXPORTER_OTLP_ENDPOINT`. You get:

- **Traces**: `librarian.skill` and `librarian.call` spans (plus the A2A SDK's and Pydantic AI's
  model-call spans). A calling agent's `traceparent` is honoured, so its trace continues through
  the librarian. Trace headers are **never** forwarded to third-party APIs.
- **Metrics**: `librarian.api.calls` (by API, operation, caller, status class),
  `librarian.api.call.duration`, `librarian.policy.denials`, `librarian.credential.requests`.

The JSONL audit log is separate and always on. Besides every call, write and decision it
records what an agent did not get: `denied`, with the reason, and `too_large`, an answer
that was read and was too large to hand over, with its sizes and the address asked for.

## Big APIs

- **Operation search.** Requests are matched to operations with BM25 ranking over operation ids
  (split into words: `getIssueWatchers` -> issue, watch), tags, paths and summaries. On Jira's
  620-operation API, "who is watching an issue" finds `getIssueWatchers` first.
- **What `capabilities` lists.** With a `query`: the ten APIs that fit it best, and of each
  the 20 best-matching reads (and the 20 best-matching writes, where the agent may ask for
  writes). Without one: every API the agent may use, with the first 50 of each. With `api`:
  that API alone. Each operation comes with the arguments it takes, and
  `total_read_operations` and `total_write_operations` say how many there are. On GitHub's
  API, an answer to a query is about 3 KB for an agent that only reads and 7 to 8 KB for one
  that may also ask for writes.
- **What a request body holds.** An agent that is told only that an operation takes a body
  has to guess what goes in it: from what it knows of a public API, from nothing for an
  internal one. librarian reads it from the API's description and tells it. Where
  operations are listed, each names the first fields of its body: `"body": ["head", "base",
  "title?", "labels?", "author.name?"]` (`?`: may be left out; a dot: a field inside
  another), with `body_more` when there are more than ten. It does so always when asked
  about one API (`api`), and among several APIs where the whole answer has room for it: a
  few small APIs are told with it, and among large ones an operation says `body: true`
  there. Asked about one operation
  (`api` and `operation`), it gets all of it: every argument with its type and description,
  and every field of the body with its type (`list of string` for a list), the values it
  takes and what it is for (up to 40 fields, three levels deep). A field is named by the
  keys that lead to it, as an agent writes them: where `items` is a `list of object`,
  `items.price` is the price of each item. Nothing is checked against this: the API accepts or refuses
  a body, and descriptions leave fields out. `body: true` says only that the operation takes
  a body: in a list because the names had no room there, and asked about the one operation
  because its description does not say what is in it. Three limits to know:
  - It is read from OpenAPI and Swagger descriptions, not from documentation pages or a
    model's knowledge, and you can write it into an entry by hand
    ([the format](docs/registry.md)).
  - An API learned before 0.23 gets it when its description next changes, or at once when a
    person asks: *Re-check now* on the console's API page, or `librarian registry recheck
    <api>`. For an approved API that is an update an approver takes, like any other; it
    touches nothing else about the operations.
  - A body is sent the way the description says the API takes it: as JSON, or as a form
    (`application/x-www-form-urlencoded`: Stripe's API, for every operation). The agent gives
    an object either way. In a form, a field inside another goes in brackets
    (`metadata[order]=6735`) and a list is written as that API's description writes lists
    (`tag=a&tag=b`, `tag[0]=a&tag[1]=b` or `tag=a,b`). The answer says `"sent_as": "form"`, and
    the approval page shows the fields as they go over the wire. A multipart body (a file
    upload) is not something librarian sends: the answer says so.
- **An answer that fits in an agent's context.** `capabilities` is the first thing an agent
  asks, and all of it goes into the agent's context. The answer stays under
  `capabilities_max_bytes` (16,000 bytes of JSON: over MCP up to about 28,000 characters of
  text, some 9,000 tokens for a Claude model). When it would be larger, the lists of
  operations are cut, to the same length for every API, and a `note` in the answer says what
  was left out and how to see it: `capabilities` with `api` for one API, and with a query
  for the operations that fit. Every API is still there with how many operations it has.
  With a query, the API that fits it best keeps its matches and the others are cut. Past a
  few dozen APIs not all of them fit even without operations: the first ones are listed and
  `more_apis` has the ids of the others. `capabilities_max_bytes: 0` lifts the limit (over
  MCP, `mcp_max_result_bytes` still holds: the lists are cut to that).

  Measured on five large APIs (GitHub, Stripe, Jira, PagerDuty and DigitalOcean: 3,911
  operations) for an agent that may ask for writes and gives no query: the answer was
  120,000 characters of text over MCP (39,000 tokens) and is 26,000 (8,500), with ten reads
  and ten writes for each API. Claude Code, for one, warns about a tool result of more than
  10,000 tokens and puts text of more than 50,000 characters into a file instead of the
  context.
- **Answers an agent can take.** `select` keeps only the fields an agent names
  (`["issues.key", "issues.fields.summary"]`). Over MCP, an answer that would make a tool
  result of more than `mcp_max_result_bytes` (1 MB as sent, about 480 KB of data) is not
  handed over at all: megabytes are no use to a model, and MCP clients and gateways on the
  way refuse them with errors that say nothing. The agent gets `too_large` with an
  **outline** instead (the fields, how many items a list has), and asks again with `select`.
  Where most of the answer is one text inside it (a file that the API holds encoded in one
  field), the answer names that field.
- **A text too large to hand over.** One file of 700 KB is an answer `select` cannot make
  smaller: a text has no fields. It has lines, and `execute` takes two arguments for an
  answer that is text (what `accept` asked for, usually). `"lines": [400, 800]` gives those
  lines, counted from 1, and `"lines": [400]` as many as one part holds from there.
  `"find": "refund"` gives the lines that contain that text (letters in either case), each
  led by its number as `grep -n` writes them, among `lines` where both are given. The answer
  then has `part`: which lines these are, how many lines and bytes the text has, its
  SHA-256 (the same in every part of one version of the file), where to go on
  (`next_line`), and in words what the agent has to know (`note`: fewer lines than asked
  for, a line that was cut). A part holds about 50 KB, some twelve thousand tokens, and
  less where `mcp_max_result_bytes` is set low: it is sized so that it fits a tool result
  whatever the text is made of, so an agent that goes on always gets a part and never
  `too_large` again. Of a line longer than 2,000 characters the beginning is handed over
  and its length is said. One call lists at most 200 matching lines. Every part is a call
  to the API and is checked and recorded as one; librarian reads up to
  `max_response_bytes` of an answer, so that is the most text that can be read this way.
  `too_large` for a text says all of this to the agent in place of the advice about
  fields: how large the text is, `lines`, `find`. And where the agent has a shell, the
  answer holds what gets the whole text into a file (`download`): a command that sends
  the request to [`/v1/raw`](#files-for-code-beside-an-agent) with `wget` (`command`),
  the same with `curl` (`or_with_curl`), and the request itself, for the skill's
  `download.sh`. The
  commands need nothing but a shell: told only what to send where, an agent on kagent
  without the script went to the API's own address, and then read the text through its
  tools a part at a time. The address in them is the one the agent's own
  tool call came to, as the agent's side wrote it: the one name known to work from where
  the agent is. A sandbox on kagent with Agent Substrate is let through to the exact name
  and port its tools are set up with and to nothing else: the same name without the port,
  and the Service's short name that the chart writes as `a2a_url`, are both answered 403
  there. Two things can change the name on the way. A gateway in front that calls
  librarian by another name says the one it was called by in `X-Forwarded-Host` (and
  `X-Forwarded-Proto`, `X-Forwarded-Port`), and those are used. One that passes the name
  on without its port (Agent Substrate's does) leaves the port to be found: where
  `a2a_url` names the same Service, by its short or its full name, the port and the
  scheme are taken from it. Where the sandbox has `LIBRARIAN_URL` in its environment, the
  commands use that instead, and `LIBRARIAN_KEY` where agents have keys.
  A request for several pages gets no such command: a raw download is one answer.
  What an API refused a call with is never cut to lines, so that a refusal is read as what
  it is; when it is too large itself, the agent gets how it begins (`begins`) with the
  API's status. Over A2A, `lines` and `find` work the same; an A2A answer has no such limit.
- **On record.** An answer that was read and not handed over is in the audit trail as an
  event of its own, `too_large`: the agent, the operation, the size as sent, the limit,
  whether it was a text, and the address that was asked for (with no credential in it).
  The console's Activity page shows it as *Answer too large*. The read itself is recorded
  as the read it was, with the API's status.
- **An answer in another form than JSON.** GitHub answers a file as JSON with the content
  base64-encoded, which a model cannot read, and as plain text when asked for it. `execute`
  takes `accept` for that: one media type, sent as the request's `Accept` header in place of
  `application/json` (`"accept": "application/vnd.github.raw"` for a file's text,
  `application/vnd.github.diff` for a pull request as a diff). The answer is then that text;
  one that says it is JSON is read as JSON as always. The media type belongs to the call and
  not to the registry entry, so an entry rewritten from a newer description of the API does
  not lose it. Only a media type gets into the header (a list of types, a line break or
  anything else is refused before the call), it is in the audit record of the call, and an
  answer in a form the caller chose is not held against the operation when librarian
  [watches for changes](#apis-without-a-spec-and-apis-that-change). Reads only: writes,
  plans and `fetch` ask for JSON.
- **Glossary.** Registry entries can declare `discovery` reads that teach instance-specific
  names, e.g. Jira's `/field` maps `customfield_10020` to "Sprint". They run after a credential
  is approved (or `librarian discover <api>`), and the planner sees the relevant entries.
- **Recipes.** A successful plain-language request is saved as a template: "Is PAY-1 open?"
  becomes `Is {p0} open`, and "Is PAY-7 open?" later replays the same calls **without the LLM**
  (still policy-checked, with the caller's permissions). Requests whose later calls use values
  from earlier results are never saved. `librarian recipes list|delete`; `recipes_enabled: false`
  turns it off.

## APIs without a spec, and APIs that change

**Learning without a spec** (needs `model`; set `learning.model` to use a stronger model for
learning only, since that happens once per API while `fetch` runs on every request;
`fallback_model` is tried once when a model fails or declines a request). librarian learns
from, in order of preference:

1. **An OpenAPI spec**: given, found at a well-known path, or linked from the docs.
2. **Documentation pages**: the model reads the page and related pages on the same site and
   lists the operations, each with a verbatim quote. librarian checks every quote against the
   fetched page and drops operations it can't find there. With only a `base_url`, librarian
   **finds the docs itself**: the usual places first (`/llms.txt`, `/docs`, `docs.<domain>`,
   links on the homepage, one click further), then a **web search** if configured.
3. **The model's own knowledge** (nothing found): reads only, for well-known APIs.

Search results are untrusted (anyone can publish "Acme API docs"), so sources are ranked:
the API's own domain first, then well-known docs hosts (GitHub, ReadMe, GitBook, ...);
other sites are skipped unless `learning.search.allow_third_party: true`. The entry's notes
(shown on the review page) say how the docs were found and how far they are trusted.

```yaml
learning:
  search:
    provider: model        # off | model | searxng | brave
    # url: https://searx.internal          (searxng)
    # api_key: via LIBRARIAN_LEARNING__SEARCH__API_KEY   (brave)
```

`provider: model` uses the model's own web search. Through a gateway such as LiteLLM that
needs the Anthropic API format (`model_api: anthropic`); with the OpenAI formats the search is
refused or silently dropped by the gateway, and librarian reports that instead of guessing.

**Specs that declare no authentication** are common even for APIs that need a key (GitHub's
does). librarian then asks the model what the API really uses and writes it into the entry,
for approval. Approvers never edit YAML: the review is approve or deny, and anything that needs
a person's choice (the authentication, when the model can't tell) is a choice in the console.
If such an API answers 401 later, librarian infers the authentication then and asks for a key;
for a verified entry it tells the approvers what it thinks, and they choose in the console.

Documentation is untrusted, so the model never decides anything that matters: it has no tools;
the API host is always the `base_url` you gave (never one from the docs); read vs write is decided
by HTTP method; the auth *type* may come from the docs but where the key is stored never does.
Operations from docs or model knowledge are **unconfirmed** until a real call succeeds (callers
see a warning). One that keeps answering 404 is **suspended** and its owners are told.

```bash
uv run librarian learn dogs --docs-url https://dog.ceo/dog-api/documentation/ \
    --base-url https://dog.ceo/api --name "Dog CEO"
```

**Noticing changes.** Every `drift.recheck_hours` (default 24), one replica re-reads each entry's
spec or docs. A new model read only happens when the docs' text actually changed.

| Change | Provisional entry | Verified entry |
|---|---|---|
| New operations, optional parameters | updated | an update waits for an approver |
| Removed operation, new required parameter, moved path | updated | callers warned; writes **suspended**; an update waits |
| HTTP method changed (a read may now change data) | updated | **suspended**; an update waits |

Verified entries are never changed automatically. Approvers get a card and a page listing what
changed; approving applies the update, keeping the decisions people made (writes enabled,
reviewed reads, pagination) wherever the operation is still the same request, and lifts the
suspensions it addresses. Denying keeps the entry as it is.

Calls also watch for change: `Deprecation`/`Sunset` headers, repeated 404/405/410 responses, and
responses that lose most of the fields seen before are reported to the API's owners (once), and
callers see a warning. `librarian registry recheck [api]` runs a check now;
`librarian registry clear <api> <operation>` lifts a suspension after checking by hand.

## When an API misbehaves

APIs fail in ways an agent cannot act on by itself. librarian turns each into something it can:

- **No answer.** When an API cannot be reached or does not finish answering, the agent is told
  so in words, with the reason when there is one (the name did not resolve, the connection was
  refused, its certificate was not accepted, it did not answer in time): *"Jira gave no answer:
  it could not be reached (its host name did not resolve). Nothing was read: retry later."* For
  a write the message ends with what matters most: *"The write was not sent"*, or *"The write
  may have reached it: check before sending it again."*
- **A time limit for the whole request.** Connecting, and each wait for the next part of an
  answer, may take `request_timeout_seconds` (30); one request as a whole twice that, however
  slowly the answer trickles in. An answer longer than `max_response_bytes` (2 MB) is cut off
  and marked `truncated`.
- **An answer is passed on as data only if everything after librarian can handle it.** JSON
  nested deeper than 100 levels, cut off, or not parseable arrives as text; `NaN` and
  `Infinity`, which are not JSON, become `null`.
- **What is not text is not handed over.** An image, an archive or a font read as text is
  noise by the megabyte, and a model that asks for files will ask for one sooner or later. A
  read answered with something that holds a NUL byte comes back without `data` and says so:
  *"The answer is not text (image/png, 34,112 bytes), so it is not passed on: librarian hands
  over JSON and text."*
- **A credential the API sends back is removed** from the answer (`[redacted]`) before it
  reaches the agent, a model, the audit trail or the stored result of a write.
- **A write always ends.** Once librarian has taken an approved write to send it, its approval
  reaches a final state that says what happened: the API's answer, "not sent", "may have
  reached the API", or, when the replica stopped in the middle, "interrupted" (closed after 15
  minutes, or ten times the request timeout if that is longer, and never sent again by
  librarian). A repeat with the same `idempotency_key` is refused while the first is open.

**`librarian doctor`** checks that no credential is stored where it must not be. It compares
every credential in the secret store with every row of the database and every line of the
audit file, in each form a credential can take there, and names what it finds by the secret's
reference; it never prints one. `--redact` replaces the copies in the database. Versions before
0.20 could store one, so run it once after upgrading from them
([more](docs/troubleshooting.md#agents-and-calls)).

## Acting as the person (per-person OAuth)

Some APIs have no credential that is right for everyone: what Google Drive or Jira returns
depends on who is asking. For those, librarian is the OAuth client and each person signs in
once:

```yaml
# in the registry entry (verified entries only)
auth:
  type: oauth2_user
  authorization_url: https://accounts.example.com/o/oauth2/auth
  token_url: https://oauth2.example.com/token
  scopes: [files.read]
  client_id: "<the OAuth client you registered for librarian>"
  client_secret_ref: drive/oauth-client          # in the secret store; omit for a public client
  extra_authorize_params: {access_type: offline, prompt: consent}   # provider extras
```

Register librarian with the provider once, with the redirect URI `<public_url>/oauth/callback`.
For GitHub, `librarian github-app create --oauth-callback <public_url>/oauth/callback` creates
an App that is also the OAuth client and saves its client secret next to the key (GitHub Apps
use the App's permissions, so `scopes` stays empty).
The first time a person's agent needs the API, that person (not the approver group) gets a
one-time link, by Slack direct message when Slack knows their address: they sign in to the
provider in their browser and librarian stores their tokens under `<api>/users/<hash>`. From
then on every request their agents make for them carries their own token, so the API enforces
their access and librarian's policy applies on top. Tokens are refreshed by librarian; a
rejected or expired sign-in simply asks the person again. One sign-in waits per person and
API, whichever replica is asked and however many requests need it: one message, and once
the person has signed in, every request that waited carries on. A link is good for half an
hour; if nobody used it, the next request sends a new one. Agents never see the tokens, and a
request for person B can never go out with person A's token (recipes and credentials are kept
per person). The console lists who is signed in to what and can disconnect them.

With `principals.mode: required` the person must be verified by your identity provider before
their token is used; with `off` (a laptop) the agent's claimed principal is trusted. Requests
with no person behind them are refused for these APIs. MCP callers get `consent_pending` while
the person signs in.

## Credentials made for each call

A stored key is the same key for every call until someone replaces it: whoever gets hold of
it has everything it can do. Three kinds of authentication avoid sending such a key to an API
at all. librarian makes what each call goes out with, keeps it until shortly before it expires,
and removes it from the answer like any other credential.

```yaml
# OAuth 2.0 client credentials: the API gets a token that expires by itself. The client
# secret is stored, and goes to the token endpoint only.
auth:
  type: oauth2_client
  secret_ref: ledger/client          # the client secret, in the secret store
  token_url: https://login.example.com/oauth2/token
  client_id: librarian
  scopes: [ledger.read]              # give writes their own under write_auth
  # audience: https://ledger.example.com   # where the provider wants one
  # client_auth: basic                     # id and secret as HTTP basic instead of in the form

# A GitHub App instead of a personal token: a token for each call, valid for an hour,
# limited to the repository the call names, and read-only when the call is a read.
auth:
  type: github_app
  secret_ref: github/app-key         # the App's private key (PEM), in the secret store
  app_id: 123456
  # installation_id: 987654321       # for operations that name no owner (/user, search)
  # permissions: {contents: read}    # ask for exactly these instead of what is installed

# AWS Signature Version 4: every request is signed; there is no key to store.
auth: {type: aws_sigv4, service: execute-api, region: eu-west-1}
write_auth:                          # writes as a role assumed for this API, for 15 minutes
  type: aws_sigv4
  service: execute-api
  region: eu-west-1
  role_arn: arn:aws:iam::123456789012:role/orders-writer
```

Set them in the console (an API's page, *Authentication*, *Describe it in full*) or in a
registry file; only an approved entry may use them, because they say where a secret is sent
and whose identity is used. `write_auth` takes the same shapes, so reads and writes can have
different scopes, permissions or roles. When writes are enabled on an API that reads this way,
nobody is asked for a write key: a write is authenticated the same way, and a read still never
gets a token that can write.

- **GitHub**: create an App with the permissions your agents need, install it on the
  repositories they may touch, and store its private key. For a read, librarian asks GitHub
  for a token with every permission turned down to `read`; GitHub itself then refuses a write
  made with it. Works with GitHub Enterprise Server (the entry's `base_url`).
- **AWS**: without `role_arn`, requests are signed with librarian's own identity (the role
  of its pod). With it, librarian assumes that role first: let its pod role
  `sts:AssumeRole` only the roles your entries name, and give each role only what that API
  needs. `service` is the signing name (`execute-api`, `s3`, `es`, `lambda`, ...). Needs the
  `aws` extra, which the image has.
- **When it does not work**, the agent is told what to have fixed (a scope, where the App is
  installed, a role librarian may not assume) and no approver is asked for a key that would not
  help. A client secret or App key that is refused is asked for like any other key.

## Limits inside an API

`apis` and `write_apis` say which APIs an agent may use. `limits` says what it may do inside
one: which operations, and which values its arguments may take.

```yaml
callers:                                   # the same under substrate.rules
  - agent: release-notes
    key_ref: librarian/callers/release-notes
    apis: [github, jira]
    write_apis: [github]
    limits:
      github:                              # an API id (a glob pattern)
        arguments:
          owner: [acme]                    # only acme's repositories...
          repo: ["payments-*", docs]       # ...and only these (glob patterns)
        allow_without: [meta_get]          # an operation that takes neither argument
      jira:
        operations: ["get*", "search*"]    # only these operations
        arguments: {projectIdOrKey: [PAY]}
```

An operation may be called when it takes at least one of the limited arguments and every one
it takes is given with an allowed value. An argument the API treats as optional must then be
given: left out, the answer would cover everything. An operation that takes none of them (a
search across the whole site, "who am I", GraphQL) cannot be held to anything, so it is
refused unless `allow_without` names it. The policy engine decides this for reads, writes and
the planner's calls alike; a write outside the limits is refused, not put to an approver, and
no standing grant reaches past them. `capabilities` shows an agent only what it can reach,
and tells it its limits.

Matching is exact and case-sensitive, and only arguments are looked at: what a request
body says (a pull request's `head`, a JQL query) is not. Use a credential that cannot do more
where that matters; with a [GitHub App](#credentials-made-for-each-call) the token itself is
for the one repository the call names.

## Verified principals

By default the person an agent acts for (`principal`) is whatever the agent claims. Turn on
verification to require proof: the agent sends a token from your identity provider in the
`X-Principal-Token` header, and librarian checks its signature (issuer's published keys), issuer,
audience and expiry.

```yaml
principals:
  mode: required          # off | optional | required
  issuers:
    - issuer: https://acme.okta.com/oauth2/default
      audience: librarian  # tokens must be minted for librarian
      claim: email
```

- `optional`: verified when a token is present; a claimed principal without one is recorded
  but does **not** count as the requester for write approvals.
- `required`: a claimed principal without a valid token is refused. Requests with no person
  behind them (autonomous agents) still work.

Verified identities appear in provenance (`principal_verified: true`) and the audit log. How an
agent gets a token for librarian on a user's behalf is covered in
[docs/integrations.md](docs/integrations.md#verified-principals).

## Slack notifications

1. Create a Slack app from [`deploy/slack-app-manifest.yaml`](deploy/slack-app-manifest.yaml) and
   install it to your workspace.
2. Set `notifier.type: slack`, the bot token (`LIBRARIAN_NOTIFIER__SLACK__BOT_TOKEN`), a channel,
   and optionally an approver user-group ID (rendered as a real @mention).

Every API learned on demand gets a **review card**: what was learned, the authentication it
will use, anything to check, and a **Review** button that opens a signed-in page where an
approver sees what was learned, decides any operations that need it (read, write or exclude),
and **approves** (the API is verified at once, on every replica) or **denies** (the API is
forgotten). The card is updated with the outcome and who decided.
Approvers also get one card per API that needs a key (deduplicated, with a live "waiting"
count) and a **Review request** button that opens the secure page: *add a key*, *use an existing secret*, or *deny*. The card
updates in place and the outcome is posted in the thread. The key itself never goes through Slack.

No Slack? `notifier.type: webhook` posts JSON events you can route anywhere.

## What it looks like

In motion: [a minute from a real run](https://librarian-agent.com/#run), with an agent on
kagent, an API learned on the spot and a change approved on its page. In stills:

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/console-overview.png" alt="The console overview: tiles for APIs, what waits on a person, grants and signed-in people, then the waiting list and recently changed APIs" width="760"><br>
<em>The console: what librarian knows, and what waits on a person.</em>
</p>

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/console-api.png" alt="An API page: summary, search, the operations that need attention first, then operations grouped by tag" width="760"><br>
<em>A large API: search, the operations that need a decision first, then groups by tag.</em>
</p>

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/console-activity.png" alt="The Activity page: the last seven days in numbers (reads, writes, denied, plain-language requests and the share answered without a model), the busiest APIs, and recent events with who, where and how much" width="760"><br>
<em>Activity: what agents did, and what it cost.</em>
</p>

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/enable-flow.png" alt="The enable page for a write flow: the five operations an agent asked for with ticks, the approval choice (each write, or automatic with a daily cap), the write credential choice, Enable, and Decline" width="760"><br>
<em>An agent wanted a write nobody had enabled: the approver enables the whole flow, chooses how writes are approved and where the write credential comes from.</em>
</p>

<table align="center"><tr>
<td><img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/review.png" alt="The review page for a learned API: what was learned, operations that need a decision, approve or deny" width="380"></td>
<td><img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/approve-write.png" alt="A write approval page: method, path, arguments and body, approve once, allow similar, or deny" width="300"></td>
</tr><tr>
<td align="center"><em>Approving a learned API, from the Slack card.</em></td>
<td align="center"><em>Approving one write: exactly what will be sent.</em></td>
</tr></table>

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/approve-plan.png" alt="The approval page of a plan: six requests in order, each with its path and body, and the values that will come from an earlier step marked" width="380"><br>
<em>Approving a plan: a commit and its pull request are six requests and one decision.</em>
</p>

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/approve-compare.png" alt="The approval page of a plan for GitHub: a tree step with two files as it will be sent, and under it what is there now, read from GitHub: Python.gitignore is 4,728 bytes now and 21 bytes after, the other file is not there yet" width="380"><br>
<em>What a write replaces: a file about to shrink from 4,728 bytes to one line, read from GitHub when the page was opened.</em>
</p>

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/grant-ahead.png" alt="The console page that gives an agent a grant ahead of time: the agent's name, the writes of the API with five ticked and merging left unticked, and the arguments that can be kept fixed, each with the writes that take it, the owner and the repository filled in" width="380"><br>
<em>Allowing an agent ahead of time: it may open pull requests in one repository without asking, and not merge them.</em>
</p>

## Files, for code beside an agent

A model talks to librarian through tools, and a tool call's arguments are written by the
model. For a file that means the model types the file: it shortens and paraphrases, it
once wrote a stand-in where two thousand lines should have been, and it cannot type an image
at all. The other way round, an archive or an image is never handed to a model. But an
agent's sandbox usually has a shell, and code there can move files as they are. Plain
HTTP routes on the agents' listener let it. They are authenticated exactly as the tools are
(the agent's key, or the token its platform attaches), so a script's request is the agent's
own: the same rules, limits, approvals and audit record. The one route that asks for no
key is the last in the table, [a link for one download](#a-link-for-one-download): there
is no such thing until a person switches it on.

| Route | Send | Get |
|---|---|---|
| `POST /v1/uploads` | the bytes of one file | `{"upload": "<id>", "bytes": ..., "sha256": ..., "text": true, "kept_until": ...}`; the id, the hash and `text` also as headers (`X-Librarian-Upload`, `X-Librarian-Sha256`, `X-Librarian-Text`) |
| `POST /v1/plan` | what `write_plan` takes, as JSON | what `write_plan` answers; its `status` and `approval` also as headers (`X-Librarian-Status`, `X-Librarian-Approval`) |
| `POST /v1/raw` | what `execute` takes, as JSON (without `select`, `max_pages`, `lines` and `find`) | the API's answer as the bytes it came in, with its status and content type, and where it came from in `X-Librarian-Url` |
| `POST /v1/links` | what `/v1/raw` takes | `{"link": "<address>/v1/links/<token>", "expires_at": ..., "id": ..., "command": "wget -q -O FILE '<link>'", "or_with_curl": ...}`; the link and its time also as headers (`X-Librarian-Link`, `X-Librarian-Link-Until`). Only where `files.link_minutes` is set |
| `GET /v1/links/<token>` | nothing, and no key | what `/v1/raw` would answer the agent that asked for the link: once |
| `POST /v1/feeds` | `{"api": "<an API's id>"}` | `{"feed": "<address>/v1/feeds/<token>", "expires_at": ..., "id": ..., "api": ..., "stands_in_for": "<the API's own address>"}`; the feed, its time and what it stands in for also as headers (`X-Librarian-Feed`, `X-Librarian-Feed-Until`, `X-Librarian-Feed-For`). Only where `files.feed_minutes` is set and the API is in `files.feed_apis` |
| `GET /v1/feeds/<token>/<a path of the API>` | nothing, and no key | what the API answers to that read, as `/v1/raw` would give it to the agent that asked for the feed: as often as asked, until the feed's time is over |

**A write names an upload** where the content goes, in a `write`, a `write_plan` or a plan
sent to `/v1/plan`: `{"content": {"$upload": "<id>"}}`, or
`{"$upload": "<id>", "as": "base64"}` where the API takes base64 (a file that is not text).
When the write is asked for, the reference is bound: the upload has to be that agent's own
and still kept, and it is completed with the upload's size and SHA-256, which is what the
approval is for (a reference may state `sha256` itself; then it has to be that file). The
approval page lists the files the write carries, each with its size and a link to read it,
and [compares](#writes) their sizes with what is there now. Just before the write is sent
the bytes replace the reference and are checked against the hash: what was approved is what
is sent. What librarian keeps of the write, in the approval and in the audit trail, is the
reference and not the file. Only references the request itself wrote are ever opened: a
value a plan's later step takes from an earlier step's answer is sent as it is, whatever it
looks like.

<p align="center">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/screens/approve-files.png" alt="The approval page of a plan for GitHub that a script sent: a blob step and a tree step whose bodies name uploads by id, size and hash; under each, the files it carries with a link to read each; under the tree, what is there now: one file grows from 4,728 to 4,759 bytes, one is new, one is removed" width="380"><br>
<em>A push sent by a script, as its approver sees it: files named by reference, each one readable, and what the tree replaces and removes, read from GitHub.</em>
</p>

An upload is kept for `files.upload_keep_minutes`, and as long again once a write names it.
If that write has to wait for a person, it is kept until the write can no longer be
approved. One agent may have `files.upload_kept_bytes` waiting, and one write carries at
most four times `files.upload_max_bytes`.

**A download is a read** under the agent's own rules, passed on whole or not at all: an
answer over `files.download_max_bytes` is refused, not cut, and so is one that holds the
credential it was asked with (bytes cannot be cleaned of it). The API's status is passed on
with its answer; an answer that has `X-Librarian-Url` is the API's, one without is
librarian's own. HTTP 401 from an API that librarian holds a key for is not passed on: as
for any read it means the key is no longer good, the approvers are asked for one, and the
script gets HTTP 409 with `credential_pending` (as it does when there is no key yet). A download is held in memory while it is passed on, so two are
held at a time and one more waits for its turn (HTTP 503 after a minute); a caller that
stops reading is given up on.

Where an API answers a download with a redirect to another host (GitHub sends a
repository's archive on to `codeload.github.com`), that host has to be named for the
operation: on the console, search the API's operations for the read and follow *where a
download may come from*, or
`redirect_hosts` in the [registry entry](docs/registry.md#a-download-from-another-host-redirect_hosts).
Such a redirect is followed once, over HTTPS on the usual port, without the credential, to
a public address, and only for a raw download (`/v1/raw`, or a link to one): a tool call is
never sent on to another host.
The link itself, which often is what lets its holder in, is used and not told: the caller
learns the host and the path.

**Where the platform signs an agent's requests** (Agent Substrate, kagent) a script has
no key either, and it has to send an `Authorization` header all the same, with any value:
the platform's gateway puts the agent's token in place of a header that is there, and
passes a request without one on unsigned, which librarian answers with HTTP 401. The
skill's scripts send the header.

**For the smallest of clients.** A sandbox image often has busybox and nothing else, and
busybox `wget` does two things a script has to know. It sends a file as a string and stops
at the file's first zero byte, so an upload may come base64-encoded
(`POST /v1/uploads?encoding=base64`), and the answer's SHA-256 says what arrived. And it
reads nothing of an answer that is not a success, so every answer of these routes says its
status in the header `X-Librarian-Http-Status`, and with `?status=200` comes as HTTP 200
whatever it is, with librarian's reason in the body.

**Scripts that do all of this come with the skill** (in the image under
`/skills/librarian`; POSIX `sh` with `wget`, `tar`, `base64`, `sha256sum`, `sed`, `grep`,
`awk` and `mktemp`: busybox 1.31 or later is enough). They take `LIBRARIAN_URL`, and
`LIBRARIAN_KEY` where agents have keys:

```bash
sh upload.sh logo.png                            # {"$upload": "9c1e...", "as": "base64"}
sh download.sh '{"api": "github", "operation": "repos_get-content", "args": {...}}' out.bin
sh link.sh '{"api": "github", "operation": "repos_download-tarball-archive", "args": {...}}'
# http://librarian.example.com:8080/v1/links/4nZ...  (and until when it is good)
sh feed.sh packages
# http://librarian.example.com:8080/v1/feeds/9qT...  (what it stands in for, and until when)

sh github-snapshot.sh acme payments main work/   # the repository's files at main, into work/
# ... the agent edits files in work/ in place ...
sh github-push.sh work/ agent/billing "Billing: add tax"     # or: ... "message" new
# 4 files sent as one plan for acme/payments, branch agent/billing: pending_approval (approval 3f2a...)
# the pull request in the same plan, its text from a file kept outside work/:
sh github-push.sh work/ agent/tax "Billing: add tax" new --open-pull-request "Billing: add tax" --body pull.md
# 4 files sent as one plan for acme/payments, branch agent/tax, with a pull request for main: pending_approval (approval 9c1d...)
```

`upload.sh` prints the reference to put in a write's body; `download.sh` keeps a read's
answer in a file. `link.sh` asks for [a link](#a-link-for-one-download) to one read and
prints it: for code elsewhere that holds no key, which collects with one `wget`. `feed.sh`
asks for [a feed](#a-feed-for-one-api) of one API: an address that code elsewhere uses in
place of the API's own, for a package manager that asks a registry many things. An agent that asks `execute` for an answer too large to hand over is
given the request for it, and a `wget` command that does the same without the script
([a text too large to hand over](#big-apis)). `github-snapshot.sh` downloads the archive of a commit and records every
file's hash. `github-push.sh` uploads the files that changed since, each checked against
its hash on arrival, and sends one plan: a blob for each file that is not text, a tree
(changed and new files by reference, deleted ones named as gone), a commit on the
snapshot's commit, and the branch moved forward without force (or created, with `new`).
The same plan can end with the pull request, so that a person approves the push and
what belongs to it once: `--open-pull-request TITLE` opens one for the branch, with
`--body FILE` as its text, for the branch the snapshot was taken at or the one
`--base BRANCH` names, as a draft with `--draft`; `--update-pull-request NUMBER` puts
`--body FILE` in place of the text of one that is open; `--then FILE` adds further steps
after those, from a JSON list written as `write_plan` takes steps (answers to review
comments). These files are kept outside the folder, where every file is the
repository's. One snapshot is one push: after it the branch has moved, and the next
change starts from a new snapshot.
The model types no file and no id; it runs the script and asks `write_status` about the
approval it prints. What is refused is said in librarian's or GitHub's words. More than
100 changed files are taken for a build's output and not sent
(`LIBRARIAN_PUSH_MAX_FILES`).

The scripts are run by the tests on the machine's own shell and, with
`LIBRARIAN_TEST_SANDBOX_IMAGE=alpine:3.22`, inside a container of that image, against a
served librarian and a stand-in for GitHub's API (`tests/test_skill_scripts.py`; the
workflow does both with every commit). What was
run by hand, against GitHub itself and from a kagent sandbox, is in
[how this is tested](docs/integrations.md#how-this-is-tested).

### A link for one download

Some code must hold no identity of its own: a throwaway sandbox that runs what nobody has
reviewed (the tests of a pull request) must not be able to ask librarian for anything. But
it needs one thing brought to it, such as a repository's archive at one commit. The agent,
which has an identity, asks for a link to that one read (`POST /v1/links`, with what
`/v1/raw` takes) and hands the link over. Whoever holds it collects the answer with
`wget -q -O FILE '<link>'`: once, within minutes, with no key.

- **Off unless a person switches it on.** `files.link_minutes` says how long a link is good
  for, from 1 to 60 minutes; `0`, the default, means there are no links (HTTP 404, with
  that reason). A link hands a read to whoever holds it, which widens who receives what an
  agent may read. Raw downloads have to be on as well (`files.download_max_bytes`).
- **Asking is checked as the download would be**, as far as that is known before anything
  is sent: the API and the operation exist, it is a read, and it is inside what the agent
  may do. A link that could never be collected is not made (HTTP 403 with the reason, on
  record as a denial). Asking for a link reads nothing.
- **The read is the agent's own**, made when the link is collected: under the agent's rules
  as they were when it asked and the registry as it is then, counted against its rate
  limit, with the credential librarian holds for it. The answer and each refusal are those
  of `/v1/raw`, within the same size and the same two places. The audit trail has the
  agent asking (`link_made`), the read itself, and `link_collected` with the status and
  the size. Who collected is not known, and the record says nothing about them.
- **Once, and for minutes.** A link is used up by its first collection, whatever comes of
  it: an answer of librarian's own then says so (`"link": "used up: ..."`), and the agent
  asks for a new link. Only a collection that found no free place (HTTP 503) leaves the
  link as it was. A second collection, at the same moment or through another replica, is
  answered HTTP 410, and so is one after the link's time; a token nobody made, or one
  whose time was over an hour ago, HTTP 404. An agent may have 20 links waiting to be
  collected (HTTP 429 for one more).
- **The token is told once and kept nowhere.** It is 32 random bytes in the link. librarian
  keeps its SHA-256 and finds the link by that; the audit trail and the console name a
  link by an `id` that has nothing to do with the token, and librarian's own access log and
  traces leave the token out. What stands in front of librarian (a gateway, an ingress)
  sees a link's address like any other address.
- **Collected with anything that speaks HTTP.** No header is asked for, and one a platform
  adds on the way is not looked at. Only a GET collects. `?status=200` and
  `X-Librarian-Http-Status` work as on the other routes. The link names the address the
  agent's own request came to, like the command in a `too_large` answer. Opened in a
  browser it is a file to save, never a page, and its answer says `Cache-Control: no-store`:
  nothing on the way keeps a download to hand it out again.

### A feed for one API

A link brings one download. Some of what code without an identity needs is not one
download: a package manager in a test sandbox restores a build's private packages from a
registry, and that is a conversation. It reads an index that says where the packages
are, then a list of versions, then each package. So the agent asks for a feed of that one
API (`POST /v1/feeds` with `{"api": "<id>"}`) and hands over the address it is given.
Whoever holds it uses it in place of the API's own address: `<feed>/<a path of the API>`.

```bash
sh feed.sh packages            # the registry's id at librarian
# http://librarian.example.com:8080/v1/feeds/9qT...
# in place of https://packages.example.com
# good until 2026-03-01T10:20:00+00:00
dotnet nuget update source private --source "<feed>/acme/index.json"     # in the sandbox
```

- **Off unless a person switches it on, for the APIs a person names.** `files.feed_minutes`
  says how long a feed is good for, from 1 to 120 minutes; `0`, the default, means there
  are no feeds. `files.feed_apis` lists the APIs a feed may be made for, by the id of
  their registry entry, and is empty by default. A feed opens every read that entry
  holds to whoever holds the feed, so name entries that are a feed and nothing else: a
  package registry, with the three or four reads a client makes. Never a whole
  platform's API.
- **Reads, and only the ones the entry holds.** A request through a feed is matched to
  the entry's operations by its path: a `GET`, whose access is `read`, and of several
  that fit the one whose own path is written out the furthest. What fits none is
  answered HTTP 404 and nothing is sent. Nothing but a GET is answered. Of the query,
  what that operation has as a parameter is passed on; of the request's headers, none.
- **Every read is the agent's own**, exactly as through a link: checked in full when it
  is made, under the agent's rules as they were when it asked for the feed, counted
  against its rate limit (a restore is a burst of requests: see `rate_limit_per_minute`),
  sent with the credential librarian holds, and on the agent's record as a read of its
  own. The audit trail also has the agent asking (`feed_made`). Who read through the
  feed is not known.
- **The API's address is replaced by the feed's** in what comes back, where that is text
  a client reads addresses out of (JSON, XML, plain text, up to 5 MB): so an index that
  names the API's own address for its packages leads back to the feed. A package is
  passed on as the bytes it came in. Where the API sends a download on to another host,
  that host has to be named for the operation as for any raw download
  ([downloads that are sent on](docs/registry.md#a-download-from-another-host-redirect_hosts)).
- **For minutes, as often as asked.** Unlike a link a feed is not used up, which is what
  a registry's client needs. After its time it answers HTTP 410, and an hour later 404.
  An agent may have 5 feeds open (HTTP 429 for one more). Taking an API out of
  `files.feed_apis` closes its feeds at once.
- **The token is told once and kept nowhere**, as a link's is: only its SHA-256 is kept,
  the audit trail names a feed by an id of its own, and librarian's access log and traces
  leave the token out (`/v1/feeds/[feed]/...`).

## The console

The pages listener's root (`/`) is a console for the people who run librarian, with pages for
the overview, the APIs (status, host, operations and where they were learned from), what is
waiting on a person (keys to add, writes to approve or enable, learned APIs and updates to review, sign-ins), the
standing grants, the people signed in to per-person APIs, each person's own sign-ins, and
**activity**: what agents did in the last seven days (reads, writes, denials, plain-language
requests answered from a recipe versus by the model, bytes fetched), the busiest APIs, and the
recent events for the whole deployment or one API (a call the API refused says why, in the
API's words). Activity needs the database; it keeps
`audit_retention_days` (30) of events, while the audit stream keeps everything. The console shows credential
*references* only, never values. From there a signed-in approver can **give an agent a grant
ahead of time**, **revoke a grant**,
**approve** a learned API, **block** or **unblock** one, **forget** one (its open review is closed, whatever waited on a
person for it is cancelled, and its file leaves the record), **invalidate a credential** (the next call asks for a fresh key), **re-learn** a provisional API from a documentation or spec URL you
give it, **choose its authentication** when the spec and the model couldn't tell, **change any
operation's decision** (read, write approved each time, write approved automatically with a daily
cap, or exclude; enabling writes asks for a write credential when the entry has none),
**allow slashes** in path arguments that are file paths or refs, **say what approvers see**
beside a write (what is there now, read from the API), **name the other host a download
may come from** (under a read, found by searching the API's operations), **re-check** its
source, and
**clear a suspension**. Every decision is saved to the database and in effect at once; the
API's page shows where it was written to the record, and offers to try again when GitHub
refused. Large APIs are shown by group (the spec's tags), with the
operations that need attention first and a search box. Every action is recorded in the
audit log with who did it. The console follows the approval pages' sign-in
(`approvers.mode: trusted_header` behind your auth proxy); `approvers.console: open` serves it
without sign-in on a laptop, `off` disables it.

## Writes

Reads are the default; writes are opt-in at every level:

1. An approver enables the operation on a **verified** entry (it lands in the entry's review
   as `writable: true`) and the entry has a separate write credential (`write_auth`). The
   approver adding a read key can also tick *"allow approved writes with this key"*.
2. The agent is allowed to request writes on that API (`write_apis` in its caller config).
3. Each write is **approved by a human** for that exact request, or matches a **grant**.

**Writes nobody has enabled yet.** When an agent asks to write through an operation that is not
enabled, or on an API with no write credential, the refusal is not silent. librarian opens one
*enable-write request* per operation (shared by every agent and replica that asks), tells the
approvers (a Slack card, and the console's waiting list) and answers the agent with
`write_not_enabled` (MCP) or a rejection saying approvers were asked (A2A). An approver follows
the link and **enables** or **declines**. Enabling takes effect at once; if the API has no
write credential, the approver chooses
a dedicated `<api>/write` credential (asked for through the secure key page, with the least
permission those writes need, inferred by the model when one is configured) or reuses the read
key. Decline keeps the operation refused and quiet for a week. The console's API page also offers
*Enable writes* on any write operation that is not enabled, without waiting for an agent to ask.
A decision an approver makes in the console or on an enable page is the approval: it is saved to
the database, so the agent's next try goes through (to the usual per-write approval).
A flow that needs several operations (create a blob, a tree, a commit, a ref) names the rest in
`also_needs`, so one request and one approver action cover them all; `enable_status` tells the
agent where the request stands (pending, enabled and waiting for the write credential, live,
declined until a date). Nobody edits YAML.

**Automatic approval.** When enabling writes (on the enable page, or with the per-operation
*Change* control on the console's API page) an approver can choose *approve writes automatically*:
from then on a write to that operation runs right after the policy checks, with no card, up to a
daily cap (default 100, one count for all replicas; then a person is asked again). It is recorded
on the operation
(`approval: auto`, `auto_limit_per_day`), is in effect at once like any decision, is audited as
`write_auto` (the console's Activity page lists them) and logged; `writes.announce_auto: true`
also posts each one to the channel as an FYI with a *Require approval again* link (off by
default: it gets noisy). The same link is on the console's API page, where the *Change* control
puts per-write approval back. DELETE operations are never approved
automatically, the write rate limit still applies, and a suspended operation is refused as
always. The *Change* control also flips any decided operation: read, write, automatic or exclude.

**Path arguments with slashes.** A path argument may not contain `/` unless the parameter is marked
`allow_slash: true` (inferred when the API is learned for parameters that are file paths or git
refs, such as GitHub's `path`, `ref` and `branch`; the entry shows it). Even then, empty, `.`
and `..` segments, a leading or trailing slash and encoded slashes are refused. The console's API
page offers *Allow slashes* for parameters that look like paths, which lands in the entry's review.

The approval card (Slack) shows the operation, arguments and full body. On the approval page the
approver can **approve once**, **approve and allow similar writes**, or **deny**. *Allow
similar* saves a **grant**: that agent makes writes of that operation again without asking, with
the argument values the approver chooses kept fixed, for a length of their choosing from a day
to until revoked, and with optional caps on its uses in all and a day. On a plan's page it is
*approve and allow similar plans*: the grant then covers the plan's operations, one at a time
or as a plan. An argument is kept fixed in the writes that take it: the repository in all of
them, the branch in the one write that moves a branch. A DELETE is approved by a person each
time: no grant covers one, from the config file either. The task waits in `AUTH_REQUIRED` and
completes on its own after the decision. What the API answered a write it refused is quoted in
the outcome, in the channel and for the agent: `HTTP 422. The API said: Update is not a fast
forward`.

**What a write replaces.** The page shows the request as it will be sent, and a request
does not say what it replaces: a file's new text looks the same whether the file had one
line or two thousand. A write can say how to read what is there now (`compare` in its
[registry entry](docs/registry.md#what-the-approver-is-shown-compare), or *what approvers
see* under the write on the console's API page). The page then shows each thing's size now
beside its size after, as in the picture above: for GitHub's `git_create-tree`, every file
of the new tree against the tree it builds on, and "removed" for a file the tree no longer
has (where the entry says how that is written: `gone`). The read is made when an approver opens the
page, as a read with the API's read credential; an operation that is not a read is never
sent, and the agent that asked for the write is not shown the answer.

A write asked for again while it waits is the same request, with one card, whichever replica is
asked; of two decisions made at the same moment, the first is the decision.
Grants are adjusted or revoked from the console's Grants page at any time; `writes.max_grant_days`
caps how long one may last (no cap by default).

Who may approve (`writes.approvers`): the **requester** (the person the agent acts for, or the
agent's `owner`), the **approver group**, or either (default). Approvers sign in through your
SSO proxy (`approvers.mode: trusted_header`); the approver group is `approvers.group`, as your
identity provider names it (the chart's `oauth2Proxy.approverGroup`). The Slack user group
(`notifier.slack.approver_group`) is only who gets pinged. Agents can never approve.

**A grant ahead of time.** An agent nobody sits at should not have to trip over each operation
of its flow in turn, with someone to find each time. On the console's Grants page, *Allow an
agent ahead of time* gives it a grant before it asks: the agent (by the name on approval pages
and in Activity, such as `kagent/notes-agent`), the API, the writes ticked among those that are
enabled, the arguments kept fixed (one repository, one branch: each in the writes that take
it), a length and caps. It is the grant an
approval page makes, given by the same people (not where `writes.approvers` is `requester`), and
stands on the Grants page as one line with one *Revoke*. Like every grant it comes after the
agent's own rules (`write_apis`, [limits](#limits-inside-an-api)), and it does not look at the
request body: tick the writes whose worst case you accept. An agent that may open pull requests
in one repository without asking does not need to be allowed to merge them.

**Autonomous agents** (no person behind them) get an `owner`, who stands in as requester. For
unattended work give the agent a grant ahead of time, on the console as above or in the config
file, where a grant names one operation:

```yaml
callers:
  - agent: triage-bot
    key_ref: librarian/callers/triage-bot
    owner: ops@example.com
    write_apis: ["jira"]
writes:
  approvers: requester_or_group
  grants:
    - agent: triage-bot
      api: jira
      operation: addLabel
      pinned_args: {}                  # e.g. {issueIdOrKey: PAY-1}; {} allows any issue
      max_uses_per_day: 50
      notify_owner: true               # FYI to the channel on each use
```

Each use of a grant is posted to the channel; a plan made under grants is posted once.
`writes.announce_grants: false` stops that for all grants, and the console's Grants page turns
notices off per grant; every use is still in the audit log and on the Activity page.

An agent with no owner and no person can only be approved by the approver group; if no one could
approve, the write is refused immediately. `librarian grants list|revoke` and `librarian approvals
list` manage it all. Revoking is the kill switch: it holds on every replica from the grant's next
use, and nothing a replica does afterwards takes it back. A grant from the config file is revoked
the same way and stays revoked for as long as the config declares it unchanged; to allow it
again, change it there.

## Several writes as one plan

Some changes are one decision made of several requests. A commit through GitHub's API is a
blob, a tree, a commit and a branch, and then a pull request. Asked for one at a time, each
needs its own approval, and the approver sees each without the others. A **plan** puts them
in front of the approver together: every request as it will be sent, in the order it will be
sent, approved once.

```json
{"skill": "plan", "api": "github", "reason": "Release notes for 2.4",
 "steps": [
  {"id": "blob", "operation": "git_create-blob",
   "args": {"owner": "acme", "repo": "payments"},
   "body": {"content": "## 2.4\n...", "encoding": "utf-8"}},
  {"id": "tree", "operation": "git_create-tree",
   "args": {"owner": "acme", "repo": "payments"},
   "body": {"base_tree": "4f2a91...", "tree": [
     {"path": "NOTES.md", "mode": "100644", "type": "blob", "sha": {"$from": "blob.sha"}}]}},
  {"id": "commit", "operation": "git_create-commit",
   "args": {"owner": "acme", "repo": "payments"},
   "body": {"message": "Release notes for 2.4", "tree": {"$from": "tree.sha"},
            "parents": ["9fb037..."]}},
  {"id": "branch", "operation": "git_create-ref",
   "args": {"owner": "acme", "repo": "payments"},
   "body": {"ref": "refs/heads/notes-2.4", "sha": {"$from": "commit.sha"}}},
  {"id": "pull", "operation": "pulls_create",
   "args": {"owner": "acme", "repo": "payments"},
   "body": {"title": "Release notes for 2.4", "head": "notes-2.4", "base": "main"}}
 ]}
```

`{"$from": "blob.sha"}` stands for the value at `sha` in what the step called `blob` answered
(`commit.tree.sha` goes deeper; a number picks from a list). It can be an argument or sit
anywhere in a body, and it can only point at a step before it. Over MCP the tool is
`write_plan`, with the same `api`, `steps` and `reason`; it answers `pending_approval`, and
`write_status` then shows every step.

What holds for a plan:

- **One API, writes only, at most 20 steps.** What a step answers only ever goes back to the
  API that said it. Read what the plan needs first (a read needs no approval) and write the
  values into it, where the approver sees them.
- **Every step is checked before anyone is asked**, as the write it is: the agent may write
  there, the operation is enabled, the arguments are valid, the agent's
  [limits](#limits-inside-an-api) hold. An argument that those limits restrict has to be
  written in the plan, not taken from an earlier step; and so has everything a DELETE is
  sent, so that the approver sees what is removed. Operations nobody has enabled yet are
  asked for together, in one enable request.
- **A person is asked exactly when one of its writes would be, sent alone.** The approval
  page shows each request where it will go, with its body, and marks what an earlier step
  will supply. The approver approves exactly this plan (a plan changed anywhere is another
  plan), or approves it and allows plans like it: a grant for its operations, with the
  arguments the plan gives one value for kept fixed in the writes that take them. That is
  the repository of every step, and the branch or pull request of the one step that names
  it, so that approving a push to one branch does not allow pushes to the others; untick
  one to leave it free. Against the write rate limit a plan counts as as
  many writes as it has steps, so `writes.rate_limit_per_minute` (10 by default) is also the
  longest plan an agent can ask for.
- **Where a grant or automatic approval covers every one of its writes, nobody is asked** and
  the plan is made at once. That gives an agent nothing the same writes sent one by one would
  not. Each write is a use of its grant (or counts against the day's cap of automatic
  approval), and there has to be room for all of them before the first is sent; the channel
  gets one notice for the plan. An argument a grant keeps fixed has to be written in the
  plan, not taken from an earlier step, and a plan with a DELETE always waits for a person.
- **Each step is checked again when its turn comes**, with the values now filled in (what an
  API answers is not trusted to be a safe argument) and against the registry as it is then
  (an operation disabled or suspended in the meantime is not sent). In a plan nobody was
  asked about, what allowed the step is checked again as well: revoking the grant, or
  requiring approval again for the operation, ends the plan before its next step.
- **The first step that fails ends the plan, and nothing is undone.** librarian cannot take
  back what an API has done, so order the steps so that a plan that stops part of the way
  leaves nothing harmful (above: objects nothing refers to until the branch exists). The
  outcome names the step and what was made before it, and gives every step its answer and a
  state: `made`, `failed`, `not sent`, or `unknown` when the request went out and no answer
  came back.
- **It ends, like any write.** Each step is recorded before the next is sent. If librarian
  stops in the middle, the plan is closed with how far it got and is never carried on by
  itself.
- With an `idempotency_key`, asking again returns the first outcome instead of running the
  plan again, and each step is sent with a key of its own made from it.

## The registry

One entry per API, kept in librarian's database. Onboarded entries start as **provisional**:

- GET/HEAD operations are reads and usable immediately.
- POST operations that look like searches are marked `unknown` and blocked until a human sets
  `access: read` + `read_basis: reviewed` **and** the entry is `verified`. Nobody edits that by
  hand: the review page and the console list these operations with a read / write / exclude
  choice.
- Everything else is a write: refused unless an approver enables it (see [Writes](#writes)).

An approver makes it **verified** on the review page or in the console. That, and every later
decision, is a write to the database: in effect at once, on every replica, with no pull request
to merge and nothing to sync.

**The record.** With `publish.type: github`, librarian also writes what was decided to a
repository you own: one YAML file per approved API, one commit per decision, each saying what
was decided and by whom. It is there so the registry lives somewhere besides the database (a
history you can read, a copy you can restore from); it is not where anything is approved.

```yaml
publish:
  type: github
  repo: acme/api-registry
  directory: registry
  github_app:                      # recommended: owned by the org, short-lived tokens
    app_id: "123456"
    private_key_file: .librarian/github-app.pem
  # or token: via LIBRARIAN_PUBLISH__TOKEN (contents:write + pull_requests:write)
```

- **Written, never read.** A change made in the repository changes nothing in librarian. Only
  `librarian registry restore` reads it, on purpose: it brings the record's entries into an
  empty (or new) database (`--replace` to overwrite what the database has).
- **After the decision, in the background.** A decision does not wait for GitHub. If the write
  fails, the decision stands; the console shows which APIs are behind and why, librarian keeps
  trying (with a growing pause), and the API's page has *Write it now*.
- **Commits to the base branch.** Where a rule only lets changes in through pull requests,
  librarian opens one and merges it as the App in the same step; let the App bypass the rule if
  merging needs a review.
- **Not everything.** APIs nobody approved yet are not written; nor are names librarian looked
  up with a credential (the glossary).

`librarian github-app create --repo acme/api-registry` creates that GitHub App in one step:
one click on GitHub, install it on the repo, and it saves the key and prints the settings.

**Files.** YAML files in `registry_dir` are a way in for entries you write by hand (and the
whole registry when there is no database, `database_url: null`). With a database a new file
is imported into it, and an edited file is imported again as long as nobody has decided anything
about that API in librarian; after that the database's entry wins and the console says the file
is being ignored.

**How librarian authenticates to an API** is part of its entry (`auth`, and `write_auth` for
writes, which is always a credential of its own). Learned from the spec or the documentation,
and changeable on the API's page in the console:

| `type` | What the API is sent |
|---|---|
| `none` | Nothing |
| `bearer` | `Authorization: Bearer <secret>` |
| `api_key` | The secret in a header or a query parameter of your naming (`in: header` or `query`, `name`) |
| `basic` | HTTP Basic; the secret holds `username:password` |
| `oauth2_user` | The token of the person the agent acts for: [Acting as the person](#acting-as-the-person-per-person-oauth) |
| `oauth2_client`, `github_app`, `aws_sigv4` | A credential made for the call: [Credentials made for each call](#credentials-made-for-each-call) |

The secret is named by a reference (`secret_ref: jira/readonly`), never written into the entry.
When learning an API, the librarian also looks for a cheap "who am I" read (`/me`, `/myself`,
`/user`, ...) and uses it to test every new credential.

Validate in CI with `uv run librarian registry validate`. Every field of an entry is described
in [docs/registry.md](docs/registry.md). Example:
[`examples/registry/jira.yaml`](examples/registry/jira.yaml).

## Reference

Everything that can be run or set, in one place. The sections above say what each is for.

### Commands

All but the `github-app` commands take `--config <file>` and read the same settings as the server.

| Command | What it does |
|---|---|
| `librarian serve` | Run the server: A2A at `/`, MCP at `/mcp`, the pages for people and the console |
| `librarian learn <api>` | Learn an API from a spec, its documentation or the model's knowledge, and save it as provisional |
| `librarian call <api> <operation>` | Run one read operation locally, under the same policy as the server |
| `librarian ask "<request>"` | Run a plain-language request locally (the `fetch` skill) |
| `librarian discover <api>` | Run an API's discovery reads into its glossary (e.g. Jira's custom field names) |
| `librarian doctor` | Look for credentials stored where they must never be, and for ones that cannot be used; `--redact` replaces the copies in the database |
| `librarian registry recheck [api]` | Re-read APIs' specs or documentation now and handle what changed |
| `librarian registry clear <api> <operation>` | Lift a suspension or warning on an operation after checking it by hand |
| `librarian registry list` | List the APIs librarian knows, including those learned on demand |
| `librarian registry validate` | Validate every registry file; exits non-zero on errors (for CI) |
| `librarian registry restore` | Bring the entries in the record repository into the database: after losing it, or when moving to a new one |
| `librarian grants list` | Standing write permissions, from approvals and from the config |
| `librarian grants revoke <grant>` | Revoke a grant at once: the kill switch for an agent's unattended writes |
| `librarian approvals list` | Writes and plans waiting for a person, with their links |
| `librarian github-app create` | Create a GitHub App for the record repository in one step |
| `librarian github-app init-repo` | Make the first commit in an empty record repository, as the App |
| `librarian github-app check` | Check that the App can make a token and reach the record repository |
| `librarian recipes list` | Saved recipes, most used first |
| `librarian recipes delete <recipe>` | Forget a recipe; the planner is used again for such requests |

### Settings

In the YAML file given with `--config`, or as environment variables: `LIBRARIAN_` and the
name in capitals, with `__` between the levels (`writes.max_grant_days` is
`LIBRARIAN_WRITES__MAX_GRANT_DAYS`). The environment wins. `[]` marks a list.
[`examples/librarian.yaml`](examples/librarian.yaml) is a file with most of them set.

**The server**

| Setting | Default | |
|---|---|---|
| `host` | `127.0.0.1` | Address the listener for agents (A2A and MCP) binds to |
| `port` | `8080` | Its port |
| `public_url` | `http://127.0.0.1:8080` | Where approvers' browsers reach the pages; every link librarian sends starts with it |
| `a2a_url` |  | The A2A address advertised in the agent card, when agents and people reach librarian at different addresses. Default: `public_url`. Its port and scheme also complete the address a `too_large` answer gives for `/v1/raw`, and the address of a link (`/v1/links`), where an agent's request named the same Service without them ([more](#big-apis)) |
| `pages_host` | `127.0.0.1` | Address of the separate listener for the pages and the console (see `pages_port`) |
| `pages_port` |  | Serve the pages and the console on their own listener. Needed with `approvers.mode: trusted_header`, so that only the sign-in proxy reaches them; the agents' listener then serves no pages |
| `mcp_enabled` | `true` | Serve the skills as MCP tools at `/mcp` |
| `mcp_allowed_hosts` |  | `Host` headers accepted on `/mcp`. Empty: any (every MCP request needs a caller's key anyway) |
| `replicas` | `1` | How many replicas run (the chart sets it). Above 1, librarian refuses to start without Postgres and the AWS secret store |

**The registry and what is kept**

| Setting | Default | |
|---|---|---|
| `registry_dir` | `registry` | Registry entries written by hand, as YAML. With a database they are imported into it |
| `registry_overlay_dir` |  | Without a database: where librarian writes its own entries when `registry_dir` is managed elsewhere |
| `database_url` | `sqlite+aiosqlite:///.librarian/librarian.db` | Where everything is kept. SQLite for one instance, `postgresql+asyncpg://...` for several; `null` keeps it in memory |
| `audit_file` |  | The audit log, one JSON object per line. Unset: standard output |
| `audit_retention_days` | `30` | How long audit events are also kept in the database, for the console's Activity page |
| `signing_key_ref` | `librarian/signing-key` | The secret holding the key that signs links for people. Made on first start |
| `drift.recheck_hours` | `24` | How often each API's spec or documentation is read again for changes; `0` never |

**Secrets**

| Setting | Default | |
|---|---|---|
| `secrets_backend` | `file` | `file`, or `aws` for AWS Secrets Manager |
| `secrets_dir` | `.librarian/secrets` | With `file`: the folder, one `0600` file per secret |
| `aws_secrets.region` |  | Default: the usual AWS configuration |
| `aws_secrets.prefix` |  | Put in front of every reference: with `librarian/`, `jira/readonly` is the secret `librarian/jira/readonly` |
| `aws_secrets.cache_seconds` | `60` | How long a value is kept in memory |

**Calling APIs**

| Setting | Default | |
|---|---|---|
| `rate_limit_per_minute` | `60` | Reads one agent may make on one API in a minute |
| `request_timeout_seconds` | `30` | How long connecting to an API, or waiting for the next part of its answer, may take. One request as a whole may take twice this |
| `max_response_bytes` | `2000000` | An answer longer than this is cut off and marked `truncated` |
| `mcp_max_result_bytes` | `1000000` | The largest MCP tool result `execute` sends, in bytes as sent (an answer travels twice in one, as structured content and as text). A larger one comes back as its outline and how to get what is needed of it (fewer fields; of a text, some lines, or all of it into a file); `0`: no limit |
| `mcp_max_wait_seconds` | `50` | The longest `write_status` waits for a write to end when an agent asks it to (`wait_seconds`). Keep it under the request timeout of your MCP clients and gateways; `0`: never wait |
| `capabilities_max_bytes` | `16000` | The largest answer `capabilities` gives, in bytes of JSON (over MCP it is sent twice, the second time as indented text of about 1.7 times that size). A larger one has its lists of operations cut and says how to see the rest ([Big APIs](#big-apis)); at least 2,000, or `0`: no limit of its own |
| `allow_provisional` | `true` | Whether a learned API can be read from before a person has approved it |
| `onboarding_enabled` | `true` | Whether agents may teach librarian new APIs at all |
| `allow_private_networks` | `false` | Let learned APIs reach private addresses. For a laptop; otherwise use `internal_hosts` |
| `internal_hosts` |  | Host name patterns agents may learn APIs on although they resolve to private addresses |
| `credential_wait_seconds` | `900` | How long an A2A task waits for a person to add a missing credential |

**Agents with a key**

| Setting | Default | |
|---|---|---|
| `callers[].agent` | required | The agent's name: in the audit log, on approval pages, in grants |
| `callers[].key_ref` | required | The secret holding the key this agent sends; under `librarian/` |
| `callers[].apis` | `["*"]` | The APIs it may use, as glob patterns |
| `callers[].can_onboard` | `true` | Whether it may teach librarian new APIs |
| `callers[].write_apis` |  | The APIs it may ask for writes on; each write still needs approval or a grant |
| `callers[].owner` |  | The person who answers for it: approves its writes when it acts for nobody |
| `callers[].approval_wait_seconds` |  | The longest a write it asked for over A2A waits for a decision; after that the request is closed as expired. Unset: `writes.approval_expire_hours` |
| `callers[].limits` |  | What it may do inside an API: see [Limits inside an API](#limits-inside-an-api) |

**Agents on Agent Substrate and kagent**

| Setting | Default | |
|---|---|---|
| `substrate.issuer` |  | The issuer of actor tokens, e.g. `https://idp.ate-system.svc`. Setting it turns this on |
| `substrate.audience` | `librarian` | What a token must be made for; one made for another service is refused |
| `substrate.jwks_url` |  | Where the issuer's keys are. Default: from its discovery document |
| `substrate.ca_file` |  | CA bundle for reaching the issuer (in a cluster: the trust bundle of its signer) |
| `substrate.algorithms` | `["ES256", "RS256"]` | Signature algorithms accepted |
| `substrate.leeway_seconds` | `30` | Clock difference tolerated when checking a token's times |
| `substrate.kagent_url` |  | kagent's controller. Set: the caller is the kagent Agent behind a session, not the session |
| `substrate.kagent_cache_seconds` | `60` | How long the answer to "which Agent is this session" is reused |
| `substrate.claimed_user_header` |  | A request header in which the agents' platform names the person at the agent (kagent with token propagation on: `X-User-Id`). Nothing signs it, so it is only shown to approvers and recorded as what the agent's side says: never the requester, never the person an API acts as. Unset: ignored |
| `substrate.rules[].match.namespace` |  | The kagent Agent's namespace (a glob pattern). Every field given must match; an empty `match` is every agent |
| `substrate.rules[].match.name` |  | The kagent Agent's name (a glob pattern) |
| `substrate.rules[].match.labels` |  | Labels the kagent Agent must carry |
| `substrate.rules[].match.atespace` |  | The actor's atespace (a glob pattern), for Substrate without kagent |
| `substrate.rules[].match.actor` |  | The actor's name (a glob pattern) |
| `substrate.rules[].agent` |  | A caller name to record instead of `<namespace>/<name>`, e.g. one name for a team's agents |
| `substrate.rules[].apis` | `["*"]` | As for `callers` |
| `substrate.rules[].can_onboard` | `true` | As for `callers` |
| `substrate.rules[].write_apis` |  | As for `callers` |
| `substrate.rules[].owner` |  | As for `callers`: approves these agents' writes |
| `substrate.rules[].approval_wait_seconds` |  | As for `callers` |
| `substrate.rules[].limits` |  | As for `callers` |

**The model and plain-language requests**

| Setting | Default | |
|---|---|---|
| `model` |  | The model for plain-language requests (`fetch`) and for learning an API that has no spec. Unset: those two are not available; everything else works |
| `model_base_url` |  | An OpenAI-compatible gateway such as LiteLLM, instead of the provider |
| `model_api_key` |  | The key for that gateway. It is the only key ever sent there |
| `model_api` | `openai` | The format spoken to the gateway: `openai` or `anthropic` (needed for the model's own web search) |
| `fallback_model` |  | Tried once when the model fails or declines a request |
| `planner_output` | `auto` | How the planner gets structured answers: `tool`, `native`, `prompted`, or `auto` |
| `max_calls_per_fetch` | `8` | The most API calls one plain-language request may make |
| `fetch_timeout_seconds` | `100` | The time one plain-language request may take; past it, what it has is returned, marked partial |
| `recipes_enabled` | `true` | Save a successful plain-language request as a recipe and replay it without the model |

**Learning APIs**

| Setting | Default | |
|---|---|---|
| `learning.model` |  | A different model for learning than for `fetch` |
| `learning.docs_max_pages` | `8` | The most documentation pages read for one API |
| `learning.find_docs` | `true` | Given only a base URL, look for documentation in the usual places |
| `learning.search.provider` | `off` | Search the web for an API's documentation: `off`, `model` (the model's own web search), `searxng` or `brave` |
| `learning.search.url` |  | The SearXNG instance |
| `learning.search.api_key` |  | The Brave Search key |
| `learning.search.allow_third_party` | `false` | Also use pages outside the API's own domain and the well-known documentation hosts |
| `learning.search.max_results` | `8` | How many search results are looked at |
| `learning.model_knowledge` | `true` | Given only a base URL and no documentation, describe the API from what the model knows (reads only) |

**Writes**

| Setting | Default | |
|---|---|---|
| `writes.approvers` | `requester_or_group` | Who may approve a write: `requester`, `group`, or `requester_or_group` |
| `writes.approval_expire_hours` | `24` | How long a write waits for a decision before it expires |
| `writes.rate_limit_per_minute` | `10` | Writes one agent may ask for on one API in a minute; a plan counts as its number of steps |
| `writes.max_grant_days` |  | The longest a grant may last. Unset: any length, including until revoked |
| `writes.grants[].agent` | required | A grant from the config, for unattended agents: the agent |
| `writes.grants[].api` | required | The API |
| `writes.grants[].operation` | required | The operation |
| `writes.grants[].principal` |  | Only when the agent acts for this person |
| `writes.grants[].pinned_args` |  | Argument values the write must have |
| `writes.grants[].max_uses_per_day` |  | A daily cap |
| `writes.grants[].notify_owner` | `true` | Post each use to the channel |
| `writes.announce_auto` | `false` | Post every automatically approved write to the channel |
| `writes.announce_grants` | `true` | Post every use of a grant to the channel |
| `files.upload_max_bytes` | `5000000` | The largest file code may upload for a write to carry (`/v1/uploads`); one write may name four times that in all. `0`: no uploads |
| `files.upload_keep_minutes` | `60` | How long an upload is kept, and as long again once a write names it. One whose write waits for a person is kept until that write can no longer be approved |
| `files.upload_kept_bytes` | `200000000` | How much one agent may have uploaded and not yet lost to time |
| `files.download_max_bytes` | `50000000` | The largest answer passed on as bytes (`/v1/raw`). Two are held in memory at a time, each about twice its size while it arrives. `0`: no raw downloads |
| `files.link_minutes` | `0` | How many minutes [a link for one download](#a-link-for-one-download) is good for, at most `60`: whoever holds the link collects that one answer once, with no key, as a read of the agent that asked. `0`: no links |
| `files.feed_minutes` | `0` | How many minutes [a feed for one API](#a-feed-for-one-api) is good for, at most `120`: whoever holds its address makes that API's reads through it, with no key, each as a read of the agent that asked. `0`: no feeds |
| `files.feed_apis` | `[]` | The APIs a feed may be made for, by the id of their registry entry. A feed opens every read such an entry holds, so name only entries that are a package registry and nothing else |

**People: who an agent acts for, and who approves**

| Setting | Default | |
|---|---|---|
| `principals.mode` | `off` | Whether the person an agent names must be proven: `off`, `optional` or `required` |
| `principals.header` | `X-Principal-Token` | The header carrying the person's token |
| `principals.issuers[].issuer` | required | An identity provider whose tokens are accepted |
| `principals.issuers[].audience` | required | What its tokens must be made for |
| `principals.issuers[].jwks_url` |  | Where its keys are. Default: from its discovery document |
| `principals.issuers[].claim` | `email` | The claim that names the person |
| `principals.issuers[].algorithms` | `["RS256", "ES256"]` | Signature algorithms accepted |
| `principals.issuers[].leeway_seconds` | `30` | Clock difference tolerated |
| `approvers.mode` | `token` | How the pages know who is deciding: `token` (whoever holds the link; local use) or `trusted_header` (a sign-in proxy in front) |
| `approvers.user_header` | `X-Auth-Request-Email` | The header in which the proxy names the person |
| `approvers.groups_header` | `X-Auth-Request-Groups` | The header in which it lists their groups |
| `approvers.group` |  | The group whose members may approve |
| `approvers.console` | `signed_in` | The console: `signed_in`, `open` (no sign-in: a laptop) or `off` |

**Telling approvers**

| Setting | Default | |
|---|---|---|
| `notifier.type` | `log` | Where requests for a person go: `log`, `slack` or `webhook` |
| `notifier.slack.bot_token` |  | The Slack bot's token |
| `notifier.slack.channel` | `#api-access-requests` | The channel; an API's entry can name its own |
| `notifier.slack.approver_group` |  | A Slack user group to mention |
| `notifier.webhook_url` |  | With `webhook`: where each event is posted as JSON |
| `notifier.remind_after_hours` | `4` | Remind about a credential request still open after this long |
| `notifier.expire_after_hours` | `24` | Close a credential request nobody answered after this long |

**The record repository**

| Setting | Default | |
|---|---|---|
| `publish.type` | `none` | `github` writes every approved entry and decision to a repository as a commit |
| `publish.repo` |  | That repository, `owner/name` |
| `publish.base_branch` | `main` | The branch written to |
| `publish.directory` | `registry` | The folder in it |
| `publish.token` |  | A token for it (contents and pull requests: write). Prefer `publish.github_app` |
| `publish.github_app.app_id` | required | A GitHub App instead of a token: its id. `librarian github-app create` makes one |
| `publish.github_app.private_key` |  | Its private key, inline |
| `publish.github_app.private_key_file` |  | Or a file holding it |
| `publish.github_app.installation_id` |  | Found automatically when unset |
| `publish.api_url` | `https://api.github.com` | The GitHub API's address, for GitHub Enterprise Server |

**Telemetry**

| Setting | Default | |
|---|---|---|
| `otel_enabled` | `false` | Send traces and metrics with OpenTelemetry (endpoint from the standard `OTEL_EXPORTER_OTLP_*` variables) |
| `otel_service_name` | `librarian` | The service name they carry |

### The Helm chart

`deploy/helm/librarian` runs all of this on Kubernetes: the pod, the sign-in in front of the
pages (`oauth2Proxy`), hand-written entries from git (`registry.gitSync`), the record on GitHub
(`githubApp`), agents on Agent Substrate and kagent (`substrate`), a route on your agentgateway
(`agentgateway`), ingresses and telemetry. `config` in its values is the settings above. Every
value of the chart is described
in [deploy/helm/librarian/README.md](deploy/helm/librarian/README.md#values), and
[docs/deploy.md](docs/deploy.md) goes through a deployment step by step.

## Security

Read [docs/threat-model.md](docs/threat-model.md). Highlights: deterministic policy engine;
host-locked URL building (callers can't choose hosts); same-origin-only redirects; response size
caps; SSRF protection for onboarding and provisional entries; one-time, expiring approval links;
secrets never logged or returned, also when an API sends them back in its answer. Report
vulnerabilities via [SECURITY.md](SECURITY.md).

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pyright          # strict mode
uv run pytest
```

This README is also the package's page on PyPI, where a link to a file of the repository
would lead nowhere: the release points those links at GitHub, at the release's tag, before
it builds the package (`.github/scripts/pypi_readme.py`).

## Roadmap

### Done

- **v0.2**: durable state (SQLite/Postgres) and stable approval links; per-agent API
  allowlists; 401 vs 403 handling; DNS-rebinding-proof SSRF guard; GitHub review PRs + hot reload;
  AWS Secrets Manager; field selection and pagination styles; OpenTelemetry
- **v0.3**: writes behind human approval; grants (approve-and-allow-similar, config grants for
  autonomous agents); agent owners; planner write proposals; grants/approvals CLI
- **v0.4**: Helm chart (oauth2-proxy sign-in, git-sync registry, hardened pod), separate pages
  listener, registry overlay, release workflow, example client, LiteLLM compose
- **v0.5**: verified principals (signed tokens from your identity provider; optional and
  required modes)
- **v0.6**: big APIs: ranked operation search, discovery-built glossary (e.g. Jira custom
  fields), recipes replayed without the LLM
- **v0.7**: MCP endpoint; LiteLLM agent gateway (MCP + A2A); exactly-once writes across
  replicas; integration suite
- **v0.8**: APIs without a spec (documentation, model knowledge) with quote-checked extraction
  and confirm-on-use; change detection (spec/docs re-checks, deprecation, removal and
  response-shape signals) with suspensions and review proposals
- **v0.9**: finding documentation from just a base URL (usual places, then web search via the
  model or SearXNG/Brave), trust-ranked sources; Anthropic API format for gateways
- **v0.10**: production replicas with no volumes (learned APIs in Postgres, disruption budget,
  spread across nodes, survives a database failover); GitHub App for the registry repo, created
  with one command; step-by-step docs; on PyPI as `librarian-a2a`

- **v0.11**: internal APIs, scoped: agents learn internal APIs on demand within
  the domains you list (`internal_hosts`), instead of all-or-nothing `allow_private_networks`

- **v0.11.1**: the Helm chart published to GHCR as an OCI artifact with every release
- **v0.11.2**: fixes from the first real deployment (chart ids, `sslmode`, `github-app
  init-repo`), `learning.model`, the Entra ID recipe and other deployment docs
- **v0.12**: the console: what librarian knows and what waits on people, with revoke, block,
  forget, invalidate, re-learn from a documentation URL, re-check and clear, all audited
- **v0.12.1**: authentication settled by librarian when a spec declares none (inferred from the
  model, or chosen in the console); a notice for every learned API; model refusals explained;
  `fallback_model`
- **v0.12.2**: the console copes with large APIs (groups, search, needs-attention first);
  forgetting an API closes its review and cleans up
- **v0.13**: the review step: a Slack card with a Review button to a signed-in page where an
  approver decides operations that need it and approves (merged as the App; merging makes the
  API verified) or denies; credential guidance inferred with the authentication; the pages
  serve their own tab icon
- **v0.14**: acting as the person: per-person OAuth sign-in (each person's own token, the API
  enforces their access; verified live against GitHub); the console redesigned as an admin
  tool with navigation, a people page and sign-in management; screenshots; the site at
  librarian-agent.com
- **v0.15**: rate limits shared across replicas (counted in the database); audit events kept
  in the database too, with an Activity page in the console: the last seven days in numbers
  (reads, writes, denials, requests answered without a model), the busiest APIs, recent
  events per API
- **v0.16**: writes nobody has enabled yet become requests: the agent is told approvers were
  asked, approvers get a Slack card and a console to-do with Enable or Decline, Enable lands in
  the entry's review and asks for a dedicated write credential when there is none, declines
  stay quiet for a week, and the console enables any write operation on demand
- **v0.17**: from the first real write flow: slashes in path arguments that are file paths or
  refs (`allow_slash`, inferred when learning, allowed from the console), one enable request
  for a whole flow (`also_needs`) with ticks on the page, `enable_status` for agents, a
  wall-clock budget for plain-language requests (`fetch_timeout_seconds`, partial results
  instead of outliving the caller) and a hard cap on the planner's calls
- **v0.17.1**: startup with a large registry: registry files are parsed with libyaml (5x
  faster; a 1 MB GitHub entry took seconds on a throttled core and the liveness probe killed
  the pod), the chart adds a startup probe and `probes` overrides, and `allow_slash` is
  omitted when false so entries written by 0.17 still load on 0.16 replicas
- **v0.17.2**: a decision on a verified entry is applied on top of what its open proposal
  already holds, so a second decision no longer overwrites the first (0.17.0 and 0.17.1
  rebuilt the file from the live entry); a decision made in the console or on an enable
  page is merged as the App at once (`publish.merge_console_decisions`, default on); the
  console's API page offers *Re-apply and merge* for enabled writes a proposal lost
- **v0.18**: automatic approval per operation, chosen when writes are enabled or later in the
  console: writes run without a person up to a daily cap, each one audited and, if you turn it
  on, posted as an FYI with a one-click *Require approval again*; never for DELETE. Every
  operation on the console's API page gets a *Change* control (read, write, automatic, exclude)
  instead of only undecided ones
- **v0.18.1**: the per-write FYI is off by default (`writes.announce_auto`); automatic writes
  are always in the audit log and the server log
- **v0.18.2**: fix: the write approval page checked the approver's groups against the Slack
  user group instead of `approvers.group`, so with no Slack group nobody but the requester could
  approve and the refusal said "members of None". The refusal now names the requester and the
  configured group
- **v0.19**: approvers choose how long an *allow similar writes* grant lasts: 1, 7, 30 or 90
  days, a number of their own, or until revoked (the page used to offer 1, 7 or 30 and the
  backend capped at 90). The console's Grants page sets a new expiry on any grant. Optional
  ceiling `writes.max_grant_days`
- **v0.19.1**: idempotency keys work across replicas and restarts, and for grant and automatic
  writes too (they were matched in one process's memory only, so a retry on the other pod sent
  the write again and opened a second approval). A repeat while the first is pending joins
  it. Every executed write answers with a `message` saying how it ran (approved by whom,
  under which grant, automatically, or not sent again); `write_status` dates the result and
  says it is as of execution. A decision is stored before waiters see it (a waiter could try
  to claim a write the database still showed as pending). GitHub's SAML enforcement 403 is
  explained, on the credential page and in the error. Upstream rate limiting (429, or a 403
  with the limit exhausted) is told apart from a permission problem: the error and the audit
  record say when the limit resets, and the API's own error message is kept (redacted) in the
  audit record. `writes.announce_grants: false` (chart: `config.writes.announce_grants`) stops
  the channel post on each use of a standing grant, and the Grants page turns notices off per
  grant

- **v0.20**: the database decides. Approving a learned API, enabling writes and every other
  decision is a database write, in effect on every replica at once: no pull request to merge,
  no registry sync to wait for. GitHub becomes the record: each approved entry and decision is
  committed there afterwards (in the background, retried, never blocking or undoing a
  decision) and is not read back; `librarian registry restore` rebuilds a database from it.
  A verified API that changed at its source gets an approve-or-deny page for the update;
  any API can be approved or forgotten from the console; the chart's record no longer needs
  git-sync (`githubApp.repo`). Pull requests opened by earlier versions are closed on start.
  Agents on Agent Substrate and kagent call librarian with no key of their own: the platform's
  egress gateway signs each request with the actor's identity, librarian verifies it against
  the cluster's issuer, resolves the session to its kagent Agent, and applies the rule for
  that agent (`substrate.rules`); the chart registers librarian as a `RemoteMCPServer`
  (`substrate.enabled`). Tested by hand on kagent 1.0.1 with Agent Substrate 1.0.
  A credential an API sends back (an echo, a link that repeats the query string, an error that
  names the key) is removed from the answer before it reaches the agent, a model, the audit
  trail or the stored result of a write. Whitespace around a stored key (the line break at the
  end of a file) is not sent, and a key that cannot be sent is refused without being named:
  the HTTP client's own error quoted it, to the log and, for a write, to the agent

- **v0.21**: hardening against APIs that misbehave. An agent is
  told when an API cannot be reached or does not finish answering, in those words and, for a
  write, with whether the request can have reached the API ("was not sent" or "may have
  reached it"), instead of "internal error". One request has a time limit as a whole. An
  answer is passed on as data only if everything downstream can handle it. A write always
  ends: an approval can no longer stay "executing" after a failure or a stopped replica.
  `librarian doctor` looks for credentials that earlier versions could have stored in the
  database or the audit file, names them by reference, and replaces them with `--redact`.
  A fake API with every misbehaviour we know of now runs through every surface in the tests.
  Credentials made for each call instead of stored: OAuth client credentials, GitHub App
  tokens (one repository, an hour, read-only for a read) and AWS request signing (librarian's
  own identity, or a role assumed for the API). An API's authentication can be described in
  full in the console.
  Limits inside an API: an agent's rule can name the operations it may use and the values its
  arguments may take (`limits`), enforced by the policy engine for reads, writes and the
  planner's calls.
  Several writes as one plan (`plan` over A2A, `write_plan` over MCP): the approver sees every
  request of a change together and approves once; later steps take what earlier ones
  returned; each step is checked again before it is sent; the first failure ends the plan
  and says what was made. The audit record of a write now names the approval it was made
  under
- **v0.22**: at home behind gateways and on agent platforms. Tested behind **agentgateway**
  as an MCP server and an A2A agent, with each agent's key passed through or with the
  gateway signing people in, and the chart attaches librarian to a Gateway
  (`agentgateway.enabled`). On **kagent**: plans, a subset of the tools per agent and kagent's
  own approval are tested on two harnesses, and the name kagent gives for the signed-in user
  can be shown to the approver as the claim it is (`substrate.claimed_user_header`).
  `write_status` can wait for the outcome (`wait_seconds`), so an agent nobody can wake has
  it in the same turn. An answer too large for one MCP tool result comes back as its
  outline instead of an error with no reason. `capabilities` names the operations that
  write, for agents that may ask for writes. An Agent Skill (`skills/librarian`) and an
  entry in the MCP Registry (`io.github.kultar/librarian`). Nothing an agent or an API wrote
  is read as markup by Slack any more. Stopping ends background work before the database is
  closed (on SQLite the process could fail to exit). The README names every command,
  setting, tool and kind of authentication, the chart's README every value, and tests keep
  it so
- **v0.22.1**: from the first real agent that was given the skill and a plain task: it had
  to guess what an operation takes. `capabilities` names each operation's arguments
  (`args`; `team?` may be left out) and says when it takes a body; a refusal over arguments
  says what the operation takes; an operation written another way (`add_comment` for
  `addComment`) is answered with the one that exists; and a search whose words fit an API
  but none of its operations lists them all the same instead of none
- **v0.22.2**: the first answer fits in an agent's context. `capabilities` stays under
  `capabilities_max_bytes` (16,000 bytes) however many APIs there are: its lists of
  operations are cut, every API is still named with how many operations it has, and a
  `note` says how to see the rest (on five large APIs: 39,000 tokens before, 8,500 now).
  `capabilities` takes `api` for one API's operations; with a query the API that fits best
  keeps its matches; and an API named another way (`GitHub` for `github`) is answered with
  the one that exists
- **v0.23**: an agent is told what a request body holds. librarian reads it from the API's
  OpenAPI or Swagger description and keeps it with the operation (`body` in an entry).
  `capabilities` with `api` names the first fields of each body, and with `api` and
  `operation` gives that operation in full: every argument, and every field of the body
  with its type, the values it takes and what it is for. Nothing is checked against it.
  The console's API page shows it. An API learned before gets it when its description
  next changes or when a person asks for a re-check, as an update that touches nothing
  else about the operations. On five large APIs, 1,343 of the 1,497 operations that take
  a body are described
- **v0.23.1**: from live runs with what 0.23 tells agents. A list in a body is told by its
  key and a type that says it is a list (`expand`, a `list of string`); 0.23.0 named it
  `expand[]`, and a model sent that as the key. A body is sent as a form where the API's
  description says it takes one (Stripe's API): a field inside another in brackets, a
  list as that description writes lists (`body.lists` in an entry), and the approval page
  shows the fields as they go over the wire
- **v0.23.2**: from running on kagent with its default model. An agent that found its
  operation in a search of the catalogue made the body's field up, and one whose write was
  waiting ended its turn instead of waiting. The tools now say what a body holds where the
  operation is listed (among several APIs wherever the answer has room for it) and what to
  do while a write waits. [`examples/kagent`](examples/kagent) and
  [`examples/agentgateway`](examples/agentgateway) run librarian in those stacks in ten and
  five minutes, the docs show a recording of a real run, and
  [In the stack you already run](#in-the-stack-you-already-run) says for each way in what
  you add, what to run and how it is tested
- **v0.24**: an answer in the form an agent can use. `execute` takes `accept`, one media
  type sent in place of `application/json`: a file from GitHub arrives as text instead of
  base64 inside JSON, a pull request as a diff. It is an argument of the call, so an entry
  rewritten from a newer description of the API does not lose it. An answer that is not
  text (an image, an archive) is no longer passed on as unreadable characters: the agent
  is told its type and size
- **v0.24.1**: several replicas agree about the writes that run without a person asked. A
  grant made or revoked through one replica holds on the others at once (grants were read
  only when a replica started, and a replica that used a revoked grant put it back). A cap
  on a grant's uses and the day's cap of automatic approval are one count for all replicas
  (the day's count was dropped whenever a replica tidied up its rate limits). The same write
  asked for through two replicas waits once, two decisions at the same moment are one, and
  the console lists the grants and the waiting writes of every replica. A grant from the
  config file stays revoked until the config changes it
- **v0.25**: an agent approved for the long term. Most use comes from agents nobody sits
  at, and asking a person about each write of each run does not work for them. A grant can
  now cover the operations of a whole flow; an approver gives one ahead of time from the
  console (the agent, the API, the writes, the arguments kept fixed, a length, caps), or
  with *approve and allow similar plans* on a plan's page; and a plan is made without asking
  when a grant or automatic approval covers every one of its writes, where every plan used
  to wait. Revoking the grant stops a plan under way before its next step. A grant made
  from a plan keeps each write's own arguments fixed, so it is for that plan's branch and
  pull request unless the approver unticks them. No grant covers a DELETE any more, one from
  the config file included. And the outcome of a write the API refused quotes the API, in
  the channel, for the agent and in the console's Activity
- **v0.25.1**: what waits on a person waits once, whichever replica is asked. A person is
  asked to sign in once per API and a key is asked for once per API, also when two replicas
  are asked at the same moment; signing in releases every request that waited for it; a
  replica that restarts finds the sign-in that waits; and a sign-in link that ran out is
  replaced, where a request over MCP used to join it and the person got no new link
- **v0.26**: what a write replaces. An approval page shows a write as it will be sent, and
  could not show what it replaces: a file's new text looks the same whether the file had
  one line or two thousand. A write can now say how to read what is there (`compare`: a
  read operation of the same API and how its answer is matched with the write's body; set
  in the registry or on the console), and the page shows each thing's size now beside its
  size after. The read is made when an approver opens the page, only ever as a read, and
  the agent is not shown the answer
- **v0.27**: files for code beside an agent, and a text too large to hand over. A model
  types a file badly and cannot type an image, but an agent's sandbox has a shell. Code
  there uploads a file over plain HTTP (`/v1/uploads`) and a write names it
  (`{"$upload": ...}`), with its size and hash on the approval page; it sends a plan itself
  (`/v1/plan`) and gets a read's answer as the bytes it came in (`/v1/raw`). Scripts for
  it come with the skill, down to a repository fetched whole and pushed back as one plan.
  And an answer that is one large text is no longer a dead end: `execute` gives the lines
  asked for (`lines`) or the lines that contain a text (`find`), `too_large` says so and
  holds the command that gets all of it into a file, and an answer that was withheld is
  in the audit trail
- **v0.28**: a link for one download. Code beside an agent sometimes runs where it must
  hold no identity of its own: a sandbox that runs what nobody has reviewed, such as the
  tests of a pull request. Such a place may not ask librarian for anything, and still
  needs one thing brought to it, such as a repository's archive at one commit. The agent
  asks for a link to that one read (`/v1/links`), and whoever holds the link collects the
  answer once, within minutes, with no key; the read is made as the agent that asked, on
  its record. Only a hash of a link is kept, and there are no links until a person
  switches them on (`files.link_minutes`)
- **v0.29**: a feed for one API. A package manager in such a sandbox needs more than one
  download: it asks a registry for an index, then for each package. The agent asks for a
  feed of that one API (`/v1/feeds`), and whoever holds its address reads the API through
  it for some minutes, with no key; every read is the asking agent's own, under its rules
  and on its record, and what comes back points at the feed in place of the API. Only
  for the APIs a person names (`files.feed_apis`), and off until switched on
  (`files.feed_minutes`)
- **v0.30**: a push with its pull request. `github-push.sh`, which sends a sandbox's
  changed files as one plan, can end that plan with the pull request
  (`--open-pull-request`, or `--update-pull-request` for the text of one that is open)
  and with further steps such as answers to review comments (`--then`): a person
  approves the push and what belongs to it once, and the agent types no file

### Next

- Console actions answer at once everywhere: writing the record already happens in the
  background (0.20); the model's credential guidance and the Slack updates should too
- Verify the SearXNG and Brave documentation-search providers and the Google and Microsoft
  sign-in providers live

### Later

- More secret stores: Vault, GCP Secret Manager, Azure Key Vault
- Through kagent: the person behind an agent as well as the agent (kagent sends one or the
  other today), and waking a suspended agent when its write is approved
- A community registry of reviewed, signed entries

## License

[Apache-2.0](LICENSE)
