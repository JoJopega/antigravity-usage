# Antigravity Usage

A lightweight, zero-dependency **Antigravity 2.0 sidecar** that displays live official model quotas, prompt cache telemetry, active context window health, and rolling 7-day usage directly in the Antigravity side pane.

<p align="center">
  <img src="assets/screenshot-light.jpg" alt="Antigravity Usage — Light Mode" width="320" />
  &nbsp;&nbsp;
  <img src="assets/screenshot-dark.jpg" alt="Antigravity Usage — Dark Mode" width="320" />
</p>

## Features

- **Official Live Quotas (Weekly + 5h)** — Queries Antigravity's local `LanguageServerService` (`RetrieveUserQuotaSummary` + `GetUserStatus`) for both **Weekly** and **5-hour** remaining percentages and exact reset countdowns across model groups (Gemini Models, Claude and GPT models).
- **Burn Rate & Reset ETA** — Tracks recent quota pace (`%/h`) and warns when your current usage speed would hit 0% before the next reset.
- **Active Session Telemetry** — Model detection, context window usage (`1M` for Gemini 4, `200k` for Claude/GPT), prompt cache hit rate & TTL countdown, turns/API calls, token breakdown, and a recent session switcher.
- **Weekly Activity (7d)** — Rolling 7-day summary calculated from local transcripts (`~/.gemini/antigravity/brain/*/transcript.jsonl`), including a 7-day bar chart, main chats vs. subagent/background runs, cache hit rate, and model-family breakdown.
- **Antigravity-Native UI** — Clean Light & Dark themes with a one-click toggle.
- **Zero Dependencies** — Single-file Python 3.10+ standard library server + CLI mode (`--cli`).
- **100% Local** — Talks only to your local `127.0.0.1` Antigravity Language Server and reads local transcript files. No cloud calls, no external packages, no telemetry.

## Requirements

- [Google Antigravity](https://antigravity.google/) (2.0+)
- Python 3.10+
- Linux (uses `/proc` as a fallback when `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN` are not set)

## Installation

### Quick install

```bash
git clone https://github.com/JoJopega/antigravity-usage.git
cd antigravity-usage
./install.sh
```

Use `./install.sh --link` if you prefer symlinking the files instead of copying (handy for development or dotfiles).

### Manual install

Copy `server.py` and `sidecar.json` into `~/.gemini/config/sidecars/antigravity-usage/`:

```bash
mkdir -p ~/.gemini/config/sidecars/antigravity-usage
cp server.py sidecar.json ~/.gemini/config/sidecars/antigravity-usage/
```

## Usage

### Side pane in Antigravity

1. Restart Antigravity (or let it pick up the new sidecar).
2. Click the **`+`** button in the top-right auxiliary pane and select **Usage Monitor**.

### CLI mode

You can also inspect quotas and session stats from your terminal:

```bash
python3 ~/.gemini/config/sidecars/antigravity-usage/server.py --cli
```

## Uninstall

```bash
rm -rf ~/.gemini/config/sidecars/antigravity-usage
pkill -f "antigravity-usage/server.py" || true
```

## License

MIT — see [LICENSE](LICENSE).
