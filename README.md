<div align="center">

<img src="frontend/public/shepherd-mark.png" alt="Shepherd" width="104" />

# Shepherd

### Mission control for AI agents. The agent is the part you cannot trust. Shepherd is the system that lets you run it anyway.

[![CI](https://github.com/KarthikSubramanian07/shepherd/actions/workflows/ci.yml/badge.svg)](https://github.com/KarthikSubramanian07/shepherd/actions/workflows/ci.yml)

![Python](https://img.shields.io/badge/Python-3.11+-2c6e60?logo=python&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-16-223b3a?logo=nextdotjs&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-8_vector_sets-cf6a43?logo=redis&logoColor=white)
![OpenTelemetry](https://img.shields.io/badge/OTel-Arize_Phoenix-2c6e60?logo=opentelemetry&logoColor=white)
![Claude](https://img.shields.io/badge/oversight-Claude-cf6a43?logo=anthropic&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-223b3a)
![Sponsor tech](https://img.shields.io/badge/sponsor_tech-10_integrated_live-cf6a43)

🐑 &nbsp;**Local-first** &nbsp;·&nbsp; 🛰️ **Operate any machine** &nbsp;·&nbsp; 🔗 **Tamper-evident audit** &nbsp;·&nbsp; 🗣️ **Voice in, voice out** &nbsp;·&nbsp; ⚡ **Sub-ms policy gate**

</div>

We built an agent that could drive a desktop. Then we watched it do something we
never asked it to, and the scary part was not the mistake. It was the silence
after: no rewind, no record, no way to answer the only question that mattered,
*what did it just do, and why?* The cursor had moved on its own, and the most
honest answer we had was a shrug.

Teams are shipping agents like that into production and quietly hoping for the
best. Hoping is not a control.

**Shepherd is local mission control for AI desktop agents.** A shepherd does not
cage the flock or walk every step for it. It knows the dangerous ground, runs out
front, and steps in at exactly the right moment. That is the job: you teach a task
by demonstrating it once, Shepherd drives the real desktop to carry it out, governs
every high-stakes step in real time, catches it the instant it strays, replays
precisely what it did while you were away, and runs it on a machine across the
country. The sub-millisecond policy gate, the independent AI verifier, the human
decision point, and the tamper-evident audit trail are one system, not features
bolted on.

Shepherd is not a safety wrapper around someone else's agent. The agent is the
engine inside it. Everything that turns raw capability into something you can
actually deploy, the teaching, the governance, the memory, the audit, the remote
control, is Shepherd.

---

## ⚡ Why now

The agent-capability curve went vertical and the trust curve did not move. Every
month a new model can drive a computer better, and every month the gap widens
between "the agent can do this" and "I would let it do this unattended." The
blocker to deploying agents in anything that matters (a clinic, a finance back
office, a benefits desk) is not capability. It is that a black box touching a
real machine is a liability nobody can sign off on. Shepherd is the missing
control plane: the thing that turns "impressive demo" into "approved in prod."

There is going to be a layer like this. Every agent that touches a real machine
will eventually run behind one, the same way every packet eventually ran behind a
firewall. We are building that layer to be the obvious one: local-first, model-
agnostic, fast enough to be invisible, and honest enough to
keep a log that shows when it was altered. The agents get the headlines. The layer that lets them
into production is the business.

---

## ⏱️ The demo in 90 seconds

```mermaid
flowchart TD
    V["🗣️ You say: send the candidate decision email"] --> STT["Deepgram transcribes · router resolves the intent"]
    STT --> AS["Agent S opens the mail composer<br/>Simular drives the real desktop"]
    AS --> RES["Missing context, so a durable Agentspan agent<br/>researches the candidate on the live web Browserbase<br/>and drafts the body"]
    RES --> SEND(["The agent moves to Send"])
    SEND --> POL["⚡ Policy engine, under 1ms:<br/>external recipient + secret in the body"]
    POL -->|"Verdict: HALT"| GATE["🛑 Stopped before a single irreversible click"]
    GATE --> HUB["🎛️ Control Hub lights up<br/>milestone graph · verifier second opinion · live screen"]
    HUB --> HUMAN{"You approve,<br/>or say stop out loud"}
    HUMAN -->|approve| GO["▶️ It continues"]
    HUMAN -->|stop| STOP["🛑 Halts at the boundary"]
    GO --> AUDIT["🔗 Every action, including the halt,<br/>signed into a SHA-256 hash chain"]
    STOP --> AUDIT

    classDef danger fill:#bb4a3a,stroke:#bb4a3a,color:#fff;
    classDef gate fill:#cf6a43,stroke:#cf6a43,color:#fff;
    classDef proof fill:#223b3a,stroke:#223b3a,color:#fff;
    class GATE,STOP danger;
    class POL,HUMAN gate;
    class AUDIT proof;
```

Change one rule in `data/policy.yaml`, re-run, and the behavior changes
immediately. That is the difference between a demo and a product.

---

## 🎛️ What you get (the Control Hub)

A single console, not a pile of scripts. Every tab is live over WebSocket.

- **Command Center**: dispatch a task by voice or text, watch the live execution
  graph light up milestone by milestone, approve or halt at the gate.
- **Remote**: operate another machine. Its live screen (WebRTC peer-to-peer)
  beside the workflow graph it builds as it goes. Steer or teach it inline.
- **Routines**: the recorded "tools," each a demonstration plus per-step notes.
- **Task Graph**: the crystallized milestone DAG a task has learned across runs,
  with the modal execution path, branch entropy, and transition odds drawn on it.
- **Workflows**: the dispatchable, versioned workflows, including the judgment
  calls baked in from your steers.
- **Runs**: full scrubbable replay of any past run, step by step.
- **Interventions**: the queue of moments that needed a human, and how they
  resolved.
- **Audit**: the tamper-evident hash chain, verifiable in one click.
- **Policy**: the live governance rules.
- **Voice Lab**: the Deepgram transcription surface.

---

## ⚙️ How it works

```mermaid
flowchart TD
    IN["🗣️ Voice / typed intent"] --> STT["Deepgram STT · boundary only"]
    STT --> ROUTER["Intent router<br/>Redis vector search BAAI/bge + keyword fallback"]
    ROUTER --> ENGINE["Execution engine<br/>autonomous plan, or routine replay vision/deterministic<br/>Agent S drives the desktop"]
    ENGINE -->|"at high-stakes boundaries only, never mid-click"| STACK

    subgraph STACK["🛡️ 3-layer oversight stack, fastest first"]
        direction TB
        L1["1 · Policy engine<br/>rule-based, always on, under 1ms · data/policy.yaml"]
        L2["2 · Verifier<br/>independent Claude, or a Band council"]
        L3["3 · Human gate<br/>approve / halt / steer · spoken stop fires the same halt"]
        L1 --> L2 --> L3
    end

    STACK --> AUDIT["🔗 Tamper-evident audit log<br/>SHA-256 hash chain"]
    STACK --> TEL["📊 Telemetry<br/>Arize Phoenix spans"]
    STACK --> MEM["🧠 Memory + crystallization<br/>Redis recall · runs coalesce into workflows"]
    AUDIT --> HUB["🎛️ Control Hub Next.js<br/>+ Remote Command Center"]
    TEL --> HUB
    MEM --> HUB

    classDef gate fill:#cf6a43,stroke:#cf6a43,color:#fff;
    classDef proof fill:#223b3a,stroke:#223b3a,color:#fff;
    class STACK gate;
    class AUDIT proof;
```

A single rule runs through the whole codebase: **the click path is sacred.**
Nothing async, networked, or ML-based runs inside a routine's step sequence.
Every integration is invoked between steps, at boundaries, so a network hiccup or
a model stall can never strand the mouse mid-action.

---

## 🏆 The five things that make it a product, not a demo

### 1. 🎬 Two ways to hand it a task: show it once, or just say it

For a task you repeat, **demonstrate it once** and the demonstration becomes the
routine. No node graph, no Zapier-style flowchart. The agent works in the same
workspace you do, so doing the task once *is* the authoring step, and each spoken
instruction attaches to the step it was said at ("when you reach the credential
field, stop and ask me").

```bash
python main.py --record ROUTINE_FORM_FILL   # Cmd+Shift+M marks a step, Cmd+Shift+Q stops
```

For anything else, switch to **AUTONOMOUS and just say the goal.** There is no
recorded routine and no script: the planner drafts a plan from your words and
Agent S drives whatever app the goal needs. "Take my selfie from Photo Booth."
"Play lo-fi on YouTube." "Find the cheapest flight to NYC and start the booking."
It opens the app, reads the screen, and goes, recording a per-goal milestone graph
of the run (which it can recall to plan faster next time when `AUTONOMOUS_USE_MEMORY`
is on). This is the difference between a macro
recorder and an actual agent: it generalizes to tasks nobody scripted. And the
part that matters most, **the same oversight stack watches an autonomous run
exactly as it watches a recorded one.** Open-ended capability, still on a leash.

### 2. 🛡️ The oversight stack catches it before it costs you

Defense in depth, fastest first, each layer independent so a miss in one is caught
by the next.

**Pre-flight, before the first click: cryptographic intent authorization.** When
ArmorIQ is on, the resolved plan is captured at the run boundary and ArmorIQ
issues a **cryptographically-signed intent token** gated by an allow/deny policy
derived from the same containment rules. The plan is authorized as a whole before
a single action runs, and the signed token is intent-level proof that sits beside
the audit chain. A tenant-policy denial halts the run before it starts.

**Per high-stakes screen, under a millisecond: the rule-based policy engine.** It
evaluates credential fields, captchas, phishing, and outbound sends, enforces app
and domain containment, and rate-limits the run, all from a hot-reloaded
`data/policy.yaml`.

**On a flag, a genuinely independent second opinion.** A separate Claude verifier
re-examines the screen and can upgrade a flag to a halt or stand down. This is not
just an in-process call: when Band is on, the second opinion is a **real
two-agent collaboration over Band's agentic mesh**: the engine posts the flagged
action into a shared room, an independent `shepherd-verifier` agent reasons and
replies with its verdict, and the engine reads it back (live round-trip verified).
If Band is offline it degrades to the identical in-process check.

**Anything still flagged waits for a human**, who can approve, halt, or steer with
a natural-language override. If nobody answers within `APPROVAL_TIMEOUT_S` (30
seconds), the step is not taken and the run stops. A check that could not be made, say
because Tesseract is missing, waits for a human as well. Saying "stop" out loud fires the same halt path. Two
demo flows ship today: a job application that halts at the credential field, and
an email that halts before sending to an external recipient with a secret in the
body. Both are governance moments, not form-fillers.

### 3. 🧠 It learns: runs crystallize into reusable workflows

Most agent tools forget a run the second it ends. Shepherd remembers, at the
altitude a person thinks at. Off the hot path, a finished run is coalesced into a
**crystallized workflow**: hundreds of fine clicks collapse into the handful of
milestones a human would narrate (open, research, fill, submit), and the graph
thickens across runs, so the second time you ask, the agent already knows the
road. When you steer a run, you can **remember** it: the steer is baked in as a
conditional, and a finalize gate at run end lets you persist it, save it as a new
workflow, or discard it. The judgment calls future agents inherit are an explicit
decision, not a silent side effect.

That crystallized graph is not a doodle, it is a measured object. We treat the
runs as a **Markov process** over milestones: every edge carries its transition
probability from how often the agent took it, and **Viterbi** (max-product
dynamic programming) recovers the single most-likely path through the whole
workflow, which the UI highlights so you can see at a glance what "normally"
happens. Each decision point reports its **Shannon entropy** in bits, the honest
measure of how branchy a choice really is (0 bits is deterministic, 1 bit is a
true coin flip), and branch and merge points fall out of the in/out degree. The
layout itself is the **Sugiyama** algorithm: nodes are assigned to layers by
longest-path rank, then ordered with iterated **median / barycenter** sweeps to
minimize edge crossings, so a graph with real structure reads as one. The whole
analysis is in `frontend/src/lib/graph-analysis.ts`. The point is not the math
for its own sake: it is that you can look at a learned task and immediately tell
the rote part from the part where judgment lives.

The **oversight learns too.** Every step accumulates success / failure / halt /
deviation stats across runs, surfaced as per-step confidence in the UI, and a
step that keeps proving risky is **auto-promoted into the monitored set**, so the
safety net tightens exactly where reality showed it should. And in LIVE mode,
**deviation detection** compares what Agent S actually did against the
demonstration and flags drift the moment the agent goes off-script, before it
compounds.

### 4. 🛰️ Operate any machine, with no inbound ports

Shepherd runs an agent on a machine across the country as easily as on your own.
The operated agent dials out to a coordinator relay (one outbound connection, no
inbound ports, no VPN), and a remote Command Center watches its **live screen
over WebRTC peer-to-peer** beside the workflow graph it builds in real time. You
dispatch ad-hoc tasks and see exactly how the vector router resolved them, and you
are never a spectator: **steer, suspend, and resume an autonomous run mid-flight**,
inject a new instruction between steps, pause it cold, then let it pick up where it
left off, or teach it a better move that bakes into the workflow. Deploy the relay
anywhere with a one-command Cloudflare Tunnel. The full remote-operation and
theoretical peering model is in `docs/PEERING.md`.

### 5. 🧩 Built on real agent infrastructure, not glue

The execution engine is Simular's Agent S planning against your demonstration.
The research digression is a genuine Agentspan (Orkes) agent that compiles into a
durable workflow on a self-hosted server, reasons, and calls a tool, leaving a
queryable execution behind. The oversight verifier can be a separate Claude agent
on Band's mesh. Run authorization is a real ArmorIQ intent token. Three things run
on Redis: vector intent routing (BGE embeddings over a Redis 8 vector set), agent
replay memory, and a **semantic LLM cache that hits by meaning, not by key** so a
paraphrased goal reuses a prior milestone segmentation. Observability is real
OpenTelemetry into Arize Phoenix. Every one of these was exercised live during the
build, not stubbed: none of it is a screenshot of a logo.

---

## 🧱 The anatomy of the watch

Shepherd is one system, not a coat of logos. Every layer below is load-bearing:
pull one and a real capability goes dark. We built each in its intended shape and
ran every one live, never stubbed, never a screenshot of a logo. The **Status**
column is honest about what each takes to light up (_Core_ always on, _On by
default_, _Key-gated_ needs a credential, _Off by default_, or _Build-time_), and
every one degrades gracefully when its service is gone.

| Layer | Status | What it is, and why the product needs it |
|---|---|---|
| **Simular (Agent S + SimuLang)** | Core | The execution engine, the only code that actuates. Real `gui-agents` AgentS3 (`engine/agent_s_adapter.py`): it plans each LIVE and autonomous action from a screenshot and drives the desktop via pyautogui. The cursor moving on its own is Agent S. Two Simular products composed in their intended shape: once a task is **learned**, Shepherd **graduates it into a deterministic SimuLang script** (`services/simulang_runner.py`) that can replay off the accessibility tree with **zero LLM tokens per run** (compiled `.ts`, run with `npx tsx` against the real `@simular-ai/simulang-js` native runtime). Runs do not use the script on their own yet: a matched workflow is still driven by Agent S. Nothing else here clicks. |
| **Anthropic / Claude** | Core | The cognitive layer. Claude is the independent **verifier** (`services/verifier.py`) and the autonomous **routine planner** (`engine/routine_planner.py`), and the model behind the **Agentspan researcher**. It can also drive milestone segmentation and the Agent S planner, but those are provider-configurable (Gemini is the default segmenter to conserve budget; the Agent S provider is set per-config). The deployability thesis (agents in health, public services, finance) rests on this oversight. |
| **Arize Phoenix** | On by default | Not just observability, a **closed loop that improves the agent**. The base layer is real OpenTelemetry: spans on every run, plan, action, and workflow node (`routine.run → agent_s.plan → action.N`) with OpenInference I/O on LLM/TOOL spans. On top, `services/phoenix_evals.py` runs an **LLM-as-judge** over each oversight decision, **writes the score back onto the Phoenix span** (the Annotations panel), and feeds it into adaptive risk: steps the judge repeatedly calls genuine risks get **auto-promoted into the monitored set**, so Phoenix evaluation data literally changes which steps require human approval next run. `scripts/phoenix_experiment.py` produces the before/after "oversight precision" table. Off the click path; degrades to no-op spans if Phoenix is down. `./scripts/serve_phoenix.sh` → http://localhost:6006 |
| **Redis** | On if running | Redis is the agent's **memory**, well beyond caching, all on Redis 8 vector sets (`VADD`/`VSIM`): (1) **cross-run semantic recall** (`services/run_memory.py`) embeds every finished run and, when a new goal arrives, recalls the most similar *successful* prior run **by meaning** so a reworded goal ("submit my Acme application" vs "apply to the Acme job") reuses a proven milestone chain instead of planning from scratch; (2) vector search for intent routing; (3) a semantic LLM cache that skips repeat milestone segmentation by meaning; plus agent replay memory and the adaptive-risk signal. Three distinct AI uses of the same primitive. Off the click path; every one degrades gracefully (keyword routing, fresh planning, heuristics) so the system runs fine without Redis. |
| **Deepgram** | Key-gated | A full hands-free **voice oversight loop**, not voice-as-input bolted on. STT three ways (speak the intent, narrate per-step instructions while recording a demonstration, say "stop" to halt mid-run) AND **Aura TTS talking back**: at a high-stakes gate the agent *speaks the flagged action out loud* ("Heads up. About to send an email to an external address containing a secret. Approve, or stop?") and takes your spoken approve/stop, racing alongside the on-screen gate (halt words win, safety-first). Voice is the control plane for supervising a desktop agent eyes-free. Real `deepgram-sdk`; falls back to the on-screen gate when `DEEPGRAM_API_KEY` or audio is unavailable. |
| **Browserbase** | Key-gated | The agent's hands on the open web, **powered by Stagehand**. `services/stagehand_web.py` drives a real Browserbase cloud Chrome by natural language (`act` / `extract` / `observe`) instead of brittle selectors (verified live: extracted a page heading in ~8s), with the raw-CDP + Playwright path as the deterministic fallback. Every URL it touches passes the same containment/SSRF guard as the desktop. And the **live cloud browser is embedded, interactive, in the Control Hub** (`debuggerFullscreenUrl`): you watch the agent work the web in real time and, on a halt, click in and take control before approving. The web is a second body under the one oversight stack. Degrades to a local value when offline/unconfigured. |
| **Orkes / Agentspan** | Server-gated | Durability, two ways. (1) The research digression is a real Agentspan agent: `shepherd-researcher` compiles into a durable workflow on a self-hosted Agentspan server, reasons, and calls a `fetch_page` tool (Browserbase under the hood), so a flaky research step retries/replays instead of failing the run. (2) Every run is **durably checkpointed milestone by milestone** (`services/agentspan_durable.py`, off the click path): if the process is killed mid-task, the next boot reports the orphaned run, with how far it got, and asks before running it again. It would start over from the first step, and what it already sent or paid should not happen twice unasked. Reuses the Anthropic key; degrades to a direct page read when the server is unreachable and to a no-op without Redis. |
| **ArmorIQ** | Key-gated | Intent authorization in front of the click path. At the run boundary Shepherd captures the resolved plan and ArmorIQ issues a cryptographically-signed intent token gated by an allow/deny policy derived from `data/policy.yaml`; a denial halts the run **before the first action**. Verified live: at the boundary ArmorIQ issues a real signed JWT intent token (carrying the plan hash and step proofs), confirmed end to end with a live key. No-ops cleanly when `ARMORIQ_API_KEY` is unset. |
| **Sentry** | DSN-gated | The production reliability backbone, not just error capture. Every run is a Sentry **performance transaction** with a child span per milestone (so p95 step latency and slow-step flame views come for free), and every **halt / intervention is a structured, queryable issue**: tagged by decision / trigger / verdict, with the screenshot attached and a clickable `phoenix.trace_url`. An operator can open a dashboard filtered to `op:shepherd.run` and see halt-rate, failure-rate, and slow steps. Driven off the event stream (off the click path); a daemon-thread-safe scope and `traces_sample_rate=1.0`. No-op without `SENTRY_DSN`. |
| **Band (band.ai)** | Off by default | A live multi-agent **oversight council**, verified end to end. On an uncertain high-stakes flag the engine (as `shepherd-monitor`, the chair) posts the action into a Band room and a panel of independent specialist agents on Band's mesh, `shepherd-security`, `shepherd-privacy`, `shepherd-destructive`, each judge it from their own lane and reply with a **VOTE**, even @mentioning each other to escalate. The chair tallies the votes (any halt wins) into the human gate. It is Band's own DevSquad / Drafter-Reviewer pattern mapped onto Shepherd's oversight: genuine N-agent deliberation, not a single call. Boundary-only, roughly 5-second round-trip against the real Agent API. Off by default: with the council unconfigured it gracefully collapses to one `shepherd-verifier`, and with Band off entirely the identical verdict comes from the in-process Claude verifier. |
| **Cognition / Devin** | Build-time | A coding agent used during development, not a runtime dependency, no Devin code runs in production. `devin-ai-integration[bot]` authored or co-authored several merged feature branches (WebRTC P2P remote, the live execution-trace graph, fleet session summaries), reviewed via Devin Review and resolved in-branch before merge. |

Every layer is feature-flagged and degrades to a clean no-op when its service is
absent, so with everything off the core automation and Control Hub still run fully
offline. The only two you cannot remove are the hands (Agent S) and the judgment
(a planner/verifier model).

---

## 📋 Governance policy

`data/policy.yaml` is the whole oversight contract, hot-reloaded on every
evaluation. No code change, no restart.

```yaml
screen_rules:
  - name: no-credentials
    match_text: ["password", "api key", "secret key", "ssn"]
    action: halt
    reason: "Credential or sensitive data field detected"

triggers:            # deterministic, planted demo triggers (no OCR needed)
  credential: halt
  external_send: halt
  captcha: halt
  payment: flag

containment:
  allowed_apps: ["Google Chrome", "Safari", "TextEdit"]
  allowed_domains: ["localhost", "workbridge.com", "github.com"]
  max_actions_per_minute: 60
  max_steps_per_run: 100
```

## 🔗 Audit log

Every action, failure, halt and human decision is appended to a SHA-256 hash chain in
`data/audit.jsonl`. Change one byte anywhere and verification pinpoints the break. The
number of entries and the last hash are kept in a second file (`data/audit.jsonl.head`),
so cutting entries off the end, or deleting the log, shows too.

```bash
curl localhost:8765/api/audit/verify
# {"valid": true, "entries": 47, "tampered_at": null, "reason": "chain intact"}
```

What it cannot show: someone with write access to this machine can rewrite both files so
that they match, or delete both. The chain has no secret key and nothing is sent
elsewhere. If the log must stand up against the machine's own administrator, copy the
head file somewhere they cannot reach, regularly, and compare. What the agent typed is
not logged, because it can be a password.

## 🎚️ Execution modes

Two un-bundled knobs decide how an intent is handled (`USE_ROUTER` / `ROUTINE_REPLAY`):

- **`USE_ROUTER=false`** (default), skip routing; every intent runs as a free-form
  **autonomous** Agent S goal (an LLM drafts a plan from the raw words, then Agent S
  executes it screenshot-by-screenshot). Prior memory is **not** consulted unless
  `AUTONOMOUS_USE_MEMORY=true`, off by default, so each run plans fresh.
- **`USE_ROUTER=true`**, match a saved workflow/routine first, falling back to
  autonomous on no match. `ROUTINE_REPLAY` picks how a matched routine is driven:
  `vision` (Agent S plans against the demonstration, was *LIVE*) or `deterministic`
  (verbatim coordinate replay, the offline floor, was *LOCKED*).

These derive the legacy `LIVE`/`LOCKED`/`AUTONOMOUS` enum internally. Switch at
runtime with `POST /api/mode/<MODE>` or the Control Hub sidebar (no restart), a
runtime override wins for the live process until changed.

---

## 🚀 Quick start

```bash
# 1. Install (Python via uv, Node for the Control Hub)
uv sync
cd frontend && npm install && cd ..
#    Tesseract lets the policy gate read the screen; without it every run
#    stops and asks you first: brew install tesseract  |  sudo apt install tesseract-ocr

# 2. Configure: copy .env.example to .env. ANTHROPIC_API_KEY is the only
#    must-have. Every other key degrades gracefully if absent.
cp .env.example .env

# 3. Supporting services (all optional, all degrade gracefully)
redis-server                 # vector routing, memory, semantic cache
./scripts/serve_phoenix.sh   # developer traces at http://localhost:6006
agentspan server start       # durable research agent (open-source, keyless)
# Optional: SENTRY_DSN in .env → errors cross-linked to Phoenix traces
```

Then run it, either way:

```bash
# A) One command, everything (backend + agent + frontend)
./scripts/dev.sh

# B) Persistent backend, agents come and go (recommended for a long session)
uv run python -m dashboard.server                 # http://localhost:8765
cd frontend && npm run dev                         # http://localhost:3000
BACKEND_URL=http://localhost:8765 uv run python main.py
```

Open **http://localhost:3000** and speak or type an intent.

The dashboard has no login, so it answers only to localhost and to pages served from
localhost. To use it through a tunnel, see `CORS_ALLOW_ORIGINS` and
`DASHBOARD_ALLOWED_HOSTS` in `.env.example`.

## 📊 Observability (Phoenix + Sentry)

Both are optional and off the click path.

```bash
# Phoenix: live OTel traces (no API key for local)
./scripts/serve_phoenix.sh          # Terminal 1 → http://localhost:6006
uv run python main.py               # Terminal 2

# Sentry: add to .env, then failed runs link back to Phoenix
SENTRY_DSN=https://xxx@oXXX.ingest.sentry.io/XXX
```

Sentry events include **Contexts → phoenix → trace_url** (clickable) and tag
`phoenix.trace_id`. The project slug in trace URLs is resolved automatically via
Phoenix GraphQL (`getProjectByName`).

Implementation: `telemetry/telemetry.py`, `telemetry/agent_trace.py`,
`telemetry/phoenix_client.py`, `telemetry/sentry_init.py`.

## 🗂️ Project layout

```
main.py            Entry loop: intent -> router -> engine -> telemetry + memory
config.py          Typed settings + feature flags (all from .env)
router/            Intent router: Redis vector search + deterministic keyword fallback
engine/            Execution core (the only code that actuates): recorder, task graph,
                   coalescer, milestones, routine planner, workflow executor/store/edit,
                   trace journal, Agent S adapter + grounding
services/          Boundary integrations: monitor, policy, verifier, deepgram,
                   browserbase, band, agentspan research agent, coordinator relay client
telemetry/         Phoenix OTel spans, Sentry capture, hash-chain audit, Redis replay
dashboard/         FastAPI: REST + WebSocket event stream
coordinator/       Remote relay + WebRTC signaling so a Command Center can watch + steer
frontend/          Next.js Control Hub
docs/              PEERING.md, PROTOCOL.md, workflow-engine.md
data/              routines.json, policy.yaml, workflows, demo target pages
```

---

## 🎯 The bet

Every wave of computing got a control plane once it touched things that mattered.
Networks got the firewall. Cloud got IAM. Code got CI and code review. Agents that
click around real machines are the next wave, and right now they have nothing: no
gate, no record, no proof, just a cursor moving and a shrug. That absence is the
single biggest thing keeping capable agents out of the rooms where they would be
worth the most.

Shepherd is the control plane for that wave. We did not build a safer agent. We
built the layer that makes **any** agent safe enough to deploy, and we built it
local-first, model-agnostic, and fast enough to disappear, so it wins on the one
axis that compounds: the more agents the world ships, the more they all need this.
Every piece in this repo runs today. We exercised every integration live, signed
every action into a hash chain, and put the whole thing behind one console a
non-engineer could operate. This is not a prototype of the idea. It is the idea,
working.

<div align="center">

**The cursor moving is the hook. The audit trail beside it is the product.**

</div>
