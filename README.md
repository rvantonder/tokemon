# Tokemon

macOS menu bar + floating overlay for monitoring token usage across LLM services.

<img src="overlay.png" alt="Tokemon overlay" width="400">

Tracks usage for **Claude**, **Codex**, **Gemini**, and **OpenRouter** in a single always-on-top window.

## Install

```bash
curl -L https://github.com/rvantonder/tokemon/releases/download/0.0.7/Tokemon.0.0.7.zip -o Tokemon.zip && unzip -q Tokemon.zip && mkdir -p ~/Applications && ditto Tokemon.app ~/Applications/Tokemon.app && open ~/Applications/Tokemon.app
```

Or download the latest zip from [Releases](https://github.com/rvantonder/tokemon/releases), unzip it, copy `Tokemon.app` to `/Applications` or `~/Applications`, and open it from there. If you are upgrading an existing install, quit Tokemon before replacing the app bundle.

Tokemon keeps its configuration in `~/.config/tokemon/config.json`, outside the app bundle, so replacing `Tokemon.app` does not remove your settings.

### Build from source

```bash
pip install requests rumps pyobjc browser-cookie3 pyinstaller
make restart
```

`dist/Tokemon.app` is a development build artifact. For day-to-day use, run Tokemon from `/Applications` or `~/Applications` instead of keeping it in `dist/`.

## Configuration

Tokemon reads `~/.config/tokemon/config.json` (created from `config.example.json` on first run). You can also open it from the menu bar → **Edit config…**.

```json
{
  "claude": {
    "org_id": "<org-id>",
    "session_cookie": "<cookie>"
  },
  "openrouter": {
    "api_key": "sk-or-v1-..."
  },
  "gemini": {
    "browsers": ["chrome"]
  },
  "codex": {
    "bearer_token": "<token>"
  },
  "codex_accounts": [
    {
      "id": "codex2",
      "label": "Codex2",
      "dot_hex": "#d84b4b",
      "bearer_token": "<second-token>"
    }
  ]
}
```

This gives you the standard rows shown in the overlay: **Claude 5hr** (5h window), **Codex 5hr** (current window), **Claude wk** (7d window), **Codex wk** (7d window), **Gemini 5hr** / **Gemini wk** (agy), **Agy-Claude 5hr** / **Agy-Claude wk** (agy 3P models), **Gemini-app 5hr** / **Gemini-app wk**, and **OpenRouter**. Add entries under `codex_accounts` to monitor additional Codex accounts; each account gets its own `5hr` and `wk` rows. Rows appear in the order their sections (`claude`, `codex`, `codex_accounts`, `gemini`, `gemini_agy`, `claude_agy`, `openrouter`, `extra_services`) appear in `config.json`; enabled sections you leave out (such as `gemini_agy` and `claude_agy`, which turn on whenever `agy` is installed) are listed after them.

### Setup

`codex` remains the primary backward-compatible account. Extra Codex accounts go in `codex_accounts` with a unique `id` and the label you want displayed in Tokemon, for example `Codex2`. You can optionally set `dot_hex` on a Codex account to override its accent color.

The primary `codex` account needs no token either: Tokemon reads your chatgpt.com login cookie from the browser and exchanges it at `chatgpt.com/api/auth/session` for a short-lived access token, refreshing it automatically. `codex.bearer_token` is only a fallback (set `"use_browser_session": false` to use it exclusively). Extra `codex_accounts` still need their own `bearer_token`, since the browser holds only one ChatGPT login.

The **Gemini-app** rows need no credential: Tokemon reads your Google cookies from the browsers listed in `gemini.browsers` (like Claude) and parses the usage embedded in https://gemini.google.com/usage. Stay signed in to Gemini in that browser. Remove the `gemini` block (or set `"disabled": true`) to hide the Gemini-app rows.

The **Gemini** and **Agy-Claude** rows track the separate Antigravity CLI quotas from `agy usage --json` ("Gemini Models" and "Claude and GPT models" 5-hour and weekly limits), which are not counted on gemini.google.com/usage. Both pairs appear automatically when `agy` is installed (on `PATH` or in `~/.local/bin`) and signed in. Set `gemini_agy.agy_path` if it lives elsewhere, or `"gemini_agy": {"disabled": true}` / `"claude_agy": {"disabled": true}` to hide either pair independently.

Paste the following prompt into your favorite AI coding agent and follow it to populate `~/.config/tokemon/config.json`:

````text
Help me set up Tokemon by extracting credentials for the services I use.
Write them to ~/.config/tokemon/config.json using this template:

{
  "claude": {
    "org_id": "<org-id>",
    "session_cookie": "<session-cookie>"
  },
  "openrouter": {
    "api_key": "sk-or-v1-..."
  },
  "codex": {
    "bearer_token": "<bearer-token>"
  },
  "codex_accounts": [
    {
      "id": "codex2",
      "label": "Codex2",
      "dot_hex": "#d84b4b",
      "bearer_token": "<second-bearer-token>"
    }
  }
}
For each service:

**Claude** — I need org_id and session_cookie from claude.ai.
Use Playwright to:
1. Open https://claude.ai/settings/usage (I should already be logged in)
2. Intercept the network request to /api/organizations/<org-id>/usage
3. Extract the <org-id> from the URL
4. Extract the Cookie header value as the session_cookie

**OpenRouter** — I need an API key.
Use Playwright to:
1. Open https://openrouter.ai/settings/keys (I should already be logged in)
2. Copy an existing API key, or create one and copy it

**Codex** — I need one bearer token per ChatGPT account from chatgpt.com.
Use Playwright to:
1. Open https://chatgpt.com (I should already be logged in)
2. Intercept any request to chatgpt.com/backend-api/*
3. Extract the Authorization header value (without the "Bearer " prefix)
4. Put my primary account under `codex.bearer_token`
5. Put any extra accounts under `codex_accounts`

Only configure the services I tell you I use. Skip the rest.
````

### Extra services

You can add custom services via the `extra_services` array in config. Each entry needs an endpoint, auth, and field mappings:

```json
{
  "extra_services": [
    {
      "id":       "my-service",
      "label":    "My LLM",
      "type":     "generic",
      "endpoint": "https://api.example.com/usage",
      "auth": {
        "type":  "bearer",
        "token": "sk-..."
      },
      "fields": {
        "used":  "usage",
        "limit": "limit",
        "reset": "reset_at",
        "unit":  "$"
      }
    }
  ]
}
```

## How it works

Tokemon runs a background thread that polls each configured service's usage API endpoint every 60 seconds. Each service authenticates with the credential you provide (session cookie, API key, or bearer token) and the response is parsed for `used`, `limit`, and `reset` fields. The overlay window is updated in place — no server, no daemon, no background process beyond the app itself. The SwiftBar/xbar plugin variant (`tokemon.1m.py`) relies on xbar's built-in refresh mechanism instead.

> **Disclaimer:** Tokemon is an unofficial personal tool and is not affiliated with, endorsed by, or supported by Anthropic, OpenRouter, OpenAI, or Google. It accesses usage data from each service using credentials you provide (session cookies, API keys, bearer tokens). Those credentials are stored locally in `~/.config/tokemon/config.json` and are sent only to the respective service's own API endpoint. No data is collected, transmitted, or shared by this tool beyond those direct API calls. Use at your own risk. Session cookies and tokens are sensitive — treat the config file like a password and ensure it is not committed to version control or shared.

## License

[Apache 2.0](LICENSE)
