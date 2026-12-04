# aelios-spark-agent-server

The Python voice agent server. Hosts a Pipecat-based pipeline (STT →
LLM with structured-output tool calls → TTS) that the Aelios Spark widget
connects to over WebRTC.

## Run

```bash
cp .env.example .env
# fill in OPENAI_API_KEY, DAILY_API_KEY, DEEPGRAM_API_KEY,
# CARTESIA_API_KEY, GOOGLE_API_KEY

uv sync
uv run python server.py
# 🎙️  Aelios Spark agent server ready!
#    → POST http://0.0.0.0:3002/start to begin a session
```

The server reads agent configuration (persona, special instructions,
knowledge base) from
[`aelios-spark.config.yaml`](aelios-spark.config.yaml) — edit that for your app.

## Endpoints

| Endpoint | What |
|---|---|
| `POST /start` | Widget hits this to start a session. Body carries the registered tools, language, and mode. Server provisions a Daily room and boots the pipeline in-process. |

## Architecture

```mermaid
flowchart LR
    widget["Widget (browser)"]
    subgraph server["Aelios Spark agent server"]
        direction TB
        api["server.py<br/>/start"]
        bot["bot.py<br/>Pipecat pipeline"]
        api --> bot
    end
    widget -->|"POST /start<br/>(tools, language, mode)"| api
    api -->|"Daily room URL"| widget
    widget <==>|"WebRTC audio +<br/>RTVI tool RPC"| bot

    bot --> openai[("OpenAI<br/>LLM")]
    bot --> deepgram[("Deepgram Nova-3<br/>STT — all 37 langs")]
    bot --> cartesia[("Cartesia<br/>TTS")]
    bot --> gemini[("Gemini<br/>history summary")]
    bot -->|"provisions"| daily[("Daily<br/>WebRTC")]
```

Voice flows over WebRTC; tool calls + transcripts flow over the RTVI
data channel.

## Files

```
.
├── server.py                       FastAPI app with /start — provisions a Daily room and runs one bot pipeline in-process per session (asyncio task)
├── bot.py                          assembles the voice pipeline — wires STT → InAppAgentProcessor → TTS → transport
├── aelios-spark.config.yaml                per-deployment config (agent persona, software KB, additional instructions, speech keywords, turn-detection toggle)
│
├── brain/                          the agent loop — LLM call, tool dispatch, state machine
│   ├── processor.py                the main FrameProcessor — priority queue, five wake modes, streaming inference, interruption, idle timer, watchdogs
│   ├── tool_dispatcher.py          tracks pending tool calls per demonstration; stale-result guards (the per-batch timeout handler in processor.py is the single source of truth for "took too long")
│   ├── screenshot_service.py       request_screenshot RTVI round-trip + multimodal-message splicing of the captured JPEG
│   ├── conversation_history.py     bounded message buffer with opportunistic Gemini summarisation when the window overflows
│   ├── agent_output.py              structured-output Pydantic schemas — per-wake gated (`tool_invocations` etc. dropped on wakes where they don't apply)
│   ├── config.py                   `InAppRuntimeConfig` + the two Jinja system-prompt templates (action mode, guide mode)
│   ├── canned_speech.py            pre-written multilingual responses for idle / session-cap / LLM-error / inference-retry-exhausted / batch-ceiling-hit states
│   └── frames.py                   custom frame types specific to the in-app loop — `RankedEnvelope`, `InAppMessageFrame`, `MessageType`
│
├── adapters/                       wrappers between the brain and the outside world (STT, TTS, turn-start, RTVI)
│   ├── languages.py                widget code → Deepgram `Language` enum + Cartesia TTS voice catalogue (drives the 37-language picker)
│   ├── cartesia_tts.py             hardened Cartesia TTS service — skip-empty-text guard + reconnect-on-error
│   ├── turn_start.py               user-turn-start strategy that drops to 1 word while the bot is mid-utterance (lets short interruptions register)
│   ├── rtvi.py                     `AdaptedRTVIProcessor` — RTVI data-channel processor that tags every message with `client`/`bot` origin
│   └── frames.py                   bucket for custom pipeline frames (Pipecat frames flow between processors as the communication primitive); currently holds `SessionOpenFrame`
│
├── tests/                          three-layer pytest suite — see [tests/README.md](tests/README.md)
│   ├── conftest.py                 shared fixtures (autouse env stubs + restore for processor-module constants)
│   ├── harness/                    in-process drivers (no network) — `processor_harness.py`, `fakes.py`, `llm_judge.py`
│   ├── layer1_unit/                pure functions, schemas, Jinja templates, isolatable classes (~300 tests)
│   ├── layer2_processor/           full state machine via the deterministic harness (~140 tests)
│   └── layer3_real_llm/            real OpenAI calls + LLM-judge — `rubrics.yaml` carries 49 scenarios + the two single-shot attention tests
│
├── pyproject.toml                  uv project manifest, pytest config (deselects `llm_judge` by default), ruff config
├── uv.lock                         locked dependency graph
└── .env.example                    template — copy to `.env` and fill in API keys
```

## Configuration

See [`docs/configuration.md`](../../docs/configuration.md) at the repo
root. Two files matter:

- **`aelios-spark.config.yaml`** — agent persona, host software name + TLDR,
  knowledge base (inline `docs:` or path via `docs_file:`), additional
  instructions, speech-keyword bias, turn-detection toggle (language
  and mode are NOT here — the visitor picks both at session start)
- **`.env`** — provider API keys, optional `AELIOS_SPARK_ALLOWED_ORIGINS`,
  `AELIOS_SPARK_START_SECRET`, session caps, tuning knobs

## Auth

Every session `/start` accepts runs on your API keys, so the server
checks three things before creating anything (see
[`start_guard.py`](start_guard.py)):

- **Origin allowlist** — browser requests from origins outside
  `AELIOS_SPARK_ALLOWED_ORIGINS` are refused. This stops other websites,
  but not scripts or `curl`, which can send any `Origin`.
- **Start tokens** — with `AELIOS_SPARK_START_SECRET` set, `/start`
  requires a short-lived, single-use token minted by your backend with
  that secret (`start_guard.mint_start_token`, or the few lines of Node
  in the docs). This is what keeps non-browser callers out.
- **Session caps** — concurrent sessions and accepted starts per IP are
  capped (`AELIOS_SPARK_MAX_CONCURRENT_SESSIONS`,
  `AELIOS_SPARK_MAX_STARTS_PER_IP_PER_MINUTE`).

```bash
# Localhost demo — open (default)
# AELIOS_SPARK_ALLOWED_ORIGINS unset → "*", no start secret

# Production
AELIOS_SPARK_ALLOWED_ORIGINS=https://app.example.com,https://staging.example.com
AELIOS_SPARK_START_SECRET=<long random string>
```

Full walkthrough, including how your backend mints tokens and how the
widget sends them:
[Securing the agent server](../../docs/configuration.md#securing-the-agent-server).

## Tests

```bash
uv run pytest                # default: skips llm_judge (slow, billed)
uv run pytest -m llm_judge   # only the real-LLM scenarios
```

Three layers, in increasing fidelity — full guide at
[`tests/README.md`](tests/README.md):

1. **Layer 1 unit** (~300 tests, <1s) — Jinja templates, Pydantic
   schemas, the dispatcher, the history buffer, the screenshot service.
2. **Layer 2 processor** (~140 tests, ~5s) — full state machine via an
   offline harness that scripts the LLM with deterministic dicts.
3. **Layer 3 real-LLM** (~50 scenarios, billed) — actual OpenAI
   calls graded by a separate judge LLM. The 49 conversation
   scenarios live in
   [`tests/layer3_real_llm/rubrics.yaml`](tests/layer3_real_llm/rubrics.yaml)
   and run via one parametrised test; two additional tests cover
   screenshot reasoning and guide-mode pointing. Opt-in only.
