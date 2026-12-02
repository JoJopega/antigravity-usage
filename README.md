# Antigravity Usage

A lightweight, zero-dependency **Antigravity plugin** (UI sidecar + CLI) that displays live official model quotas, prompt cache telemetry, active context window health, and rolling 7-day usage directly in the Antigravity side pane.

<p align="center">
  <img src="assets/screenshot-light.jpg" alt="Antigravity Usage — Light Mode" width="320" />
  &nbsp;&nbsp;
  <img src="assets/screenshot-dark.jpg" alt="Antigravity Usage — Dark Mode" width="320" />
</p>

## Features

- **Official Live Quotas (Weekly + 5h)** — Queries Antigravity's local `LanguageServerService` (`RetrieveUserQuotaSummary` + `GetUserStatus`) for both **Weekly** and **5-hour** remaining percentages and exact reset countdowns across model groups (Gemini Models, Claude and GPT models).
- **Burn Rate & Reset ETA** — Tracks recent quota pace (`%/h`) and warns when your current usage speed would hit 0% before the next reset.
- **Active Session Telemetry** — Model detection, context window usage (`1M` for Gemini 4, `200k` for Claude/GPT), prompt cache hit rate & TTL countdown, turns/API calls, token breakdown, and a recent session switcher.
- **Weekly Activity (7d)** — Rolling 7-day summary calculated from local transcripts (`~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`), including a 7-day bar chart, main chats vs. subagent/background runs, cache hit rate, and model-family breakdown.
- **Antigravity-Native UI** — Clean Light & Dark themes with a one-click toggle.
- **Zero Dependencies** — Single-file Python 3.9+ standard library server + CLI mode (`--cli`).
- **100% Local & Private** — Binds strictly to `127.0.0.1` without wildcard CORS, talks only to your local loopback Antigravity Language Server, and reads local transcript files. No cloud calls, no external packages, no telemetry.

## Requirements

- [Google Antigravity](https://antigravity.google/) (2.0+)
- Python 3.9+
- Linux, macOS, or Windows

## Installation

### Option 1: Antigravity CLI (recommended once published)

```bash
agy plugin install https://github.com/JoJopega/antigravity-usage
```

Or from a local clone:

```bash
git clone https://github.com/JoJopega/antigravity-usage.git
agy plugin install ./antigravity-usage
```

### Option 2: Install script (Linux / macOS)

```bash
git clone https://github.com/JoJopega/antigravity-usage.git
cd antigravity-usage
./install.sh
```

Use `./install.sh --link` to symlink the repository instead of copying (handy for development or dotfiles).

### Option 3: Install script (Windows PowerShell)

```powershell
git clone https://github.com/JoJopega/antigravity-usage.git
cd antigravity-usage
.\install.ps1
```

`install.ps1` automatically detects `python3`, `python`, or `py -3` and adjusts the installed `sidecar.json` if `python3` isn't available on your machine. Use `.\install.ps1 -Link` to create a junction for local development.

### Option 4: Manual install

Copy the plugin directory into `~/.gemini/config/plugins/antigravity-usage/`:

```bash
mkdir -p ~/.gemini/config/plugins
git clone https://github.com/JoJopega/antigravity-usage.git ~/.gemini/config/plugins/antigravity-usage
```

> **Windows note (manual / CLI install):** `sidecars/usage-monitor/sidecar.json` defaults to `"command": "python3"`. If your Windows Python installation only provides `python` (e.g., from python.org rather than the Microsoft Store), change `"command": "python3"` to `"command": "python"` in `~/.gemini/config/plugins/antigravity-usage/sidecars/usage-monitor/sidecar.json`.

## Usage

### Side pane in Antigravity

1. Confirm **Usage Monitor** is enabled under **Customizations > Installed** in Antigravity (restart Antigravity if it does not appear immediately).
2. Click the **`+`** button in the top-right auxiliary pane and select **Usage Monitor**.

### CLI mode

You can also inspect quotas and session stats from your terminal:

```bash
python3 ~/.gemini/config/plugins/antigravity-usage/sidecars/usage-monitor/server.py --cli
```

On Windows PowerShell:

```powershell
python "$env:USERPROFILE\.gemini\config\plugins\antigravity-usage\sidecars\usage-monitor\server.py" --cli
```

## Uninstall

- **In Antigravity:** Open **Customizations > Installed**, select **Usage Monitor**, and click **Uninstall**.
- **Via CLI:** `agy plugin uninstall antigravity-usage`
- **Manually:** Remove `~/.gemini/config/plugins/antigravity-usage/`.

## Disclaimer & Compatibility

- **Unofficial community project:** This is an independent open-source plugin and is not affiliated with, sponsored by, or endorsed by Google. "Google Antigravity" is a trademark of Google LLC.
- **Read-only & 100% local:** This plugin only reads local telemetry and renders it in your local side pane (`127.0.0.1`). It does not access OAuth credentials, does not proxy or call LLM APIs, and makes zero external network requests.
- **Internal interfaces:** Live quota metrics query Antigravity's local Language Server RPCs (`GetUserStatus` and `RetrieveUserQuotaSummary`) via Antigravity's injected environment variables (falling back to local process discovery only when run standalone via `--cli`) and parse local `transcript.jsonl` files. Because these are internal interfaces rather than a versioned public API, field names or formats may change in future Antigravity updates.

## License

MIT — see [LICENSE](LICENSE).
