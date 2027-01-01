# Troubleshooting

By symptom. Most answers start with librarian's log: every call, refusal and decision is a JSON
line with `"audit"`, and problems are logged as warnings.

## Agents and calls

**An agent gets HTTP 401 from librarian.**
Its key does not match a caller. Check the caller's `key_ref` and the secret it names, e.g.
`librarian/callers/my-agent` → `LIBRARIAN_SECRET_LIBRARIAN_CALLERS_MY_AGENT` (upper-cased, other
characters become `_`). With no `callers` configured, librarian accepts everyone: fine locally,
never shared.

**"caller ... is not allowed to use API ..." / "... may not write ..."**
The caller's `apis` / `write_apis` patterns don't include that API.

**"caller ... is limited on API ...: ..."**
The agent's `limits` for that API (under `callers`, or the Substrate rule it matches) do not
cover the call:
- *key='OPS-9' is outside what it may use (PAY-\*)*: the argument's value matches none of the
  patterns. Matching is exact and case-sensitive.
- *the argument 'team' must be given*: a limited argument that the API treats as optional;
  without it the answer would not be limited.
- *the operation ... takes no such argument*: it takes none of the limited arguments, so it
  cannot be held to them. If the agent should have it, name it under `allow_without`.
- *it may not use the operation ...*: `operations` lists what it may use.

`capabilities` shows an agent only the operations it can reach, with its limits.

**`execute` answers `too_large` with an `outline` and no data.**
The answer would have made an MCP tool result of more than `mcp_max_result_bytes` (1 MB as
sent, which is about 480 KB of data: a result carries an answer twice, as structured content
and as text). The outline lists the answer's fields and how many items its lists have: call
again with `select` for the fields needed, narrow the request with the operation's arguments,
or read fewer pages. An answer that is one text (a file asked for with `accept`) has no
fields: the message then gives the text's size and says to read the part needed, with
`lines` (`[first, last]`) or `find` (the lines that contain a text, with their numbers), and
where the agent has a shell the answer holds a command that gets the whole text into a
file (`download.command`, with `wget`; `download.or_with_curl`). An agent on a version before these arguments tries other operations for
the same file instead, and gets the same answer for each. Results that large fail on the way otherwise, with errors that name no
reason: an MCP client reading the result as one event stops at 1 MiB ("Server-sent event
exceeded the 1048576 byte limit"), and agentgateway holds at most 2 MiB of an MCP answer
("failed to send message"). To allow more, raise the setting together with those limits
(agentgateway: `frontendPolicies.http.maxBufferSize`). A2A answers are not affected.

**Which answers were too large, and for whom?**
Each is in the audit trail as an event `too_large` (the read itself is a `call` with the
API's status, as always): the agent, the API and operation, the size as sent and the limit,
whether it was a text or had fields (`kind`), and the address that was asked for. Search the
audit log for `"event": "too_large"`, or look at the console's Activity page, which shows
them as *Answer too large*.

**The command a `too_large` answer gives names an address the agent's sandbox cannot reach.**
It names the address the agent's own tool call came to (the request's `Host`, or
`X-Forwarded-Host` where a gateway in front sets it). Where that name arrives without its
port, as it does through Agent Substrate's gateway, the port is taken from `a2a_url` when
that names the same Service (the chart sets it so). The address is wrong only where
something between the agent and librarian calls librarian by another name and does not
say so, or drops the port where `a2a_url` is not set: then give the sandbox
`LIBRARIAN_URL` in its environment, set to the address its tools use without `/mcp`. The
command uses it where it is set, and so do the skill's other scripts.
Where code beside the agent has no way to librarian at all, the agent reads the text by its
lines; switching raw downloads off (`files.download_max_bytes: 0`) takes the command out
of the answer.

**The script says "librarian does not know who is asking", or the command fails with HTTP 401.**
The request reached librarian with no identity it knows. Where agents have keys, the
sandbox needs `LIBRARIAN_KEY`. Where a platform signs the agent's requests (Agent
Substrate), it signs the ones to the hosts in the agent's egress policy: the address has to
be the same host the agent's tools are set up with. Behind a gateway that holds one key for
every agent (LiteLLM), code beside an agent has no identity of its own, and only the tools
work.

**`lines` or `find` came back with the whole answer and a warning.**
The answer was not a text: it has fields, and they are for `select`. Where the API can give
the content as text, ask for it with `accept` (for a file on GitHub,
`application/vnd.github.raw`) and use `lines` and `find` on that.

**A file from GitHub arrives base64-encoded, and the agent cannot read it.**
That is how GitHub's JSON holds a file. Ask for the file as text: `execute` with
`"accept": "application/vnd.github.raw"` (and `application/vnd.github.diff` for a pull request
or a commit as a diff). `accept` takes one media type and sends it as the request's `Accept`
header in place of `application/json`. Do not add an `Accept` parameter to the operation in
the registry for this: an entry learned from a spec is rewritten when the spec changes.
An API that does not have the media type says so in its own words (GitHub: HTTP 415,
"Unsupported 'Accept' header").

**`execute` answers "The answer is not text ...", with no data.**
The API answered with something that is not text: an image, an archive, a font (librarian
goes by a NUL byte in the answer, which text does not hold). Read as text it would be
unreadable, by the megabyte, so it is not passed on; the message names its type and size. If
the API can give the same thing as text, ask for that with `accept`.

**`capabilities` lists fewer operations than an API has, and the answer has a `note`.**
The answer would have been larger than `capabilities_max_bytes` (16,000 bytes of JSON), so
its lists of operations were cut: `capabilities` is the first thing an agent asks, all of it
goes into the agent's context, and with a few large APIs it was tens of thousands of tokens.
Nothing is lost: every API is still there with `total_read_operations` and
`total_write_operations`, and the note says how to see the rest. `capabilities` with `api`
(an id from the answer) gives that API alone, and with a query its operations that fit. With
a query and no `api`, the API that fits the words best keeps its matches. Past a few dozen
APIs the later ones are named only by id, in `more_apis`. To get more in one answer, raise
the setting (`0`: no limit), keeping in mind what the agents' clients do with a large tool
result: Claude Code warns above 10,000 tokens and puts text above 50,000 characters into a
file, and over MCP the answer arrives as text of about 1.7 times its JSON size.

**An agent sends a body the API refuses, or says it does not know what a body takes.**
`capabilities` with `api` and `operation` answers with the fields of that operation's body,
as the API's description has them. Where it answers `"body": true` instead, librarian does not
know them. Either the API was learned before 0.23: have its description read again with
*Re-check now* on the console's API page or `librarian registry recheck <api>` (for an
approved API an approver then takes the update). Or it was learned from documentation pages,
or its description does not say: write the fields into the entry by hand
([format](registry.md)).

**An API refuses a write with "invalid JSON", "unsupported content type" or a missing field
that was in the body.**
The API takes its bodies as a form, not as JSON, and its entry does not say so (it was learned
before 0.23.1, or from documentation pages). Have the description read again (*Re-check now*),
or set it by hand on the operation: `body: {encoding: form}`, with `lists: brackets` for an
API that writes lists as `tag[0]=a` ([format](registry.md)). `capabilities` with `api` and
`operation` then answers `"sent_as": "form"`, and the approval page shows the fields as they
are sent.

**An agent's MCP client warned about `capabilities`, or put its answer into a file (0.22.1 and earlier).**
The same cause, before there was a limit: have the agent give a query, or upgrade.

**"cannot save API ...: librarian has no database and cannot write to its registry folder".**
Onboarding, an approval or any other change has to be kept somewhere. Without `database_url`
that is the registry folder, and it is mounted read-only here (a ConfigMap, a checkout). Set
`database_url` (the chart and the quickstart do), or `registry_overlay_dir` to a folder
librarian can write to.

**An agent keeps asking `write_status`, or gives up before the approval arrives.**
Have it ask once with `wait_seconds` (e.g. 45): the call answers when the write has ended, or
after that time with where it stands. librarian waits at most `mcp_max_wait_seconds` (50);
keep that under the request timeout of the MCP client and of any gateway in between, or the
call fails there first.

**"operation ... is not a read" / "is not enabled for writes"**
Reads only run operations classified as reads (GET, or reviewed). Writes need a verified entry,
`writable: true` on the operation, a `write_auth` credential, and the caller's `write_apis`.
When the entry is verified and only the enabling or the write credential is missing, the agent
gets `write_not_enabled` instead and the approvers are asked: the card (Slack) and the console's
waiting list lead to a page with Enable or Decline. "approvers declined to enable it" means
someone declined within the last week; the console's API page can still enable it.

**"invalid plan: ..."**
The plan itself is not well formed; the words after it say where (`steps.1.args.repo`) and
what. A step needs an `id` (lower case letters, digits, `-` and `_`, starting with a letter)
and an `operation`. A reference is written `{"$from": "<step id>.<field>"}`, as the whole
value, and can only name a step that comes before it. After the step id come field names
(letters, digits, `-` and `_`) and positions in a list, separated by dots: `pull.head.sha`,
`files.0.sha`.

**"step 3 (commit): ..."** (when asking for a plan)
That step would be refused as a write on its own, for the reason given: fix it and ask
again. Nobody was asked to approve anything. "the argument ... must be given in the plan
itself" means the agent's limits restrict that argument, so its value has to be written in
the plan instead of being taken from an earlier step. "is a DELETE: what it deletes has to
be written in the plan itself" means a DELETE step used `$from`: an approver has to see what
is removed, so write the value in, or ask for the delete on its own once the id is known.

**"plan stopped: step 3 of 5 (commit) ..."**
The plan was approved and ended at that step. What follows says why, and which steps were
made before it; nothing is undone, and the steps after it were not sent. `write_status`
gives each step's state and answer.
- *did not succeed: HTTP 422. The API said: ...*: the API refused that step, and that is its
  reason in its own words (from 0.25; before that only the status was quoted, and the reason
  was in the step's result and in the audit record). Its whole answer is in the step's
  result. For a commit flow, *Update is not a fast forward* means the branch moved after the
  plan was written: read the branch again and ask for a new plan.
- *could not be prepared: what step 'blob' answered has no 'sha'*: an earlier step did not
  answer what a reference expected. Look at that step's answer and correct the reference.
- *is no longer allowed: ...*: checked again just before it was sent, the step would be
  refused: a value filled in from an earlier answer is not a valid argument, or the
  operation was disabled or suspended after the plan was approved.
- *got no answer from ...: ... It was not sent*: nothing left librarian for that step.
- *... It may have reached ...*: the request went out and no answer came back; the step's
  state is `unknown`. Read the resource before asking for anything again.
- *interrupted: librarian stopped during this plan*: the replica running it was stopped. The
  note says how many steps had answered and which one may or may not have arrived.

To finish a stopped plan, ask for a new one with the steps that are left, writing in the
values the steps already made returned (they are in `write_status`).

**"a plan of 12 writes is more than ... may make here in a minute"**
A plan counts against the write rate limit as as many writes as it has steps, so one with
more steps than `writes.rate_limit_per_minute` (10 by default) can never be accepted. Split
it, or raise the limit. "write rate limit exceeded ... (a plan of 5 writes counts as 5)" is
the ordinary case: the agent has made other writes in the last minute; ask again shortly.

**"path argument ... is not a valid path segment"**
Path arguments are single segments: no `/`, `.` or `..`. A parameter that is a file path or a git
ref can carry `allow_slash: true` (inferred when the API is learned, or *Allow slashes* on the
console's API page, which lands in the entry's review); segments are still checked.

**A plain-language request comes back `partial`.**
The planner hit `fetch_timeout_seconds` (default 100 s) and returned the calls it had made. Narrow
the request, or raise the budget while keeping it below the caller's own timeout.

**"operation ... is suspended until reviewed"**
librarian held it back: it was learned from docs or model knowledge and kept failing, or the API
changed under an approved entry. Approve the update librarian found (the console lists it
under *Waiting*), or, after checking by hand, clear the suspension on the API's page or with
`librarian registry clear <api> <operation>`.

**"... gave no answer: ..."**
The API could not be reached, or did not finish answering; the words after the colon say which:
it could not be reached (with the reason when there is one: the name did not resolve, the
connection was refused, its TLS certificate was not accepted), it did not answer in time, the
connection broke, or librarian has too many calls to it in progress. Nothing is wrong with the
request. For a read, try again later. For a write the message ends one of two ways:
- *The write was not sent*: nothing left librarian. It is safe to ask again.
- *The write may have reached it*: the request went out and no answer came back. Read the
  resource first to see whether the change was made, and use an `idempotency_key` so a repeat
  cannot be sent twice.

One request to an API (connecting, sending and reading the whole answer) may take at most twice
`request_timeout_seconds` (so a minute by default), however slowly the answer trickles in.
librarian's log has the HTTP client's own words for the failure, under `got no answer`.

**A write is `failed` with "interrupted".**
The replica that was sending it stopped before it had an answer (a rollout, a crash), so nobody
knows whether the write was made. librarian closes such a write after fifteen minutes (ten
times `request_timeout_seconds` when that is longer), says so, and never sends it again by
itself. Check the resource, then ask again if it is needed.

**JSON from an API arrives as text, or a number arrives as `null`.**
An answer is passed on as data only when everything after librarian can handle it. JSON nested
more than 100 levels deep, JSON cut off at `max_response_bytes`, and anything that does not
parse are passed on as text. `NaN` and `Infinity`, which are not JSON, become `null`.

**An answer contains `[redacted]`.**
The API sent back the credential librarian called it with (an echo endpoint, a link that repeats
the query string, an error that quotes the key), and librarian removed it: agents never get a
key. Nothing else in the answer is changed. If ordinary data is affected, the stored credential
is a word that also occurs in the data; values shorter than six characters are never replaced.

**"... contains a line break or another character that cannot be sent in an HTTP header"**
The stored key has a line break (or a character outside ASCII) in the middle of it, typically
two lines pasted as one value. Store it again: on the credential page, or in the secret store
librarian reads. Whitespace around a key, such as the line break at the end of a file, is
ignored and needs no fixing.

**A task stays in `TASK_STATE_AUTH_REQUIRED`.**
It is waiting for a person: a key to add, or a write to approve. The link is in Slack (or in the
log with the default `log` notifier). The task resumes by itself; agents poll with `GetTask`.

**Numbers come back as `2529.0` over A2A.**
A2A carries JSON numbers as floating point. Over MCP they arrive as written (`2529`).

**MCP calls get HTTP 421 (older versions).**
Fixed in 0.7.0. If you restrict hosts with `mcp_allowed_hosts`, include the name clients use
(e.g. `librarian.librarian.svc:8080`).

**"... did not issue a token" / "... is not installed on ..." / "... may not assume ..."**
The API's authentication makes a credential for each call (`oauth2_client`, `github_app`,
`aws_sigv4`) and making one failed in a way a new key would not fix, so no approver is asked
for one. The message says what to change, in the console under the API's *Authentication*:
- *the token endpoint did not issue a token (HTTP 400, invalid_scope)*: the scopes or the
  audience are not what the provider expects for this client.
- *the GitHub App is not installed on owner/repo*: install the App there, or the agent has no
  business in that repository.
- *this operation names no repository or organisation*: operations such as `/user` or search
  cannot tell librarian whose installation to use; set `installation_id`.
- *librarian may not assume arn:... (AccessDenied)*: the role's trust policy must name
  librarian's own role, and librarian's role must be allowed `sts:AssumeRole` on it.
- *librarian has no AWS identity to sign with*: its pod has no role (IRSA or Pod Identity).
- *refused ... (HTTP 401) although the credential was made for it a moment ago*: the token
  was issued but the API does not accept it: a missing scope, the wrong audience, a permission
  the App does not have.

A refused client secret or App private key is different: that is asked for like any key
("the token endpoint refused the client id and secret", "the GitHub App's private key is not
usable"). A private key pasted on one line is fine; librarian restores its line breaks.

**Was a key ever stored where it should not be?**
`librarian doctor` compares every credential in the secret store with every row of the database
and every line of the audit file, in each form a credential can take there, and names what it
finds by the secret's reference; it never prints a credential. Versions before 0.20 could
store one (an API that sent its key back in the answer to a write; an error that quoted a key
stored with a line break), so run it once after upgrading:

```bash
kubectl -n librarian exec deploy/librarian -- librarian doctor
# demo/write is stored in librarian_documents approval/5027a47b... (data)
kubectl -n librarian exec deploy/librarian -- librarian doctor --redact   # replaces the copies
```

A credential that was found was readable by whoever can read that table: replace it at the
API. `--redact` then removes the copies from the database (backups and write-ahead logs made
before keep theirs). The audit file is only reported, since librarian appends to it while it
runs. The command also lists stored credentials that cannot be used (a line break inside), and
exits 1 while anything is left to do.

## Files and sandboxes

Code beside an agent moves files over `/v1/uploads`, `/v1/plan` and `/v1/raw`
([Files, for code beside an agent](../README.md#files-for-code-beside-an-agent)), and
hands one download to code that holds no key with a link from `/v1/links`
([A link for one download](../README.md#a-link-for-one-download)).

**A script gets "server returned error: HTTP/1.1 403 Forbidden" and nothing else.**
That is busybox `wget`: it reads nothing of an answer that is not a success. Add
`?status=200` to the URL and the answer comes as HTTP 200 with librarian's reason in the
body and the real status in the header `X-Librarian-Http-Status` (`wget -S` prints it). The
skill's scripts do this. HTTP 401 is the exception: it is said before these routes, and
means what it means for a tool call (the agent's key, or its platform's token).

**A script in a kagent sandbox gets HTTP 401, while the agent's tools work.**
Its request carried no `Authorization` header. On Agent Substrate the gateway puts the
agent's token in place of that header and leaves a request without one unsigned. Send the
header with any value (`--header 'Authorization: Bearer x'`); the skill's scripts do.

**An uploaded image or archive arrives shorter than it was, or as text.**
busybox `wget --post-file` sends the file as a string and stops at its first zero byte.
Send it base64-encoded to `/v1/uploads?encoding=base64` (the skill's `upload.sh` does), and
compare the answer's `sha256` with the file's own.

**"this wget cannot send a file (--post-file)"**
The sandbox has a busybox older than 1.31. Use an image with a newer one, or with GNU
`wget`.

**"there is no upload ... of yours"**
The upload's time ran out (`files.upload_keep_minutes` after it was made, unless a write
named it), it was made by another agent, or the id is wrong. Upload the file again.

**"upload ... is not text; name it with "as": "base64""**
The file is not UTF-8 text or has a zero byte in it. It can go only where the API takes
base64: `{"$upload": "<id>", "as": "base64"}`, with whatever field tells the API so (for a
GitHub blob, `"encoding": "base64"`).

**"... has ... bytes of uploads waiting already"**
The agent reached `files.upload_kept_bytes`. Uploads go when their time is up; one that a
waiting write names stays until that write can no longer be approved. Decide the waiting
writes, or raise the setting.

**"... sent this download on to codeload.github.com, which the operation does not name"**
The API answered the download with a redirect to another host, and librarian follows a
redirect only within the API's own. An approver names the host for that one operation: on
the console, the API's page, search for the operation, *where a download may come from*
(or `redirect_hosts` in the entry). For GitHub's `repos_download-tarball-archive` and
`repos_download-zipball-archive` the host is `codeload.github.com`.

**"the answer is larger than ... bytes (files.download_max_bytes)"**
A raw download is passed on whole or not at all. Raise the setting, with the memory in
mind: two downloads are held at a time, each about twice its size while it arrives.

**HTTP 503, "2 downloads are being passed on already".**
A third raw download waited a minute for its turn. Try again; if it keeps happening, the
downloads are large or their callers slow.

**`/v1/raw` answers 409 with `credential_pending`.**
The API refused the key (HTTP 401) or has none yet, and the approvers were asked for one,
as for a tool call. Run the script again once it is there.

**"links are switched off here (files.link_minutes is 0)", with HTTP 404.**
There are no links until a person sets `files.link_minutes` to the minutes a link is good
for (1 to 60). They are off by default because a link hands a read to whoever holds it.
"raw downloads are switched off here" on the same routes means `files.download_max_bytes`
is `0`: a link is a raw download.

**A link answers HTTP 410.**
"this link was used already": a link is good for one collection, and the first one used it
up whatever came of it, also one that was refused, or one made by a program that follows
links before a person does (a chat that previews them). "this link's time was over at
...": it was collected later than `files.link_minutes` after it was made. Either way the
agent asks for a new link (`link.sh`, or `POST /v1/links`).

**A link answers HTTP 404, "there is no such link".**
The token is not one librarian made: the link was cut short or changed on the way (quote
it in a shell: `wget -q -O FILE '<link>'`). Or its time was over more than an hour ago,
after which a link is forgotten.

**A link is collected and the file is empty, or `wget` says only "server returned error".**
The download was refused, and `wget` does not show why. The link is used up, so collecting
again answers 410. Why is on the Activity page: the row *Link collected* of that agent
has the status, and librarian's reason where the refusal was its own (a rule, an answer
larger than `files.download_max_bytes`). A status with no reason beside it is the API's
own answer, passed on. To have a collector told, add `?status=200` to the
link: the answer then comes as HTTP 200 with the reason in the body and the real status in
`X-Librarian-Http-Status`.

**HTTP 429, "... has 20 links waiting to be collected already".**
An agent may have 20 links that were neither collected nor ran out. One is free again
when it has been collected or its time is over: the agent is asking for links nobody
collects, or `files.link_minutes` is longer than its work needs.

**"feeds are switched off here (files.feed_minutes is 0)", or "no feed is made for ...".**
There are no feeds until a person sets `files.feed_minutes` (1 to 120), and a feed is
made only for an API listed in `files.feed_apis`, by the id of its registry entry. Both
are off by default because a feed hands an API's reads to whoever holds it.

**Through a feed: HTTP 404, "... has no read at this address that librarian knows of".**
A feed passes on the reads its API's entry holds and nothing else. The client asked for a
path that fits none of the entry's operations (a GET whose access is `read`): add the
operation to the entry, with its path as the registry's client sends it. HTTP 403 with
"refused:" is the agent's own rules, as for any read of that agent. HTTP 429 or "rate
limit" in the middle of a restore: the client's requests counted against the agent's
`rate_limit_per_minute`; raise it, or restore again once the minute is over.

**A package manager reads the index through a feed and then goes to the API itself.**
The index named an address the feed did not replace. A feed replaces the API's own
address (the entry's `base_url`) in JSON, XML and text up to 5 MB: where the registry
names another host for its packages, that host needs an entry and a feed of its own, or,
where it is only sent on to for the download, the operation has to name it as a host a
download may come from.

**A feed answers HTTP 410.**
Its time is over ("this feed's time was over at ..."), or its API was taken out of
`files.feed_apis`. The agent asks for a new one (`feed.sh`, or `POST /v1/feeds`).

**A link answers HTTP 401, or HTTP 405.**
Only a GET collects a link, and only a GET is answered without a key. A HEAD or a POST
(a link checker, `curl -I`) is not a collection, and uses nothing up. If a GET is answered
401, the answer is not librarian's: something in front of it asks for a key of its own.

**`github-push.sh` says "nothing changed", or sends files nobody edited.**
It compares the folder with what `github-snapshot.sh` recorded in `.librarian/manifest`:
every regular file under the folder counts, so a build's output or an editor's backup
files are changes too. Build elsewhere, or delete them first. A changed mode alone and a
symbolic link are not sent.

**An approved push fails at its last step with "Update is not a fast forward".**
The branch moved after the snapshot was taken. Take a new snapshot, apply the change
again and push: the script never forces a branch.

## Learning APIs

**Calls return 401, or empty lists for private data, and no credential request appears.**
The API's spec declared no authentication (GitHub's does), so the entry says `none`. Since
0.12.1 librarian asks the model what the API uses when it learns it, and again on the first
401; if it can't tell, the console (APIs → the API → Authentication) lets you choose, and the
learned-API Slack notice says so. The next call then asks for a key.

**`fetch` fails with "the model declined this request (content filter)".**
A refusal by the model, usually a false positive on wording like "authenticated" or
"private". Rephrase, call the operation directly with `execute`, or set `fallback_model` so
librarian tries another model once. The audit log has a `model_refused` event.

**"no OpenAPI document found at well-known paths".**
Give the spec (`spec_url`) or a docs page (`docs_url` + `base_url`). With a `model` set, librarian
also looks for docs itself, and searches the web if `learning.search.provider` is set.

**"... needs a model".**
Learning from documentation, or from model knowledge, needs `model`.

**"Web search needs an Anthropic model ..." / "the model answered without searching".**
Through LiteLLM, web search only works with `model_api: anthropic`. With the OpenAI formats the
gateway refuses or silently drops the search; librarian refuses rather than use an answer from
memory. Or use `learning.search.provider: searxng` / `brave`.

**An internal API can't be reached: "... resolves to non-public address(es) ...".**
By default librarian only learns and calls public addresses, because any agent can point it at a
URL. List the domains agents may learn in `internal_hosts` (e.g. `["*.internal.example.com"]`);
`allow_private_networks: true` allows every private address and is for a laptop.

**Learned APIs disappear after a restart.**
With Postgres they are stored there. Without a database they are files on the pod's volume
(`/data/registry`): keep `persistence.enabled: true`.

## Slack

**Nothing is posted.** Check the log for `slack chat.postMessage error: <code>`:
- `invalid_auth` / `not_authed`: the bot token is wrong (`LIBRARIAN_NOTIFIER__SLACK__BOT_TOKEN`).
- `channel_not_found` / `not_in_channel`: a private channel; `/invite @librarian` there.

**Cards stay "pending" after a decision.**
Fixed in 0.8.1: upgrade.

**Nobody is @mentioned.**
`notifier.slack.approver_group` (or an entry's `owners.approver_group`) must be the user group's
**ID** (`S...`), not its handle. It is optional: without it cards still post.

**The channel fills with "ran ... under a standing grant" cards.**
Each write made under a grant posts one; a plan made under a grant posts one for the whole
plan, so have the agent send a flow as a plan. `writes.announce_grants: false`
(chart: `config.writes.announce_grants`) stops the post for every grant; the console's Grants
page turns notices off per grant. Every use stays in the audit log and on the Activity page.

**Saving the bot token with `read -rs` prints an error.**
Non-interactive shells (an editor's or assistant's `!` command runner) have no terminal to read
from. Save tokens from a real terminal, or write the file with your password manager's CLI.

## Sign-in and approvals

**A person got two messages asking them to sign in to the same API, or their agent kept
waiting after they had signed in.**
Before 0.25.1 each replica knew only the sign-ins asked for through itself. An agent's calls
reach different replicas, so the person got one message per replica, and signing in with one
link did not release what waited on the other until that link was used too or the wait ran
out (15 minutes). A replica that restarted asked again as well. Upgrade: one sign-in waits per
person and API, and signing in releases every request that waited for it.

**An agent keeps getting `consent_pending`, but the person has no link that works.**
A sign-in link is good for 30 minutes. Before 0.25.1 a link nobody used was not replaced: a
request over MCP joined the old sign-in, no new message went out, and the old link said it
was no longer valid, until librarian restarted. Upgrade: the next request after the half hour
sends the person a new link.

**The approvers got two cards for the key of one API.**
Before 0.25.1 two replicas asked for the same key at the same moment each opened a request
(an agent's first two calls to an API, sent side by side). Adding the key on one card left
the task behind the other waiting. Upgrade; until then, answer both cards.

**The browser tab shows the identity provider's icon instead of librarian's.**
Fixed in 0.13.1: the pages now serve their own icon. Before that, the sign-in redirect made the
browser cache the provider's icon for librarian's address; reload the page after upgrading.

**"Only ... can approve this write." / "Only members of ... can approve credential requests."**
Approvals follow `writes.approvers`; adding keys needs the approver group. The group is
`approvers.group` (the chart's `oauth2Proxy.approverGroup`), as your identity provider names it
in the `groups` claim (oauth2-proxy `--oidc-groups-claim` if it is named differently; Entra ID
sends group object ids, and only when the app registration's *groupMembershipClaims* is set).
The Slack user group (`notifier.slack.approver_group`) is who gets pinged, not who may decide.
If the message names the right group and you are in it, the proxy is not forwarding the
claim: check the groups header the pod receives. Before 0.18.2 the page compared your groups
with the Slack group and said "members of None" when there was none; upgrade.

**GitHub answers 403 "Resource protected by organization SAML enforcement".**
The token is fine but not authorized for an organization that enforces SAML single sign-on.
On GitHub open the token's settings and use *Configure SSO* for that organization, then retry.
Since 0.19.1 the write's error and the credential page say so.

**"the credential is valid but lacks permission" near the top of every hour (GitHub).**
That was a rate limit, not a permission problem: a token shared with another consumer runs
out of its hourly core limit, and GitHub answers 403 with `X-RateLimit-Remaining: 0`. Since
0.19.1 librarian reports it as rate limiting, with the reset time, in the error and in the audit
record (`rate limited by the API: ...`); the audit record's `upstream` field keeps the API's
own message. Give librarian its own token, or raise the limit (a GitHub App gets its own).

**A retried write ran twice / opened a second approval.**
Before 0.19.1 an `idempotency_key` was matched in one pod's memory only; with two replicas a
retry on the other pod sent the write again, and grant or automatic writes were never matched.
Upgrade; the key is now kept in the database with the write.

**"Allow similar" works for some writes and not others, a revoked grant still ran, or the
console lists different grants and waiting writes each time it is reloaded.**
Before 0.24.1 each replica read the grants from the database only when it started, and listed
only the waiting writes it knew itself. With two replicas a grant counted only on the pod the
approver's browser had reached; a revoke stopped only that pod, and the other one, the next
time it used the grant, wrote it back as active; a cap on uses was a cap per pod. Upgrade.
Then open the Grants page with *Include revoked and expired*: a grant you revoked earlier may
be active again. Revoke it once more; it now holds on every replica.

**An approval page says "Nothing could be compared".**
The write's entry says how to read what is there now (`compare`), and the read did not give
the page what it needs. The page says which: a value the read needs comes from an earlier
step of the plan (it is not known before the plan runs); the API refused the read (its words
are quoted; with a key for reading that may not see that repository, give it access); the
API took more than eight seconds; or the answer was larger than `max_response_bytes` (2 MB by
default: about ten thousand files of a GitHub tree; raise it for larger repositories). The
write itself is not affected: the page shows the request as always.

**A plan waits for a person although the agent has a grant.**
A plan is made without asking only when a grant (or automatic approval) covers every one of
its writes. Look at the Grants page: is each of the plan's operations named in a grant of
that agent, with uses left for all of them today? An argument the grant keeps fixed has to be
written in the plan with that value, not taken from an earlier step. The Grants page says
which of its writes an argument is kept fixed in: a grant made from a plan for one branch or
one pull request does not cover the next one, unless that argument was unticked when it was
given. A plan with a DELETE always waits. Before 0.25 every plan waited, whatever was
granted: approve one such plan with *Approve and allow similar plans*, or give the grant
ahead of time from the Grants page.

**A DELETE that a grant in the config file covered now waits for a person.**
Since 0.25 no grant covers a DELETE, as the documentation always said; the config file was the
one way around it. Approve each one, or let the agent do the cleanup another way.

**Automatic approval ran more often than its daily cap.**
Before 0.24.1 the day's count was dropped whenever a replica tidied up its rate limits, which
it does every 500 calls it counts: on a busy deployment the cap never came into effect.
Upgrade; the count is kept for the day, once for all replicas.

**Two approval cards for one write.**
Before 0.24.1 a write asked for again through another replica, with no `idempotency_key`,
opened a second approval; approving both sent the write twice. Upgrade: the request waits
once, whichever replica is asked.

**"no one can approve: ... (approvers.group)"** when an agent asks to write.
The agent has no `owner` (or acts for no one) and no approver group is configured, so nobody
could ever approve: set `approvers.group`, or give the agent an owner who signs in.

**Approval pages show "executed by link holder".**
`approvers.mode: token` (local mode): whoever has the link decides, so no name is known. In a
deployment enable oauth2-proxy (`oauth2Proxy.enabled`), which records the signed-in person.

## The record repository (GitHub App)

**A decision was made, but the repository has no commit for it.**
The decision is in effect regardless: the database decides, the repository is only written to.
The console's overview lists APIs whose record is behind, and the API's page says why and
offers *Write it now*; librarian also retries by itself. The usual reasons:

- *"takes no direct commits to main ... refused to merge"*: a rule requires pull requests and
  also something the App cannot give (an approving review, a status check). Add the App to the
  rule's bypass list, or merge the pull request librarian opened by hand.
- *"Resource not accessible by integration"*: the App lacks **Contents: write** (and **Pull
  requests: write** for the fallback), or is not installed on the repository.
- GitHub was unreachable: nothing to do, the next retry writes it.

**I edited a file in the repository (or merged a pull request there) and nothing changed.**
By design since 0.20: librarian writes the record and never reads it back. Make the change in
the console.

**"<id>.yaml changed on disk, but decisions were made about this API in librarian".**
A registry file differs from the database's entry and people have decided things about that API
in librarian, so the database wins. If the file is what you want, forget the API in the console:
the file is imported afresh. If the directory is a git-sync checkout of the record repository,
switch `registry.gitSync` off: librarian's own commits arrive there a moment late.

**After upgrading to 0.20 some APIs are missing.**
The registry directory was not there when 0.20 first started (git-sync switched off in the same
upgrade), so nothing was imported. The entries are still in the repository:
`kubectl exec deploy/librarian -c librarian -- librarian registry restore --config /etc/librarian/config.yaml`.

**`github-app create` says the account is not found, or the name is taken.**
Check `--repo owner/name`; pick another name with `--name`.

**"the GitHub App is not installed on owner/repo".**
Install it (github.com/apps/<app>/installations/new) on that repo. `librarian github-app check
--repo ... --app-id ... --key-file ...` confirms access.

**git-sync can't clone, or prints its usage; writing the record fails with "not found".**
`kubectl logs deploy/librarian -c git-sync` (when `registry.gitSync` is on). The repo must exist **with at least one commit**
(an empty repo has no branch) and the App must be installed on it. Give it its first commit as
the App: `librarian github-app init-repo --repo acme/api-registry --app-id ... --key-file ...`
(or `github-app create --init-repo` from the start). That creates `main`, so it works unless a
ruleset restricts creating the default branch; if it reports a rule violation, make the first
commit as a person or exclude the App from the rule for a moment.

## Agent Substrate and kagent

An agent's call is refused before it reaches any API. kagent only shows that discovering the
tools failed ("Forbidden", "Unauthorized") and runs the agent without them, so look in
librarian's log, which says why: `refused a Substrate caller (HTTP 403): ...`. The reasons:

**401 "actor token was not issued for librarian (audience 'librarian')".**
The gateway minted the token for another audience. The `RemoteMCPServer` (or the actor's
`EgressPolicy`) must list librarian's `substrate.audience` under `actorJwt.audiences`.

**401 "actor token cannot be used to look up its agent: add 'kagent-agent-info' to the audiences".**
With `substrate.kagent_url` set, the same token is shown to kagent to learn which Agent the actor
is, and kagent only accepts tokens that carry that audience. The chart's `RemoteMCPServer`
includes it; add it to one you wrote yourself.

**401 "actor token is from an untrusted issuer".**
`substrate.issuer` must equal the token's `iss` exactly: Substrate's `actorJWT.issuer`, by default
`https://idp.<namespace Substrate is installed in>.svc`.

**401 "kagent does not recognise this actor as a current agent session".**
The session is obsolete or its Agent was deleted or recreated. A new session works.

**403 "agent 'payments/release-notes' is not allowed to use librarian: no rule under
substrate.rules matches it".**
Add a rule for it, or a catch-all `- match: {}` as the last rule. The name in the message is what
to match on (`namespace` / `name`).

**503 "cannot verify actor tokens right now".**
librarian could not fetch the issuer's signing keys. From librarian's pod,
`https://idp.ate-system.svc/.well-known/openid-configuration` must answer, and its certificate
must verify against `substrate.ca_file`. With the chart, check the pod has the `substrate-ca`
volume and that a ClusterTrustBundle for the signer exists:
`kubectl get clustertrustbundles -l podcert.ate.dev/canarying=live`.

**503 "cannot look up the agent behind this actor right now".**
librarian could not reach kagent's controller at `substrate.kagent_url` (default
`http://kagent-controller.kagent.svc:8083`), or a NetworkPolicy drops the connection.

**The agent has no librarian tools, and librarian's log shows no request from it at all.**
The call never left the sandbox. The agent runtime's log (the worker pod, e.g.
`kubectl -n kagent logs deploy/kagent-default`) says `failed to list MCP tools`:
- `lookup librarian.librarian.svc ... server misbehaving`: the `RemoteMCPServer`'s URL uses a
  short service name. A sandbox's DNS answers only for the exact hostnames in the actor's egress
  policy, without search domains: use `<service>.<namespace>.svc.cluster.local` (the chart does,
  since 0.20; set `substrate.clusterDomain` if your cluster's domain differs).
- a timeout: raise the `RemoteMCPServer`'s `timeout` (kagent's default is 30 seconds).
Also check the Agent's conditions (`kubectl describe agent <name>`): the `RemoteMCPServer` must be
in a namespace kagent watches, and its `allowedNamespaces` must admit the agent's namespace. The
agent discovers the tools at run time, so kagent's tool picker never lists them.

**Calls work but everything is recorded as one caller per session, or grants never apply.**
`substrate.kagent_url` is not set, so the caller is the actor (one session) instead of the Agent.

**The agent says a write is pending and the conversation ends there.**
Nothing can wake a kagent session when the approval arrives. Either ask the agent again later
("how does that write stand?": it calls `write_status`), or have it wait in the same turn:
`write_status` with `wait_seconds`. The write itself does not need the agent: librarian makes
it once it is approved.

**kagent shows "input required" for a librarian tool call.**
The Agent's binding of that tool has `requireApproval: true`: kagent holds the call for the
person in the conversation, before librarian is asked at all. Answer it in kagent's UI (the
`kagent` CLI cannot). librarian's own approval, by the approver its policy names, comes after.

## agentgateway

**An MCP client gets "failed to send message" for a large read.**
See `too_large` under [Agents and calls](#agents-and-calls): librarian does not send results
that large any more. On 0.21 or earlier, ask for less with `select`, or raise the gateway's
`frontendPolicies.http.maxBufferSize`.

**The agent card names librarian's own address, not the gateway's.**
The A2A route lacks `policies: {a2a: {}}` (standalone), or the route's backend is the plain
Service instead of the `AgentgatewayBackend` with `a2a` (Kubernetes; the chart's
`agentgateway.enabled` creates it).

**People signed in by the gateway are refused by librarian (401).**
The gateway's `mcpAuthentication` accepted the token, and librarian checks the same token
again: `principals.issuers` must name the same issuer, with the audience the token carries
and a `jwks_url` librarian can reach. The message says which check failed.

**Every call through the gateway is refused (401 "unauthorized").**
Nothing put a key librarian knows into `Authorization`. Either the agent sends its own
(`callers`), or the gateway adds one (`backendAuth`) and a caller for the gateway exists.

## Kubernetes

**git-sync init container in `Init:CrashLoopBackOff`, printing its usage or
`strconv.ParseInt: parsing "9.87654321e+08"`.**
Chart versions before 0.11.2 rendered a numeric `githubApp.installationId` (or `appId`) from a
values file in scientific notation. Upgrade the chart, or quote the ids: `installationId: "987654321"`.

**The pod crashes with `port ... unable to parse string as an integer ... 'tcp://...'`.**
Kubernetes put `LIBRARIAN_PORT=tcp://...` into the pod for a Service named `librarian`, which
collides with librarian's settings. Fixed in 0.10.0 (the chart sets `enableServiceLinks: false`,
and librarian ignores such a value). Without the chart, set `enableServiceLinks: false`.

**Crash at start: `connect() got an unexpected keyword argument 'sslmode'`.**
The database driver is asyncpg, which takes `ssl=require` rather than `psql`'s `sslmode=require`.
librarian translates `sslmode` since 0.11.2; on earlier versions change the URL to `?ssl=require`.

**Requests fail with `connection is closed` after a database failover or restart.**
Fixed in 0.10.0 (connections are checked before use). Also make sure the URL is the writer
endpoint: read replicas are not supported.

**"replicas=N needs a shared database / a shared secret store".**
With more than one replica, set `LIBRARIAN_DATABASE_URL` (Postgres) and
`secrets_backend: aws` ([deploy.md, Replicas](deploy.md#replicas)).

**Helm says "replicaCount > 1: set persistence.enabled=false ...".**
Replicas need no volume ([deploy.md, Replicas](deploy.md#replicas)).

**The pod can't write keys to Secrets Manager: `AccessDeniedException`.**
The pod's role needs the policy in [deploy.md, step 4](deploy.md#4-where-keys-are-stored),
scoped to your `aws_secrets.prefix`.

**Secrets Manager calls fail with "not authorized to perform sts:AssumeRoleWithWebIdentity"
or use the node's role.** The role's trust policy must name the service account exactly:
`system:serviceaccount:<namespace>:<service account>` (`librarian:librarian` with the guide's
names), and `serviceAccount.annotations` must carry the role ARN. Restart the pods after
fixing either.

**A config value seems ignored.**
Environment variables (`LIBRARIAN_...`, nested with `__`) override the config file. In YAML,
quote `"off"`, `"on"`, `"yes"` and `"no"`: unquoted they are true/false.
