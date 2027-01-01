---
name: librarian
description: Use web APIs through librarian's tools (capabilities, execute, fetch, write, write_plan, write_status, enable_status, onboard) instead of calling them yourself. Use when a task needs data from an HTTP API or a change in one (Jira, GitHub, an internal service); when a librarian tool answers pending_approval, credential_pending, consent_pending, write_not_enabled or too_large; or when an API that librarian does not know yet has to be added.
license: Apache-2.0
---

# Using APIs through librarian

librarian holds the credentials and the rules. You never see a key and never call an API
yourself: you ask librarian, it checks its policy, makes the call, and gives you the answer
with where it came from. What it refuses, you cannot get another way, and should not try to.

## Reading

1. `capabilities` shows the APIs you may use and their read operations. Give it a `query` in
   a few words ("jira issue comments") to get the best matches first. Each operation names
   the arguments it takes in `args` (`team?` is one you may leave out) and says when it takes
   a `body`, by the names of its first fields where the answer has room for them: use those
   names exactly, do not guess them.
   - With `api` (an API's id) it shows that API alone; add a `query` to get its operations
     that fit what you need. Use this once you know which API you want.
   - `total_read_operations` and `total_write_operations` say how many operations an API
     has. When its lists hold fewer, the answer was shortened to stay small and says so in
     `note`: do what the note says (`api`, and a `query`) instead of guessing an operation
     that is not listed. APIs named only in `more_apis` can be asked about the same way.
2. `execute` runs one read: `api`, `operation`, `args`.
   - Ask only for what you need: `select` takes dotted paths, and lists are followed, so
     `["issues.key", "issues.fields.summary"]` returns those two fields of every issue.
   - `status: "too_large"` means the answer was not sent because it would not have fitted.
     `outline` shows what is there, and `message` says how to get what you need of it. For
     an answer with fields: call `execute` again with `select` for the fields you need, or
     with arguments that narrow the request.
   - A text too large to hand over (a big file) you read where it matters, not whole.
     `find` gives the lines that contain a text, each with its number:
     `"find": "def refund"`. `lines` gives the lines you name, counted from 1:
     `"lines": [1180, 1260]`, or `"lines": [1180]` for as many as fit from there. `part`
     says which lines you have, how many the text has, and where to go on (`next_line`);
     read its `note`. Find first, then read around what you found. Where you have a shell
     and need the whole file, the `too_large` answer holds the command for it under
     `download` (see [Files](#files-do-not-type-them)): put the name of the file to keep
     it in where it says FILE, and run it as it is. Do not go to the API's own address.
   - More than one page: `max_pages` (up to 20).
   - Where an API can give the answer in another form than JSON, ask for it with `accept`,
     one media type. GitHub holds a file base64-encoded in its JSON, which is no use to you:
     `"accept": "application/vnd.github.raw"` gives the file as text, and
     `application/vnd.github.diff` a pull request or a commit as a diff. `data` is then that
     text, and `lines` and `find` work on it. Leave `accept` out when JSON is what you want.
     An answer that is not text (an image) is not handed over: `error` says what it was.
3. `fetch`, where you have it, answers a request in plain language by making the reads itself.
   It is slower than `execute`; use it when you do not know which operations to call.

Every answer carries `provenance`: which API and operation, the address, when. Say where a
fact came from when it matters.

## Changing something

- Which operation makes a change is in `capabilities` too: where you may ask for changes, an
  API lists its `write_operations`. `enabled: false` means nobody has allowed writes through
  that operation yet (see `write_not_enabled` below).
- `write` asks for one change: `api`, `operation`, `args`, `body`, and a `reason`. A person
  reads the reason before approving, so say in one sentence what you are doing and why.
- What goes in the `body`: ask `capabilities` with `api` and `operation`. It answers with
  every field of the body, its type, whether it is required and the values it takes. A
  name is the keys that lead to the field: `author.name` is `name` inside `author`. A type
  `list of string` wants a list; where `items` is a `list of object`, `items.price` is the
  `price` of each item: `{"items": [{"price": "..."}]}`. Do this before the write
  instead of guessing the fields: a person should not be asked to approve a body the API
  will refuse. `body: true` in that answer means the body's fields are not known to
  librarian; then use what you know of the API, and say so in the `reason`. (In a list of
  operations, `body: true` only means that the names had no room there: ask.)
- Always give `body` as an object of the fields, nested where a field is inside another.
  Where the API takes a form (`"sent_as": "form"`), librarian writes it as one: do not
  encode it yourself, and do not write names like `metadata[order]`.
- Several writes that belong together (a branch, a commit, a pull request) go in one
  `write_plan`: the person sees all of them and approves once, and librarian makes them in
  order. Where a later step needs what an earlier one returned, write
  `{"$from": "<step id>.<field>"}` as the value. Read what you need with `execute` first:
  only writes go in a plan. The first step that fails ends the plan and nothing is undone, so
  order the steps so that half a plan does no harm.
- `status: "executed"`: it is done. `how` says why it did not wait (`grant`: a person allowed
  writes like this before). A plan can come back like this too, with every step in `steps`:
  nobody had to be asked, because each of its writes was allowed already.
- `status: "pending_approval"`: a person has been asked. Call `write_status` once with the
  `approval` id and `wait_seconds` (45 is a good value): it answers as soon as the write has
  been made or refused. Still `pending` after that? Tell the user that it waits for approval,
  and that you can look again when they ask. Do not send the write again: the same request is
  already waiting, and a changed one would be a second request.
- `status: "write_not_enabled"`: nobody has allowed this operation for writing yet, and the
  approvers were asked. `enable_status` with the `enable_request` id says where that stands.
  When your task will need other operations of the same API too, name them in `also_needs`.
- For a plan, `write_status` lists every step: `made`, `failed`, `not sent`, or `unknown`.
  `note` says why a step failed, in the API's own words where it gave any, and the step's
  `result` holds its whole answer. A failure that says the resource changed meanwhile (a
  branch that moved) calls for reading it again and a new plan, not for the same plan again.
  `unknown` means the step may or may not have reached the API: read the state with
  `execute` before you send anything again.
- Something you may have to repeat (a retry after an error) gets an `idempotency_key` of your
  choosing: the same key never makes the same change twice.

## Files: do not type them

A file you type is a file you may shorten or get wrong, and you cannot type an image. Where
you have a shell (a sandbox), let code move files. The scripts for it are beside this file:
run them with `sh` (`sh <this folder>/upload.sh FILE`). They need `LIBRARIAN_URL` in the
environment: where librarian is served, which is the address of this tool server without
`/mcp`. Keep the files you work on where your sandbox keeps files between your turns.

- **Sending a file.** `upload.sh FILE` hands the file to librarian and prints what a
  write names it by: `{"$upload": "<id>"}`. Put exactly that where the file's content goes
  in the body of a `write` or a `write_plan`. For a file that is not text it prints
  `{"$upload": "<id>", "as": "base64"}`, which goes where the API takes base64. The person
  who approves sees each file's size and can read it. An upload is kept for about an hour
  unless a write names it; after that, upload the file again.
- **Getting a file.** `download.sh '<what execute takes, as JSON>' OUT` keeps the API's
  answer in the file OUT, as the bytes it came in. Use it for anything you will not read
  yourself: an archive, an image, a large file. To read an answer, use `execute`. When
  `execute` answers `too_large`, its answer holds the request (`download.request`: give
  it to `download.sh` as it is) and a `wget` command that does the same by itself
  (`download.command`), with the address to use where `LIBRARIAN_URL` is not set. A file you got
  this way you search and read with your own tools (`grep -n`, `sed -n '1180,1260p'`).
- **A file for code that has no key.** Some code runs where it must not be you: a
  sandbox that runs what nobody has reviewed cannot ask librarian for anything, and your
  key does not go there. When it needs one file brought to it (a repository's archive at
  one commit), `link.sh '<what execute takes, as JSON>'` prints a link to that one read,
  and until when it is good. Hand the link over. There, `wget -q -O FILE "<link>"` gets the
  API's answer as the bytes it came in, with no key. A link is good once and for some
  minutes, and it is used up by its first collection whatever comes of it: when that
  failed or came too late (HTTP 410), ask for a new link. Ask for one when the other side
  is about to collect it, and only for what it needs: whoever holds the link gets the
  answer. Where librarian says that links are switched off, there are none here: say so,
  and never give that code your key instead.
- **A registry for code that has no key.** The same kind of place sometimes needs more
  than one file: a package manager there asks a registry for an index and then for each
  private package. `feed.sh <the registry's id at librarian>` prints an address that
  stands in for that one API for some minutes, the API's own address it is used in place
  of, and until when it is good. Hand the address over: there, the package manager is
  pointed at `<feed>/<the path it would ask the registry for>` and needs no key. A feed
  is for reads, of the one API, and only of an API that is set up for feeds: where
  librarian refuses, there is none, so say that, and never give that code your key
  instead. Ask for a feed when the other side is about to use it.
- **A repository on GitHub.** `github-snapshot.sh OWNER REPO REF DIR` puts the
  repository's files into `DIR`. Edit them there in place, then run
  `github-push.sh DIR BRANCH "MESSAGE"` (add `new` to create the branch). It uploads what
  changed, sends the plan itself and prints the approval id: ask `write_status` about that
  id. Do not build the tree step by hand when you can run the script, and do not run it a
  second time for the same change.
  - The pull request goes in the same plan, so that the person approves once. After the
    words above: `--open-pull-request "TITLE" --body FILE` opens one for the branch
    (`--base BRANCH` says which branch it is for, when the snapshot was not taken at
    that branch; `--draft` opens it as a draft). `--update-pull-request NUMBER --body
    FILE` puts FILE in place of the text of one that is open. `--then FILE` adds more
    steps, made last: FILE holds them as a JSON list, each as `write_plan` takes a step
    (an answer to a review comment). Write these files outside `DIR`: everything in
    `DIR` is sent as the repository's.
  - One snapshot, one push. Once a push has been made, the branch is no longer where
    the snapshot was taken: for the next change, take a new snapshot of the branch
    into a new folder.
- If you ever send such a request yourself and not with a script: every request to
  librarian needs an `Authorization` header (your key where you have one, any word where
  your platform signs your requests), and `?status=200` on the address makes a refusal
  readable.
- When a script says why something did not work, those are librarian's or the API's own
  words: act on them as you would on a tool's answer. `write_not_enabled` and
  `credential_pending` mean a person has been asked, as they do for a tool.

## When librarian has to ask a person

- `credential_pending`: librarian has no key for that API yet, and the people who can add one
  were told. Say so, and try again later. Never ask the user for a key or a token, and never
  put one into `args` or `body`: credentials do not go through you.
- `consent_pending`: that API acts as the person you work for, and they have been sent a link
  to sign in. Tell them, and try again after they have.
- "refused: ..." is a decision, with the reason in words. Pass the reason on as it is. Do not
  look for another operation, another API or another tool that would do the same thing.

## An API librarian does not know yet

`onboard` teaches it one: an `api` id of your choosing, and `spec_url` (an OpenAPI document),
or `base_url` (librarian looks for the description there), or `docs_url` together with
`base_url` when the API has only documentation pages. It can be read from at once, and a
person is asked to review it. Writes on it need that review first.
