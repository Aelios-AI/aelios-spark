# Configuration

Aelios Spark has three configuration surfaces. Together they replace what a
managed control plane would normally serve.

| | Where it lives | What you set there |
|---|---|---|
| **Widget config** | host app JS, via `AeliosSpark.configure({...})` | Agent server URL, pill position, theme colors |
| **Tool registrations** | host app JS, via `AeliosSpark.defineTool({...})` | The callable functions the agent can invoke during a session |
| **Agent config** | `packages/agent-server/aelios-spark.config.yaml` | Persona, additional instructions, knowledge base, speech-keyword bias, turn-detection toggle, plus per-deployment runtime knobs (LLM model id, per-batch tool timeout, max tool batches per demonstration) |

The split is intentional. Branding and tool definitions live in your
app's frontend code because they're part of your product surface — the
tools close over your app's state, auth, and DOM. The agent's persona,
knowledge base, and any extra instructions live on the machine running
the agent, because that's where the LLM call actually happens.

## Widget config

```ts
AeliosSpark.configure({
    // Required: where your agent server is running.
    agentUrl: "https://agent.example.com/start",

    // Required when the agent server sets AELIOS_SPARK_START_SECRET.
    // Returns a fresh start token from your backend; called before every
    // /start attempt. See "Securing the agent server" below.
    startToken: async () => {
        const res = await fetch("/api/aelios-spark/start-token", { method: "POST" });
        return (await res.json()).token;
    },

    branding: {
        position: "bottom-right",         // or "bottom-left"
        themeColors: {                    // overrides the default palette
            primary: "#F4F5F7",
            bg: "#0A0A0A",
            text: "#F4F5F7",
            muted: "#A0A0A0",
            onPrimary: "#0A0A0A",
        },
    },
});
```

That's the full widget-side surface. There is no host-supplied agent
name, avatar, software name, logo, welcome message, or language list —
the widget renders its own minimal chrome and ships a hardcoded
37-language picker (see [`Widget.tsx`](../packages/widget/src/Widget.tsx)).
`configure()` can be called multiple times; later calls shallow-merge.

### Theme colors

`themeColors` writes four CSS custom properties (`--aelios-spark-primary`,
`--aelios-spark-bg`, `--aelios-spark-text`, `--aelios-spark-muted`, `--aelios-spark-on-primary`) inside
the widget's Shadow DOM. Omit to use the default dark palette.

### Languages

The widget hardcodes a 37-language picker — the full intersection of
Deepgram Nova-3 (STT) and Cartesia (TTS) coverage. The visitor picks;
the widget sends the chosen `language` code in the `/start` body.
Deepgram Nova-3 handles STT for all 37 languages directly via the
per-session `language` enum; Cartesia TTS auto-picks a voice per
language (all bundled voices are female — pick a feminine `agent.name`
in `aelios-spark.config.yaml` to match). See
[`adapters/languages.py`](../packages/agent-server/adapters/languages.py)
for the widget-code → Deepgram `Language` enum and Cartesia voice maps,
plus the full alphabetical list.

## Tool registrations — `AeliosSpark.defineTool({...})`

Tools are the functions the agent can call during a session — *create a
task*, *navigate to a screen*, *send a message*. They are **not**
configured in any YAML file. They live in your host app's JS, right
next to the app code they operate on, and get registered with the
widget at load time:

```js
AeliosSpark.defineTool({
    name: "create_task",
    description: "Create a new task. Use when the user says 'add', 'create', or names a new piece of work.",
    parameters: {
        type: "object",
        properties: {
            title: { type: "string" },
            assignee: { type: "string" },
            due: { type: "string", description: "ISO date" },
        },
        required: ["title"],
    },
    execute: async ({ title, assignee, due }) => {
        return await myApi.createTask({ title, assignee, due });
    },
    requiresConfirmation: false,
});
```

Why frontend JS and not a config file:

- `execute` is a real JS function. It closes over your app's auth
  session, your API client, your Redux/Zustand store, your router —
  none of which can be serialized into YAML.
- The agent server never sees `execute`. Only the `name`,
  `description`, and `parameters` (JSON Schema) are forwarded at
  session start so the LLM knows the tool's surface. The call itself
  runs in the browser, in your app's context, with your user's
  credentials.

Tools accumulate in an in-memory registry inside the widget. Define as
many as you want, in any order, before or after `AeliosSpark.configure(...)`.
The registry is snapshotted and sent to the agent server when the
visitor clicks Start.

Full tool-writing guide — when to use `requiresConfirmation`, how to
shape return values, parallel batches, error handling, common patterns
— in [`tools.md`](tools.md).

## Agent config — `aelios-spark.config.yaml`

```yaml
agent:
  name: "Acme Assistant"
  personality: "Friendly, precise, asks one clarifying question when ambiguous."

software:
  name: "Acme CRM"
  tldr: "A simple CRM for small teams. Tracks contacts, deals, and notes."
  docs_file: "./knowledge.md"      # OR inline:
  # docs: |
  #   ## Acme CRM
  #   Contacts have name, email, company, and tags...

additional_instructions: |
  You operate Acme CRM on behalf of the user via voice.
  - Be concise. Two sentences max unless asked for detail.
  - Confirm destructive actions (delete, send) before doing them.
  - If you're unsure, ask one clarifying question rather than guessing.

# NOTE: language and mode are NOT configured here. The visitor picks
# both at session start in the widget; the widget always sends them in
# the /start body. If either is missing, the agent server raises.

# End-of-turn detection. Default false = VAD-only (silence ends the
# turn). Set true to run Pipecat's local SmartTurn audio analyzer for
# more natural pauses and better mid-utterance hesitation handling.
# Auto-falls-back to VAD-only for Bulgarian, Croatian, Czech, Greek,
# Gujarati, Hebrew, Hungarian, Kannada, Malay, Romanian, Slovak,
# Swedish, Tagalog, Tamil, Telugu, and Thai — SmartTurn has no model
# for those languages.
turn_detection: false       # true or false

speech_keywords:           # optional — biases STT recognition
  - "Acme"
  - "Q2 OKR"

# Optional — per-demonstration ceiling on dispatched tool batches.
# Acts as a runaway-loop guardrail: if the LLM tries to dispatch a
# batch that would push the demo over this number, the processor
# force-ends the demonstration with a canned apology. Built-in
# default is 8; raise for apps that legitimately need long multi-
# step demos, lower for high-traffic deployments where you want a
# tight per-demo cost cap.
max_tool_batches_per_demonstration: 8

# Optional — seconds the processor waits for every tool in a
# dispatched batch to report back before force-resolving the batch
# as a timeout. Built-in default is 60.0; raise if your tools
# legitimately need longer than a minute, lower for snappier UX
# when everything you call is fast.
batch_timeout_seconds: 60.0

# Optional — OpenAI model id for the main inference round. Override
# to pin a snapshot or swap models per deployment. Leave unset to use
# the processor's built-in default.
llm_model: "gpt-5.4"
```

### Swapping STT / TTS providers

Aelios Spark defaults to Deepgram Nova-3 (STT for all 37 widget languages)
and Cartesia (TTS) because those are what we've learned to be the
best. Both are drop-in Pipecat adapters, so swapping is straightforward:
open `packages/agent-server/bot.py`, find the STT or TTS factory line,
and replace the class. Pipecat ships adapters for:

- **STT**: Deepgram, AssemblyAI, Azure, Google, Whisper, Gladia, Riva,
  Speechmatics, …
- **TTS**: Cartesia, ElevenLabs, OpenAI, Azure, PlayHT, Resemble,
  Rime, LMNT, …

See the [Pipecat services
docs](https://docs.pipecat.ai/) for the full catalogue
and per-adapter env-var setup.

### Knowledge base

The `software.docs` field (or `docs_file` path) is included in every
agent turn. Put whatever information about your software you want the
agent to know — features, behaviour, anything a visitor might ask
about. Plain markdown or prose, whatever reads naturally.

Keep it under roughly **20K tokens** (~80KB of English). It's sent on
every turn, so longer KBs inflate per-turn cost and latency. If your
KB doesn't fit, you need a retrieval layer — out of scope for the OSS
for now. The managed [Aelios AI](https://aeliosai.com) service handles
retrieval for large KBs.

### Additional instructions

This is **not** the full system prompt — Aelios Spark renders the actual
system prompt from a template (persona + software docs + tools list +
turn-handling rules). Anything you put under `additional_instructions`
is concatenated into that template as one extra block. Use it for:

- Style rules ("never use jargon", "always confirm prices")
- Business constraints ("only edit records owned by the active user")
- Persona reinforcement ("you are a financial assistant — be precise")

You don't need to repeat tool descriptions here; the agent already
sees them on every turn.

## Environment variables

| Variable | Required | Default | Notes |
|---|---|---|---|
| `OPENAI_API_KEY` | yes | — | Main LLM |
| `DAILY_API_KEY` | yes | — | WebRTC transport |
| `DEEPGRAM_API_KEY` | yes | — | STT — Nova-3 covers all 37 widget languages |
| `CARTESIA_API_KEY` | yes | — | Agent voice (TTS) |
| `GOOGLE_API_KEY` | yes | — | Gemini for conversation-history summarisation |
| `AELIOS_SPARK_ALLOWED_ORIGINS` | optional | `*` (open) | Comma-separated allowlist of the widget's host origins, enforced by CORS and by a server-side check |
| `AELIOS_SPARK_START_SECRET` | recommended in production | unset (open) | Shared secret for start tokens; when set, `/start` requires one (see below) |
| `AELIOS_SPARK_MAX_CONCURRENT_SESSIONS` | optional | `10` | Sessions running at once; `0` disables the cap |
| `AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE` | optional | `5` | Accepted starts per client IP per minute; `0` disables the cap |
| `AELIOS_SPARK_CONFIG` | optional | `./aelios-spark.config.yaml` | Override config file path |

## Securing the agent server

Every session that `/start` accepts creates a Daily room and runs speech
recognition, the LLM and speech synthesis on **your** API keys. So before
the agent server is reachable from the internet, decide who is allowed to
start sessions.

### Why the origin allowlist is not enough

`AELIOS_SPARK_ALLOWED_ORIGINS` tells *browsers* which websites may use the
server. That keeps other websites from embedding your agent, and the
server also refuses browser requests from unlisted origins itself. But the
`Origin` header is only trustworthy when a browser sends it: a script,
`curl`, or any HTTP library can send whatever `Origin` it likes, or none,
and call `/start` directly. Treat the allowlist as protection against
other websites, not as authentication.

### Start tokens: proving a request came through your app

Set a secret on the agent server:

```bash
# packages/agent-server/.env
AELIOS_SPARK_START_SECRET=<long random string>
# e.g. python -c "import secrets; print(secrets.token_urlsafe(32))"
```

From then on `/start` only accepts requests carrying a **start token**: a
short string signed with that secret. Your own backend, which knows the
secret, mints a token whenever the widget asks for one; the widget sends
it in an `Authorization: Bearer` header. Nobody without the secret can
produce a valid token, and the secret never leaves your servers.

Each token

- **expires** quickly (60 seconds by default, never more than 15 minutes),
- works **once** (the server remembers used tokens until they expire), and
- can't be altered: the signature covers its expiry and its random id.

The flow looks like this:

```
Browser (widget) ──1. POST /api/aelios-spark/start-token──▶ Your backend
                 ◀──────────── { token } ────────────────── (checks the visitor, signs with the secret)
Browser (widget) ──2. POST /start + Authorization: Bearer <token>──▶ Agent server
                                                                    (verifies signature, expiry, single use)
```

Because *your* backend decides when to hand out a token, it can apply
whatever rules fit your app: only signed-in users, only certain plans, a
per-account daily limit, and so on. If the token endpoint is public, tokens
still prove the request came through your site, and the session caps below
still apply.

**Minting a token.** The format is
`v1.<expiry unix seconds>.<random id>.<hex HMAC-SHA256 of "v1.<expiry>.<random id>">`.
In Node.js:

```js
import crypto from "node:crypto";

export function mintStartToken(secret, ttlSeconds = 60) {
    const expiry = Math.floor(Date.now() / 1000) + ttlSeconds;
    const nonce = crypto.randomBytes(16).toString("base64url");
    const payload = `v1.${expiry}.${nonce}`;
    const signature = crypto.createHmac("sha256", secret).update(payload).digest("hex");
    return `${payload}.${signature}`;
}

// e.g. with Express, behind your own login check:
app.post("/api/aelios-spark/start-token", requireSignedInUser, (req, res) => {
    res.json({ token: mintStartToken(process.env.AELIOS_SPARK_START_SECRET) });
});
```

In Python, use the helper the agent server ships:

```python
from start_guard import mint_start_token

token = mint_start_token(os.environ["AELIOS_SPARK_START_SECRET"])
```

**Wiring the widget.** Give `configure()` a `startToken` function (see
[Widget config](#widget-config)). The widget calls it before every
`/start` attempt, including retries, because each token works only once.
If the function throws or takes longer than 10 seconds, or the server
answers `401`/`403`, the widget stops and shows a connection error rather
than retrying; handle transient failures inside your own function.

### Session caps

Even with tokens, a bug or a leaked token shouldn't be able to run up an
unbounded bill, so the server also limits:

- **concurrent sessions** (`AELIOS_SPARK_MAX_CONCURRENT_SESSIONS`, default
  10): further starts get `429 Too Many Requests` until a session ends;
- **starts per client IP** (`AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE`,
  default 5): only starts that produce a session count, so a widget
  retrying against a full server or a Daily outage does not lock its own
  visitor out.

A `429` carries a `Retry-After` header; the widget waits that long between
retries, for up to five minutes in total. Behind a reverse proxy, every request appears to come
from the proxy's IP unless uvicorn trusts its `X-Forwarded-For` header
(uvicorn's `FORWARDED_ALLOW_IPS` setting); otherwise the per-IP cap acts as
a global one.

### Daily room settings are chosen by the server

`/start` ignores `dailyRoomProperties` and `dailyMeetingTokenProperties`
in the request body. Those would be applied with your Daily key, so a
caller could otherwise set the room's lifetime, turn on recording, or
change meeting-token rights. The server creates every room and token to
expire shortly after `MAXIMUM_SESSION_DURATION_MINUTES`.

The bot joins with an owner token; the browser gets a separate token
**without** owner rights, so a visitor can't eject the bot or change the
room's settings.

## Where the data flows

1. Browser loads `aelios-spark-widget.js`.
2. Widget reads `data-agent-url` (or `AeliosSpark.configure({ agentUrl })`).
3. Visitor clicks Start → widget POSTs to `${agentUrl}/start` with the
   registered tools, the chosen language, and the chosen mode.
4. Agent server reads `aelios-spark.config.yaml`, merges with the widget body,
   and boots the Pipecat pipeline.
5. WebRTC voice loop runs. Agent calls tools by sending RTVI messages
   back to the widget; widget runs them via the registry and replies.
6. Visitor clicks End (or session caps out). The bot process exits.

Nothing else makes a network call.
