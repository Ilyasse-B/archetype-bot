# Archetype

Local Solana memecoin agent. One coin at a time, paper fills only.

## Status

The project is in progress.

**Already built:** a LangGraph agent loop on local Ollama `llama3.2:3b` (buy, reject, wait, hold, revise TP/SL, sell, thesis), an optional cloud mode of choice, migration ingest, deterministic filters (including Solana Tracker global fees on every venue), paper trading across the supported AMMs, live peek / market-cap move since last peek, safety and Dexscreener checks, tracked wallets (KOL holder tool), OTC desks lookups, and a localhost dashboard for live status, history, portfolio, and device health.

Cloud mode now also records each finished coin for later training. Searching ends after 60 seconds if the agent has not bought or rejected. After a trade, an agent reject, or that timeout, the coin is watched for 15 minutes.

**Venues:** migrations from **PumpSwap**, **Raydium CPMM** (LaunchLab and any launchpad on it — Float, StonkFun, higher.fun, letsbonk, …), and **Meteora DAMM v2** (DBC / Bags, …). Paper fills work on all three AMMs. Fee-floor checks run on all three; bonding-curve deployer checks stay pump-specific. **OTC desks** is not an AMM: after a filter PASS we look up the mint on otcdesks; if it hits, the agent card gets the reward stock basket.

## How it works

New Solana coins show up when they migrate. Pump grads come through PumpPortal; LaunchLab and Meteora DBC grads come through Helius parsed streams. Both land in a daemon that stays running.

The daemon looks the coin up on the chain through Helius and runs a fixed set of checks. Coins that fail are dropped. Coins that pass are handed to the agent, along with the basic details of the coin (amm, launchpad, quote pairing when non-SOL, and OTC basket when listed). By default that agent runs on local Ollama. Cloud mode uses the same loop and the same tools, with the thinking done by a cloud model of choice.

The agent also has a catalogue of tools it can call when it wants to know more. With what it has, the agent can buy the coin, reject it, or wait. If it has not bought or rejected within 60 seconds, the program closes the coin and still asks for a short reject thesis.

After a buy, the agent keeps thinking in a loop. It can call tools again, update its view of the coin, and change its take-profit and stop-loss. The daemon watches those levels and closes the trade on its own once one of them is hit.

When the trade is over, the agent writes a short thesis: why it bought, and why it did what it did along the way.

In cloud mode, each finished coin is also written under `data/training/coins/`, with every accepted call in order and the thesis last. That recording is on whenever the agent is running in cloud mode. There is no extra start flag. Local Ollama runs do not write those files.

## Setup

```bash
uv sync
cp .env.example .env
```

Fill `ARCHETYPE_HELIUS_API_KEY` and `ARCHETYPE_SOLANA_TRACKER_API_KEY` in `.env`. The fee gate reads Solana Tracker. For the website tool also set `ARCHETYPE_URL_SCANS_API_KEY` and `ARCHETYPE_FIRECRAWL_API_KEY`. For the AI question tool set `ARCHETYPE_GROQ_API_KEY` (Groq). `ARCHETYPE_GEMINI_API_KEY` is optional and unused in v1. For YouTube video and channel text on the first coin card, set `ARCHETYPE_YOUTUBE_API_KEY`. TikTok and Instagram reads need no extra key. Cloud mode also needs `ARCHETYPE_CLOUD_API_KEY`, plus a local model list (see below).

## Local and cloud

The agent can think in either of two modes. The tools, the prompts, and the paper trades stay the same.

**Local** is the default. The model runs on your machine through Ollama (`llama3.2:3b`), or a model of your choice. Start Ollama before the agent loop.

**Cloud** sends each think to an OpenAI-compatible chat API that you configure. The model does not have to run on this machine. It does not get web search or any tool the local agent does not already have. It only sees the prompt and whatever the existing tools return. Thinking is turned off for speed.

To set up your own cloud models:

1. Copy `config/cloud_models.example.yaml` to `config/cloud_models.yaml`. That local file is gitignored.
2. Put your provider's chat base URL and model ids in `config/cloud_models.yaml`. Models are tried in the order listed.
3. Put the API key in `.env` as `ARCHETYPE_CLOUD_API_KEY`.
4. Optional timeouts and logging flags are in `config/default.yaml`.

The example file shows the fields. The agent expects `POST {base_url}/chat/completions`.

Cloud mode is off unless you ask for it when starting:

```bash
uv run python -m archetype.daemon --llm cloud
curl -fsS -X POST "http://127.0.0.1:8765/agent/loop/start?llm=cloud"
```

Without `--llm cloud` and without `llm=cloud`, the daemon and the agent stay on local Ollama. You can also pass `llm=cloud` on the loop start even if the daemon itself was started without the flag.

If a cloud call still fails after the retries, the coin is logged as a system skip. The agent is not asked to write a reject thesis, because the model could not be reached. If every cloud model is unavailable, the agent stops taking new decisions. The daemon stays up until any open paper position is closed by take-profit or stop-loss, then the daemon stops and logs that the cloud models are unreachable. It does not switch back to the local model on its own.

Cloud calls are logged under `data/llm_calls/`. Finished cloud coins are written under `data/training/coins/`, and the 15 minute follow-up watches are written under `data/training/watches/`.

## Run

```bash
systemctl --user start ollama
uv run python -m archetype.daemon
curl -fsS -X POST http://127.0.0.1:8765/agent/loop/start
uv run archetype migrations --follow
```

The daemon does not start the agent loop on its own. It also writes a rotating log to `data/logs/daemon.log`.

While `migrations --follow` is showing a coin, migration lines wait and print after that coin's thesis.

Stop with:

```bash
curl -fsS -X POST http://127.0.0.1:8765/agent/loop/stop
uv run archetype stop
systemctl --user stop ollama
```

If port 8765 is already taken, an old daemon is still up. `uv run archetype stop` clears it.

## CLI

The CLI talks to the daemon.

```bash
uv run archetype status
uv run archetype migrations --follow
uv run archetype migrations --filtered --trade
uv run archetype backlog
uv run archetype peek <MINT>
uv run archetype watch <MINT>
uv run archetype buy <MINT> <SOL>
uv run archetype sell <MINT>
uv run archetype set-profit <MINT> <PCT>
uv run archetype set-loss <MINT> <PCT>
uv run archetype dashboard
uv run archetype archive-runs
```

## Dashboard

A localhost page for looking at this machine. It is not part of the daemon, and it does not start or stop the daemon, the agent, or Ollama.

```bash
uv run archetype dashboard          # http://127.0.0.1:8787/
```

The command opens the browser. `--no-open` leaves it closed. Stop the dashboard with Ctrl+C when you are done looking.

The page has four views:

- **Live.** Migrations as they arrive, and the coin the agent is on. Newest agent lines stay at the top. The focused coin shows live market cap, and the position value after a buy. This view needs the daemon.
- **History.** Every stored migration on this machine. A passed coin opens the chat and the trade or reject.
- **Portfolio.** Paper cash in SOL, and profit or loss from closed trades over a chosen window. An open trade is listed separately.
- **Device.** CPU, memory, disk, and whether the daemon is up.

History, portfolio, and device health still work from saved data when the daemon is down.

## Tools

| Tool | Summary | Status |
|------|---------|--------|
| Filter snapshot | Name, symbol, mcap, socials on filter PASS | complete |
| Coin snapshot | First-think ATH / volume / liquidity / coin type | complete |
| Price peek | Live vault mcap (+ PnL if holding) | complete |
| Price change | Mcap move since last peek, every think | complete |
| metrics | Holders, top10, snipers, bundlers, trades | complete |
| safety | Rugcheck / locks / Tracker risk lines | complete |
| dex | Dexscreener paid + active boosts | complete |
| wallets | Tracked KOL holders + avg rating | complete |
| vamp | Copycat alert vs focus (interrupt; not callable) | complete |
| website | Domain age / URLScans / Firecrawl summary | complete |
| X | Linked tweet / reply-quote chain / account on the coin card (FxTwitter, fed) | complete |
| AI (`ai`) | Ask-anything narrative / news lookup (Groq web) | complete |

