# librarian with kagent, in about ten minutes

A [kagent](https://kagent.dev) agent that holds no credentials reads from an API, and then
asks to change something in it. librarian holds the API's key, knows which Agent is calling
without giving it a key of its own, and asks you before the change is made.

Most of the ten minutes is kagent starting. On a cluster that already runs kagent 1.0 it is
a Helm release, one manifest and two questions.

<p align="center"><a href="https://librarian-agent.com/#run"><picture>
<source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/demo/kagent-change-dark.gif">
<img src="https://raw.githubusercontent.com/kultar/librarian/main/site/assets/demo/kagent-change.gif" alt="An agent on kagent with no credentials asks librarian for a change; a person approves it on librarian's page; the agent reports it done" width="760">
</picture></a></p>

This is step 4 below, from a real run. [The full minute](https://librarian-agent.com/#run)
has the rest: the agent's one tool server, an API learned on the spot, and who called.

## You need

- `kubectl`, `helm` and the `kagent` CLI
  ([kagent's installation guide](https://kagent.dev/docs/kagent/1.x/setup/installation/))
- this folder: `git clone https://github.com/kultar/librarian && cd librarian/examples/kagent`
- a cluster with kagent 1.0 on Agent Substrate. If you have none, make one with
  [kind](https://kind.sigs.k8s.io):

```bash
kind create cluster --name librarian-kagent --image kindest/node:v1.37.0
export ANTHROPIC_API_KEY=...          # or another provider's key: kagent install --help
kagent install --provider Anthropic
```

kind makes the new cluster your current context. Agent Substrate needs Kubernetes 1.37, as
kagent's guide says (on 1.35 it runs with feature gates switched on:
[this config](../../tests/integration/substrate/kind-config.yaml)). The key is for the model
kagent's agents think with; librarian needs no model here.

## 1. Install librarian

```bash
helm install librarian oci://ghcr.io/kultar/charts/librarian --version 0.27.0 \
  --namespace librarian --create-namespace -f values.yaml
kubectl -n librarian rollout status deploy/librarian
kubectl -n librarian get remotemcpservers
# NAME        PROTOCOL          URL                                                     ACCEPTED
# librarian   STREAMABLE_HTTP   http://librarian.librarian.svc.cluster.local:8080/mcp   True
```

[`values.yaml`](values.yaml) is short. What matters in it:

```yaml
substrate:
  enabled: true                       # accept kagent's agents, and register with kagent
  rules:
    - match: {namespace: kagent, name: librarian-demo}
      write_apis: [demo]              # may ask for changes there; a person decides each one
      owner: you@example.com          # that person
```

The chart registers librarian with kagent as a `RemoteMCPServer`, the line you see above. Any
Agent can name it under its tools; only an Agent that a rule matches is let in.

The rest of the file is for a laptop: where the demo API's entry comes from, its keys, and
a console with no sign-in. Do not use it on a cluster other people can reach.

## 2. A demo API and an agent

```bash
kubectl apply -f demo.yaml
kubectl -n kagent wait agent/librarian-demo --for=condition=Ready --timeout=5m
```

[`demo.yaml`](demo.yaml) holds a stand-in for an internal API that needs a key, and the Agent.
These are the lines that give a kagent Agent librarian:

```yaml
      tools:
        - mcp:
            server: {kind: RemoteMCPServer, name: librarian, namespace: librarian}
      skills:                         # optional: how to use the tools well
        - name: librarian
          source:
            oci: ghcr.io/kultar/librarian@sha256:e53bb0c4...
            path: skills/librarian
```

There is no key, no secret and no egress rule to write: kagent lets the agent reach
librarian, and the platform signs its calls.

## 3. Ask the agent

Forward kagent's controller (the `kagent` CLI talks to it) and librarian's pages:

```bash
kubectl -n kagent port-forward svc/kagent-controller 8083:8083 > /dev/null &
kubectl -n librarian port-forward svc/librarian 8081:8081 > /dev/null &
```

Then ask:

```bash
./ask "What does record 42 of the demo API say?"
```

The agent's answer appears as it writes it: what the demo API returned (it echoes the
request it was sent). Three things happened on the way, and librarian's log shows them:

```bash
kubectl -n librarian logs deploy/librarian -c librarian | grep -e "calling as" -e '"audit"'
# INFO librarian.actors: substrate actor/kagent/session-01a1ec29-... is calling as agent
#   'kagent/librarian-demo'
# {"audit": {"ts": "...", "event": "call", "caller": "kagent/librarian-demo", "api": "demo",
#            "operation": "getRecord", "status_code": 200, ...}}
```

1. The agent's sandbox sent the call with no credential. Agent Substrate's gateway signed
   it for that session.
2. librarian checked the signature against the cluster's issuer and asked kagent which Agent
   the session belongs to: `kagent/librarian-demo`.
3. The rule for that Agent allowed the read, and librarian made it with the key only it
   holds.

Open <http://localhost:8081>: the console shows the read under *Recent activity*.

## 4. A change waits for you

```bash
./ask "Add the comment 'Looks good' to record 42 of the demo API."
```

The agent asks librarian for the write, says that it waits for a person, and waits for the
decision for up to 45 seconds. Nothing has been sent to the API yet. While it waits:

1. Reload <http://localhost:8081>. Under *Waiting on a person* there is one line: a write to
   Demo API, `addComment`, by `kagent/librarian-demo`. Choose **Decide**.
2. The page shows the request as it will be sent: the operation, the record, the body, the
   agent's reason, and who is asking. The agent runs for nobody in particular, so the
   requester is the rule's `owner`.
3. Choose **Approve this write**.

librarian sends the write, and the agent's answer arrives in your terminal: done, HTTP 200.

Were you slower than the agent's wait, or did it stop without waiting? It says that the
write waits for approval. Approve it, then ask in the same conversation (`./ask` printed its
id):

```bash
SESSION=<id> ./ask "Has it been approved?"
```

**Approve and allow similar** saves a grant instead. As the page offers it, a comment on
that record by this Agent then runs without asking for 7 days, in any of its conversations;
untick `id` to allow it for every record. The console's *Grants* page shows the grant and
takes it back.

## Clean up

```bash
kill %1 %2                                        # the two port-forwards
kind delete cluster --name librarian-kagent       # if you made the cluster for this
```

On a cluster you keep:

```bash
kubectl delete -f demo.yaml
helm uninstall librarian --namespace librarian
kubectl delete namespace librarian
```

## Next

- **Your own agents.** Add the `tools` lines to an Agent and a rule for it to librarian's
  values: [Agent Substrate and kagent](../../docs/integrations.md#agent-substrate-and-kagent)
  has the rules, what kagent can and cannot tell librarian about the person, and the limits.
- **An agent nobody sits at.** Give it a grant before it asks: on the console's *Grants*
  page, *Allow an agent ahead of time*, then `kagent/librarian-demo`, the Demo API and
  `addComment`. Its comments then run without a person, and anything else still waits.
- **An API nobody set up.** The agent's sandbox can reach nothing but librarian, and
  librarian learns an API when an agent needs it:

  ```bash
  ./ask "Have librarian learn https://api.apis.guru/v2/openapi.yaml. How many APIs does it list?"
  ```

  It can be read from at once, and shows on the console for a person to review. Where an
  API needs a key, a person types it into a page: steps 2 and 3 of
  [getting started](../../docs/getting-started.md).
- **Files, and a file too large to read.** The agent's sandbox has a shell, and the skill
  brings scripts for it (in the sandbox under `/skills/librarian`): a file is uploaded
  with `upload.sh` and named in a write, so that the agent does not type it, and a large
  answer is saved whole with the command its `too_large` answer gives. Tell the agent
  where its sandbox reaches librarian, in its instructions or as `LIBRARIAN_URL` in the
  sandbox: the address its tools are set up with, without `/mcp`
  (`http://librarian.librarian.svc.cluster.local:8080` here; the sandbox is let through
  to that exact name and port and to no other).
  [Files, for code beside an agent](../../README.md#files-for-code-beside-an-agent).
- **A cluster other people use.** Sign-in for approvers, Slack, Postgres:
  [deploy](../../docs/deploy.md).
- **More of kagent.** Plans of several writes, an agent with only some of the tools, kagent's
  own approval in front of librarian's, and the refusals:
  [the longer run](../../tests/integration/substrate).
- **Something was refused.** kagent says only "Forbidden"; librarian's log says why:
  [troubleshooting](../../docs/troubleshooting.md#agent-substrate-and-kagent).

## How this is tested

By hand. No automated run covers it, because it needs a cluster with Agent Substrate and a
key for a model. It was last run from an empty kind cluster on 2026-12-10, from a clone of
the `v0.25.0` tag with librarian 0.25.0 as published, kagent 1.0.1 (Agent Substrate 1.0.0),
kind 0.33 and Kubernetes 1.37.0: under a minute for the cluster, a little over three for
kagent, and seconds for each question. Each step on this page was run, with the clean-up for
a cluster made for it. In the nine writes and ten plans asked for that day the agent sent
the body the API takes every time. Asked afterwards whether a write approved late had gone
through, it looked and said so five times of six; once it answered from memory that the
write was still waiting, although it had been made.

On 2026-12-24 its first steps were run again from a clone of the `v0.27.0` tag, with
librarian 0.27.0 as published and the skill from its image: the cluster, the install, the
Agent ready, a read, and a write approved on its page while the agent waited. The later
steps (a write approved late, the grant) were not repeated. With a stand-in for the demo
API that holds one record of 850 kB in 20,000 lines, the same Agent was then asked three
things. Which lines in a range are marked: it called `execute` with `find` and `lines` and
named them. To save the record with its shell: it ran the command from the `too_large`
answer and had the file, with the right SHA-256. To add a file from its sandbox as a
comment without typing it: it ran `/skills/librarian/upload.sh`, named the upload in the
write, and after the approval the API had the file's text. Its instructions said where the
sandbox reaches librarian, as under [Next](#next).

Plans were run the same day, with the skill of 0.24.0 and with this release's. Before any
grant a plan of two comments waited for a person. Approved with *Approve and allow similar
plans* as the page offers it, the next plan for the same record was made at once and one
for another record waited. With a grant given ahead of time on the console (the second
point under [Next](#next)), five of five plans were made with nobody asked, and after the
grant was revoked the plan waited again.

With GitHub's API learned from GitHub's own description, the agent was asked six times on
2026-12-01 (librarian 0.24.0) to read a source file: each time it asked librarian for the
file as text (`accept`), not as base64 in JSON.
[How kagent support is tested](../../docs/integrations.md#how-this-is-tested) says what runs
with every commit and what does not.

The clip on this page and the video on the site were recorded on 2026-11-17, on a build of
what was then released as 0.23.2. Nothing in them is re-enacted: the terminal is
drawn from what a real shell printed, and the browser is a headless Chrome on librarian's
own pages, clicked with real input events (the pointer is drawn in, because a headless
browser shows none). Pauses in which the model thinks are cut to 0.7 seconds.
