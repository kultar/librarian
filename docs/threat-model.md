# Threat model

librarian sits between many agents and many APIs and holds the credentials. That makes it a
high-value target. This document lists what we defend against, how, and what is out of scope.

## Assets

1. **API credentials** in the secret store.
2. **Data** reachable through registered APIs.
3. **The registry**: a malicious entry can redirect calls or mislabel operations.
4. **The audit log**: the record of who read what.

## Actors

| Actor | Trust |
|---|---|
| Operator (deploys, configures, owns the database and the registry directory) | Trusted |
| Approver (approves learned APIs, enables writes, adds credentials, on the signed-in pages) | Trusted for those decisions |
| The record repository on GitHub | **Not trusted as input**: written to, never read back |
| Calling agent | **Untrusted input**, authenticated by key, or by an Agent Substrate actor token |
| API responses | **Untrusted input**, may contain prompt injection |
| Downloaded OpenAPI specs / community registry entries | **Untrusted input** |
| The planner LLM | **Untrusted**: treated as a suggestion engine |

## Threats and mitigations

### T1. Unauthorized or unintended writes
- Reads and writes are separate paths. `execute` and `fetch` can never write; only the `write`
  skill can, and only for operations an approver enabled (`writable: true`) on a **verified** entry.
  Auto-learned (provisional) entries can never be written to.
- Writes use a **separate write credential** (`write_auth`); the read path never holds it.
- **Automatic approval** is per operation, chosen by an approver (recorded in the
  entry), capped per day (one count in the database for all replicas), never for DELETE,
  still subject to every policy check and the write
  rate limit, audited on each use (and announced, unless `writes.announce_grants` or the
  grant's notices are off), and revocable with one click.
- Every write needs a human approval for that exact request (bound by a fingerprint of agent,
  principal, operation, arguments and body) or a matching **grant**. Agents cannot approve
  anything; approvals come only from the approval page.
- An approval page may read from the API to show what a write replaces (`compare` on the
  operation, set by a person). The read goes through the path every read takes and is made
  by librarian itself with the read credential, when an approver opens the page: an
  operation that is not a read is never sent, whatever the entry says; the arguments come
  from a write that already passed the agent's own rules; and the answer is shown to the
  approver only, as sizes, never returned to the agent.
- Grants are bounded: one agent, one API, the operations named (one, or those of a flow),
  pinned argument values (each checked in the operations that take it, so a flow's grant can
  be for one branch; a grant read by an older replica, or one whose record names an operation
  it does not cover, is checked more strictly, never less), caps on uses in all and a day,
  and an expiry the approver chooses
  (until revoked is allowed unless `writes.max_grant_days` caps it); each is revocable or
  re-timed at once from the console (`librarian grants revoke` too). A grant is made on the
  approval page of a write or a plan, or ahead of time on the console by the people who may
  use it (not where only the requester approves), and only for operations that are enabled
  for writes. No grant covers a DELETE, or an operation a reviewer marked as approved each
  time: not one from the config file either, which before 0.25 could.
- With several replicas none of them trusts its own memory of a grant or an approval. A grant
  is read from the database when a write asks for one, so a revoke through any replica (or
  the CLI) stops it everywhere from its next use. Its uses are counted beside it, atomically
  and for all replicas together, and using a grant never writes the grant: a replica's older
  copy cannot replace a revoke or a new expiry, and a change to a grant is only written while
  the grant is still active. One approval waits per request, whichever replica is asked (the
  place is taken atomically); a decision is only written onto an approval that still waits,
  so of two made at the same moment one counts, and a grant is kept only for the approval
  that won. A revoked grant from the config file stays revoked while the config declares the
  same grant. **Residual risk:** a write already past the check when the revoke lands (a
  matter of milliseconds) is still made.
- Writes are sent exactly once and never follow redirects (a 307/308 would replay the write).
  `Idempotency-Key` is forwarded and idempotent retries return the first result, on any replica
  and after a restart (the key is indexed with the write in the database).
- **Plans** (several writes approved as one): a plan is on one API, so what a step answers
  only ever goes back to the API that said it. Every step passes the same policy check as a
  write before anyone is asked, and the approval is bound to exactly these steps (a
  fingerprint of agent, principal and every step). A person is asked exactly when one of the
  plan's writes would be, sent alone: where a grant or automatic approval covers every step,
  the plan is made with nobody asked, which allows nothing the same writes sent one by one
  would not get. An argument a grant pins has to be written in the plan (a value from an
  earlier step has nothing to hold against the grant yet), a DELETE step always waits, a use
  is taken for every step before the first is sent, and each step is checked again when its
  turn comes for what allowed it: a grant revoked, or approval required again, ends the plan
  there. A value taken from an earlier step
  (`{"$from": ...}`) is shown to the approver as a reference, filled in when the plan runs,
  and the step is then checked again as a write with the real value, against the registry
  as it is at that moment. An argument an agent's limits restrict cannot be a reference, and
  a DELETE cannot take anything from an earlier step: what it removes is in the plan. A
  credential an API echoes is removed from a step's answer before the next step can take
  anything from it. The first step that fails or cannot be checked ends the plan; each step
  is recorded before the next is sent, so a stopped replica leaves a record of how far it
  got, and a plan closed as interrupted is never carried on. **Residual risk:** nothing is
  undone, so a plan that stops part of the way leaves what it had made; and the approver
  decides on a reference without seeing the value the API will put there (it comes from the
  same API the write goes to, and only into the place shown).
- The planner can only *propose* writes; proposals go back to the calling agent.
- Per-agent `write_apis` allowlists and a separate, lower write rate limit.
- **Limits inside an API** (`limits` on a caller or a Substrate rule): the operations an agent
  may use and the values its arguments may take, decided by the policy engine before anything
  else about the operation. A call outside them is refused for reads and writes alike, is
  never turned into a request for an approver, and is not covered by any grant. An operation
  that takes none of the limited arguments is refused unless named, since it could not be
  held to anything; a limited argument cannot be left out. **Residual risk:** only arguments
  are looked at, exactly and case-sensitively. What a request body names (another repository
  as a pull request's head, a query in a search body) is not, and an API that treats two
  spellings as the same resource is not known to. A credential that cannot do more is the
  stronger control where there is one.
- With `principals.mode: optional` or `required`, only a **verified** principal (or the agent's
  configured owner) counts as the requester. With `principals.mode: off`, the requester is
  whatever the agent claims: a compromised agent colluding with an insider could name that
  insider. Turn verification on, or use `group` approval for sensitive APIs.
- **Residual risk:** a grant allows any request body for its operations, and a grant for a
  flow, lasting long, is that risk for longer and across more writes. Grant the writes whose
  worst case is acceptable (opening a pull request, not merging one), pin the arguments that
  matter, cap the uses a day, and prefer short expiries.
- **A file a write carries** (an upload named in its body, `{"$upload": ...}`) is part of
  what is approved. When the write is asked for, the reference is completed with the
  file's size and SHA-256; the approver is shown each file and can read it; and just before
  sending, the bytes are checked against that hash, so a file cannot be swapped between the
  approval and the write. A reference is taken only for the asking agent's own upload,
  made for the same person, and only where the request itself wrote it: what a later step
  of a plan takes from an earlier step's answer is sent as it is and never opens a file,
  so an API cannot name another agent's upload into a write. **Residual risk:** as with a
  long body typed by hand, a person can approve a file without reading it. The page says
  how large each file is and what is there now where the entry declares it (`compare`).
- **Defense in depth:** scope credentials (read key read-only; write key only what is needed).

### T2. Prompt injection through API responses or requests
- The LLM can only *propose* calls; every call passes the same deterministic policy.
- Tool results are truncated and labelled as untrusted in the planner instructions.
- **Residual risk:** injected text could steer the planner to read *other*
  data the same caller is allowed to read and include it in the answer. Per-agent API allowlists
  and limits inside an API bound this to what the caller could already read through `execute`.

- **Bytes for code** (`/v1/raw`) go to a script in the agent's sandbox, not to a model,
  and are neither shaped nor labelled. What the script does with them is the sandbox's
  business: an archive is unpacked by the sandbox's own `tar`, a file the agent then reads
  is as untrusted as any tool result. librarian's part is that the read was one the agent
  may make, from the API it names.

- **People are steered too, by what they are shown.** An approver reads what the agent wrote:
  its reason, its arguments, the name of an API it onboarded. On the pages all of it is
  escaped. In Slack, `<...>` is markup: a mention that pings a whole channel, a link with any
  words over it ("approved by security: open here"). Every text librarian sends to Slack is
  therefore escaped where it leaves; only its own mentions and links are markup. (Before
  0.22 an agent's text went into the card as it was.)

- **Documentation is input too.** When learning from docs, the model has no tools and only fills
  a fixed structure. Each operation must quote the page (checked against the fetched text, outside
  `<script>`); the host is the onboarding caller's `base_url`, never the docs'; read/write comes
  from the HTTP method; the secret location never comes from the docs. Model-knowledge entries
  are reads only. Both start unconfirmed, and repeated failures suspend an operation.
- **Search results are untrusted too.** Docs found by search are ranked by trust (the API's own
  domain, then well-known docs hosts); third-party sites are not even fetched unless allowed,
  and a redirect off the official site makes a page third-party. The source and its trust
  level are recorded on the entry and shown on the review page. The model's own search must
  visibly run (a search call in the reply), so an answer from memory is never mistaken for one.
- **Residual risk:** a docs page can describe a real GET operation misleadingly (e.g. one with
  side effects). This is the same trust level as an agent-supplied OpenAPI spec: provisional
  entries only allow GET/HEAD to the given host, and review before `verified` is the control.

### T3. Credential theft
- **Record repository access.** Prefer the GitHub App: its installation tokens last under an hour and
  are requested for the record repository only, with contents and pull requests permissions. Its
  private key is the long-lived secret: keep it in a Kubernetes Secret (or Secrets Manager via
  ExternalSecrets), mounted read-only. `github-app create` writes it to an owner-only file and
  never prints it; its one-time callback listens on 127.0.0.1 and checks a random `state`.
- **Model gateway keys.** With `model_base_url` set, librarian sends only `model_api_key` to the
  gateway. (Before 0.9.0, with no key configured, the model libraries fell back to
  `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` from the environment and sent that provider key to the
  gateway URL.)
- Secrets never enter A2A messages, Slack, logs, audit events, provenance or LLM context.
  Query-string keys are redacted in provenance URLs.
- **Credentials made for each call.** Where an API allows it, what is sent is not a stored
  key: an OAuth client-credentials token (the client secret goes to the token endpoint only),
  a GitHub App installation token (an hour, the one repository the call names, and for a read
  every permission turned down to `read`, so GitHub itself refuses a write made with it), or
  an AWS signature that fits one request (made with librarian's own identity, or with
  fifteen-minute credentials of a role assumed for that API). A token is kept in memory until
  shortly before it expires, never stored, and removed from answers like any credential.
  These kinds say where a secret is sent and whose identity is used, so only an approved
  entry may use them, a token endpoint must be https, and through the console a secret can
  only be referred to under the API's own name (one API cannot be pointed at another's key).
  What a token endpoint or GitHub answers is never quoted beyond a status and a short error
  code. **Residual risk:** an approver decides these settings; whoever can approve can name a
  token endpoint or a role.
- **An API that sends the credential back.** Some APIs answer with the request they received:
  an echo or debugging endpoint, links that repeat the query string with its key, an error page
  that quotes the URL, a message that names the rejected key. librarian removes the credential
  it sent from every answer before the answer goes anywhere (the agent, a model, the audit
  trail, the stored result of a write). It looks for the value as sent, for Basic
  authentication also the encoded pair and its password, and each of those as a URL, a JSON
  string or an HTML page would write it; an answer cut off at the size limit inside the
  credential loses that fragment too. **Limits:** only the credential of that call is removed
  (another key that an API returns as data is data); a value shorter than six characters is
  left alone, because replacing it everywhere would mangle ordinary data; and a key the API
  transformed (hashed, or encoded some other way) is not recognised. Results stored before
  0.20 are not rewritten: `librarian doctor` finds any credential that got into the database
  or the audit file (and `--redact` replaces it there). If an API you write to sends its key
  back, replace that key after upgrading.
- **A stored key that cannot be sent.** A key stored with a line break after it (the usual
  accident when it is created from a file) makes an HTTP client refuse the request, with an
  error that quotes the header it refused: the key. librarian therefore sends a credential
  without the whitespace around it (or a byte-order mark before it), refuses one with a line
  break or a non-ASCII character inside it before anything is sent, with a reason that does
  not name it, and never passes the HTTP client's own message on. (Before 0.20 that message
  went to the log, and for a write to the agent and into the approval's record.)
- Secrets are only accepted through the secure page and written straight to the store
  (file store: `0600` files, path traversal rejected).
- Credentials are only attached to requests for the entry's own origin; off-origin redirects are
  never followed, so a compromised API can't bounce the token elsewhere.
- The one redirect that is followed elsewhere is a download's (`/v1/raw`, or a link to
  one), to a host a
  person named for that operation (`redirect_hosts`): once, over HTTPS on the usual port,
  with no credential and no header of the call. Bytes cannot be cleaned of a secret, so a
  raw answer that holds the credential it was asked with is refused whole. A redirect's
  link is often a credential itself (a signed link, good for minutes): librarian uses it
  and tells the caller and the audit trail only the host and the path.
- Callers cannot supply credentials (prevents "use my key against my server" data poisoning).
- Internal secrets (caller keys, the link-signing key) live under the reserved `librarian/` prefix.
  Registry entries may not reference that prefix and approvers are never offered it, so no entry
  (community, learned or hand-written) can make the librarian send an internal secret to a host.

### T3b. Acting as the person (per-person OAuth)
- Each person's tokens live in the secret store under the API and a hash of the principal,
  never in messages, logs or the registry. The executor picks the token by the request's
  principal; nothing is cached across people, and a test proves B's request never carries A's
  token.
- Only the person themselves can use their sign-in link (the proxy identity must match the
  principal; the link is one-time and expires in 30 minutes). The OAuth `state` carries the
  link token, and PKCE binds the code to librarian's request.
- One sign-in waits per person and API across replicas, and its first outcome stands: a
  replica whose copy is a moment old cannot put back a sign-in that was declined or has run
  out, and a link that ran out is replaced, never revived.
- Per-person auth is only honoured on verified entries, so the token and authorization URLs
  (where the client secret and codes go) were approved by a person. With `principals.mode`
  other than `off`, the person must be verified by the identity provider.

### T4. Server-side request forgery (SSRF)
- URLs are built from the registry entry; callers only supply argument values. Path arguments
  cannot contain `/` or `..`; header arguments can't set auth headers; CR/LF are rejected.
- `onboard` lets callers name a URL. By default spec fetching (each redirect hop included) and
  calls to **provisional** entries may only reach public addresses: loopback, private, link-local
  (cloud metadata) and similar ranges are refused (`allow_private_networks: false`).
- DNS rebinding is closed by pinning: the host is resolved once, every address must be public,
  and the connection goes to that vetted IP. TLS still verifies the certificate against the real
  hostname (SNI), and pinned connections are never reused for another hostname.
- `internal_hosts` narrows that exception to hosts matching the listed patterns (e.g.
  `*.internal.example.com`): they may resolve to private addresses, but never to loopback or
  link-local, and DNS pinning still applies. A pattern can't be a bare `*`.
- A download's redirect to another host (`redirect_hosts`) is held to public addresses
  with the same pinning, also for a verified entry: naming a host vouches for the name, not
  for where it resolves. It is followed for a raw download only, and never further.
- Internal APIs belong in human-reviewed `verified` entries; keep `allow_private_networks` off
  and list only the domains you mean in `internal_hosts`. The review page and the audit log say
  when an entry was learned under such a pattern.

The console (the pages listener's root) lists every API, pending request and grant, with
credential *references* only, and offers a few actions (revoke, block, forget, invalidate,
re-learn, re-check, clear). It needs a signed-in approver (or `approvers.console: open`, meant
for a laptop) and never appears on the A2A listener alone. Each action form carries a token
bound to the signed-in person (an HMAC with the link-signing key), so a page on another site
cannot submit it for them, and each action is written to the audit log with who did it.
Re-learning goes through the normal onboarding path (provisional entry, a review for the
approvers); a verified entry changes only by an approver's decision in the console or on an
approval page.

The review of a learned API works the same way: a one-time link to a page where a signed-in
approver approves or denies. Approving sets `status: verified` in the database; operations whose
access is unknown stay unknown, hence refused, until a person decides them on that page or in
the console.

**Where authority sits (since 0.20).** What agents may do is decided by the entries in
librarian's database and nowhere else. The people who can change them are the approvers
(`approvers.group`, signed in through the proxy), each decision bound to their identity and
audited; and the operator, through the database, the config and the registry directory.
- The record repository is an output. librarian commits each approved decision there and does
  not read it back, so write access to that repository (a merged pull request, a force-push, a
  compromised token) cannot enable a write, verify an API or change a host. Before 0.20 a merge
  there *was* the approval; that path is gone.
- This also removes a control some deployments added on top: a required human review on the
  registry repository. If you relied on that as a second approval, the approver group is now
  the only gate: keep it small, and keep `approvers.mode: trusted_header` (not `token`, where
  holding a link is enough) anywhere real credentials are at stake.
- `librarian registry restore` is the one path from the record back into the database. It is a
  command the operator runs on purpose, and it trusts the repository's content as it is at
  that moment: check the repository's history before restoring from it.
- Registry files (`registry_dir`) are operator configuration: a file's `status` is taken as
  written when it is imported. A file cannot overrule a decision made in librarian (the
  database's entry wins and the console flags the file), but a new file can add a verified
  entry, so guard that directory, and any repository synced into it, like the config.

### T5. Approval-link abuse
- Links are HMAC tokens bound to one request, valid only while it is pending and until expiry,
  and dead after use. Pages are `no-store`, `no-referrer`, framed-denied, CSP-restricted.
- `token` mode trusts link possession (local/dev). Use `trusted_header` mode behind an auth proxy
  (e.g. oauth2-proxy) with an approver group in shared deployments.
- In `trusted_header` mode the identity headers must only ever come from the proxy. Set
  `pages_port`: the pages then get their own listener (bound to `127.0.0.1` by default, reachable
  only by a proxy sidecar) and the A2A listener, which agents reach directly, does not serve them
  at all. Without this, any client that can reach the A2A port could forge identity headers;
  librarian logs a warning in that configuration. The Helm chart wires this up for you.

### T6. Malicious or broken registry entries
- Strict validation: unknown fields rejected, absolute/protocol-relative paths rejected, base URLs
  cannot embed credentials, file names must match ids, invalid files are skipped not fatal.
- Hand-written entries: review them like code and run `librarian registry validate` in CI.

- **APIs change under an approved entry.** Re-checks compare the source with the entry; an
  operation whose HTTP method changed, or a writable one whose request changed, is suspended
  until an approver approves the update (or clears the suspension). Suspensions live in the
  state database, tied to the operation's definition.

### T7. Abuse / resource exhaustion
- Per-(caller, API) rate limits, request timeouts, response size caps, spec size caps, operation
  count caps, page limits, LLM request limits per `fetch`.
- **An API that misbehaves** (by accident, or on purpose: a provisional entry is an API an
  agent chose). Besides the size cap, one request has a time limit as a whole (twice
  `request_timeout_seconds`), so an API that sends a byte now and then cannot hold a call
  open; a compressed body is cut at the size cap while it is unpacked; redirects, pages and
  rate-limit headers are bounded or ignored when they make no sense. An answer is passed on as
  data only if everything downstream can handle it: JSON nested deeper than 100 levels is
  passed on as text, `NaN` and `Infinity` as `null`, half a Unicode surrogate pair as the
  replacement character, and nothing a terminal would act on reaches the log.
- **What goes back to an agent is bounded too.** Over MCP a tool result of more than
  `mcp_max_result_bytes` is not sent: the agent gets the answer's outline and asks for less,
  or for some lines of a text. That it was not sent is in the audit trail (`too_large`).
  The answer may name an address for code beside the agent: the host the agent's own
  request named (`Host`, or `X-Forwarded-Host`), repeated only where it is a host and a
  port and nothing else, with the port of `a2a_url` where that is the same Service and the
  request named none. It goes back to the caller that sent it and to nobody else, and
  it gives that caller nothing: a request to `/v1/raw` is checked like any call.
  What `capabilities` answers stays under `capabilities_max_bytes` however many APIs and
  operations the registry holds, so learning one more large API cannot push every agent's
  first answer out of its context. What it leaves out it says, and it names only what that
  caller may use: the hint for an API or operation written another way is taken from the
  same list. What a request body holds comes from the API's description, like an
  operation's summary, and is held to a shape: a field's name is a path of plain
  characters, its values are short and printable, at most 40 fields and 160 characters of
  description each. It is told, never enforced, so a wrong or a hostile description can
  mislead an agent about a body and cannot make librarian send or allow anything: a write
  is still the request a person reads and approves.
  An agent that waits for a decision (`write_status` with `wait_seconds`) waits at most
  `mcp_max_wait_seconds`, and while it does librarian looks at the database every two seconds,
  which is less than the agent asking again and again would cost.
- **Files are bounded in size, number and time.** An upload is at most
  `files.upload_max_bytes`, one agent has at most `files.upload_kept_bytes` kept, one write
  carries at most four times the largest upload, and an upload goes when its time is up
  (`files.upload_keep_minutes`; the approval's own time for a write that waits). A raw
  download is at most `files.download_max_bytes` and is refused, not cut, above that. It is
  held in memory while it is passed on, so two are held at a time and a third waits (HTTP
  503 after a minute); it is sent a piece at a time, and a caller that stops reading is
  given up on after a minute and four seconds for each megabyte, so it holds neither the
  place nor the memory. A download counts against the agent's rate limit for the API like
  any read; uploads are held to the amount an agent may have kept. **Residual risk:**
  uploads are kept in the database; size it for `files.upload_kept_bytes` times the agents
  that use them, or lower the setting.
  A link to a download is bounded the same way: an agent has at most 20 waiting to be
  collected, what one stands for is at most the megabyte `/v1/raw` takes as a request, and
  that is dropped when the link is used or its time is over (the link itself an hour
  later). Its collection waits for one of the two places like any download. A request
  with a token nobody made costs one lookup by key: it takes no place, reaches no API
  and writes nothing to the audit trail, so a caller without a key cannot fill it.
- **A write always ends.** Once a replica has taken an approved write to send it, its approval
  reaches a final state whatever happens: the API's answer, "not sent", "may have reached the
  API", or, if the replica stopped in the middle, "interrupted" (closed after fifteen minutes,
  or longer where requests are allowed to take long; never sent again by librarian). A plan
  is measured from the last step it recorded, and a replica that comes back after its plan
  was closed sends nothing more of it. A repeat with the same idempotency key is refused
  while the first is still open. An agent is told which of these it was, never "internal
  error".
- These are tested as a whole: `tests/hostile.py` is a fake API with every misbehaviour we
  know of, and each one runs through every way an agent reaches librarian (the service, A2A,
  MCP, and for a read the collection of a link), for a read and for an approved write, with
  the same three claims checked each time:
  the agent is told something it can act on, no credential leaves, and a write ends.

### T8. Caller impersonation
- Per-agent bearer keys, compared in constant time.
- The plain HTTP routes for code beside an agent (`/v1/uploads`, `/v1/plan`, `/v1/raw`, and
  asking for a link at `/v1/links`) are
  behind the same check as the tools: the agent's key or its platform's token, and a
  person's token where one is sent. A script has no identity of its own and gets nothing
  the agent's tool calls would not. On Agent Substrate that token is minted by the gateway
  for the actor the request comes from: code in a sandbox can send any header, and cannot
  choose whose token replaces it.
- **A link to one download** (`GET /v1/links/<token>`) is the one thing answered without a
  caller: a bearer capability, and the only one an agent can hand on. It is off unless a
  person sets `files.link_minutes`, because it widens who receives a read: from the agent
  to whoever holds the link.
  - *What its holder gets:* the answer of the one read the agent named when it asked, as
    `/v1/raw` would give it to that agent, once. Not another read, not that read a second
    time, not a write, no key and no token: there is nothing in a link to change, and
    nothing its holder can ask librarian for with it. A header the request carries (a key,
    a platform's token, a person's token) is not looked at, so a link gives its holder
    neither more nor less for being someone.
  - *Whose read it is:* the asking agent's. Asking is refused where the read would be (the
    same policy check, before anything is sent). The read is checked again in full when
    the link is collected, under the agent's allowlist and limits as they were when it
    asked and the registry as it is then, counted against the agent's rate limit, sent
    with the credential librarian holds (where the API acts as a person: the sign-in of
    the person the agent was acting for when it asked), and recorded as the agent's
    (`link_made`, the read, `link_collected`). The collector is not known and the record
    makes nothing up.
  - *Once:* using a link up is one conditional update in the database, so of two
    collections at the same moment, on one replica or two, one gets the download and the
    other HTTP 410. A link is used up whatever comes of the read. After
    `files.link_minutes` (60 at most) it is refused whether or not it was used.
  - *The token* is 32 random bytes, told to the asking agent once. librarian keeps its
    SHA-256 and looks a link up by that; a database or a backup that leaks holds nothing
    a link can be collected with. The audit trail and the console name a link by an id
    of its own, and no refusal repeats the token. A link's address holds the token, so
    librarian's access log writes `/v1/links/[link]` and the collection is not traced as
    a request.
  - *In a browser* the answer is a file to save (`Content-Disposition: attachment`,
    `Content-Security-Policy: sandbox`, `nosniff`): what an API answered does not run as a
    page of the address that may also serve the console. And every answer to a link says
    `Cache-Control: no-store`, so that a proxy on the way does not keep the download and
    hand it out a second time.
- **A feed of one API** (`GET /v1/feeds/<token>/<path>`) is the other thing answered
  without a caller, and it is wider than a link: not one read once, but an API's reads
  for a while. It exists because a package manager cannot restore from a registry
  through one download. It is off unless a person sets `files.feed_minutes`, and made
  only for the APIs a person lists in `files.feed_apis`.
  - *What its holder gets:* any read the API's registry entry holds (a GET whose access
    is `read`), as often as it asks, until the feed's time is over (120 minutes at
    most). Not a write, not a read the entry does not hold, not another API, no key and
    no token. So the boundary of a feed is its entry: an entry named for feeds should
    hold a registry's few reads and nothing else. An entry with a read written as
    widely as "any path" makes a feed that reaches any path of that host by GET, and a
    whole platform's API made a feed would hand its holder everything the agent may
    read there. That is why the list is a person's to write, and empty by default.
  - *Whose reads they are:* the asking agent's, each checked in full when it is made:
    the agent's allowlist and limits as they were when it asked, the registry as it is
    then, the agent's rate limit, the credential librarian holds. Each is on the agent's
    record as a read of its own, after `feed_made`. The holder is not known.
  - *What the holder can send:* a path and a query. The path is matched against the
    entry's operations and what it leaves to a parameter is decoded once and checked as
    any argument is; of the query only what the operation has as a parameter is passed
    on; none of the request's headers reaches the API, so a key or a token the holder
    brings goes nowhere. The request is built from the entry's own address.
  - *What comes back:* the API's answer, with the API's own address replaced by the
    feed's where it is text a client reads addresses out of, so that the client's next
    request comes back here. A download the API sends on to another host is followed
    only to the hosts the operation names, without the credential, as for any raw
    download. An answer that holds the credential is refused, as everywhere.
  - *The token* is kept as a link's is: its SHA-256 only, out of the audit trail, the
    access log (`/v1/feeds/[feed]/...`) and the traces. Because a feed is good many
    times, whoever learns its address within its time can read what it reaches: hand it
    only to the place that needs it, and keep `files.feed_minutes` near what a restore
    takes.
  - **Residual risks:** a link is as good as its token to whoever sees it. A gateway or an
    ingress in front of librarian sees and may log the address; a program that follows
    links (a chat that previews them, a scanner) uses the link up and is handed the
    answer. And the agent decides whom to hand it to: an agent that was talked into it can
    give one read of something it may read to someone who should not have it, as it could
    by pasting the answer. What bounds that is what the agent may read (its allowlist and
    limits), the minutes, the one use, and the record of every link that was made. Leave
    links off where no code needs them.
- Per-agent API allowlists (glob patterns) are enforced by the policy engine and also hide
  disallowed APIs from discovery (`capabilities`, planner tools). Onboarding and writes are
  separate per-agent permissions.
- Principals can be **verified**: a JWT from a configured issuer, checked for signature (JWKS,
  asymmetric algorithms only, no `none`, no HMAC so no key-confusion), issuer, audience
  (librarian) and expiry. The token travels in a header, not in message metadata, so it is not
  stored with tasks. In `required` mode a claimed principal without a token is refused.
- **Residual risk:** a token is a bearer credential; an agent holding a user's librarian-audience
  token can act as that user until it expires. Keep lifetimes short.
- **Behind a gateway that signs people in** (agentgateway, LiteLLM) the gateway's own key says
  only that a request came through the gateway. Who the person is, librarian takes from the
  person's token, which the gateway passes on and librarian verifies itself: a gateway cannot
  make librarian believe in a person it holds no valid token for. It does hold the tokens
  that pass through it, so the residual risk above applies to the gateway as well.
- **Agents on Agent Substrate / kagent** are identified by an actor JWT that the platform's
  egress gateway puts into the request; the agent never holds it. librarian checks it like a
  principal token (signature against the cluster issuer's keys, issuer, expiry) and also that:
  - its audience is librarian's, so a token an actor was given for another service, or one a
    service received from an actor, cannot be replayed here;
  - it names an actor: the same keys sign tokens for workers acting for an actor, which are
    refused;
  - with kagent, kagent still vouches for it: librarian exchanges the token for the Agent
    behind the actor and repeats that every minute, so a deleted agent or an ended session
    stops working within that minute although the token itself cannot be revoked.
  What the agent may then do comes only from `substrate.rules` in librarian's config, never
  from the token or from metadata on the Agent: whoever can edit Agents in a namespace gets
  what the rule for that namespace allows, no more. A rule's field names are checked strictly,
  because a misspelt `match` would otherwise match every agent. A person is never taken from
  what the agent's side sends unsigned: kagent can add the signed-in user's name in an
  `X-User-Id` header, set inside the sandbox where the agent itself runs commands. librarian
  ignores it by default. With `substrate.claimed_user_header` it is shown to the approver and
  recorded, always worded as a claim, with control characters removed and its length
  bounded; it is never the requester of a write, and never the person an API acts as.
- **Residual risks there:** the token is a bearer credential valid for up to an hour (Substrate
  has no revocation), so anything between the gateway and librarian that can read it can use
  it: that hop is plain HTTP in-cluster unless a mesh encrypts it, so limit who can reach
  librarian's Service. librarian never logs, stores or echoes the token. Trusting the issuer
  means trusting the cluster's Substrate control plane: whoever can make it mint tokens, or
  edit an actor's egress policy to request librarian's audience, can call librarian as that
  actor (and gets only what the rules give that agent).

## Out of scope

- Multi-tenant isolation inside one librarian (run one per trust domain).
- Protection against a malicious operator or a compromised host.
- Waiting tasks resume after a restart only if the caller re-sends; pending credential requests
  and their approval links do survive restarts (durable state + persisted signing key).
