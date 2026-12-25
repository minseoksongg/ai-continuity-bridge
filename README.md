# AI Continuity Bridge

AI Continuity Bridge is a local-first Windows desktop workbench for collecting AI conversations, finding past work, and carrying a task across models and accounts. It combines supported local coding-agent transcripts with conversations captured from Claude, Gemini, and ChatGPT in the browser.

## What it does

- **Browse and continue sessions.** Groups long tool-heavy sessions into episodes and builds handoff packets with recent work, constraints, checkpoints, and the linked workspace's Git state. Handoff packets can be edited, copied, or saved as Markdown.
- **Search conversation history.** Combines SQLite FTS5 full-text search, trigram matching, Korean/English concept expansion, and vector similarity with reciprocal rank fusion. The default 256-dimensional subword vectors work offline; Ollama and Gemini Embedding API are optional providers.
- **Inspect session diagnostics.** Shows context growth, compaction changes, large tool outputs, bulk file-dump patterns, and usage-limit events when the source transcript contains those signals.
- **Connect through MCP.** Exposes session listing, handoffs, vault search, checkpoints, and session audits to MCP clients.
- **Keep data local by default.** Transcripts and the SQLite database are stored on the Windows machine. Selecting Gemini embeddings sends embedding requests to Google's API; the application does not claim that this optional path is offline.

## Supported sources

- Local transcripts: Claude Code (`~/.claude`), Google Antigravity (`~/.gemini/antigravity/brain`), and Codex (`~/.codex/sessions`).
- Browser conversations: Claude, Gemini, and ChatGPT through the included unpacked Chromium extension.

Browser sites can change their page structure, which may affect conversation capture. The extension reads the open supported chat page and sends captured content to the local bridge.

## Run on Windows

Download and run `AIContinuityBridge.exe` if you have a packaged build. The desktop app starts a local service on port `8765`; closing the window leaves the daemon running by default so the extension and MCP server can connect.

To run the daemon without opening the desktop window:

```powershell
.\AIContinuityBridge.exe --daemon
```

Use `stop_daemon.bat` to stop it, or choose **Exit including daemon** in the app settings.

### Load the browser extension

1. Start the desktop app or daemon once so it writes the local pairing token to `extension/local_bridge_config.json`.
2. Open `chrome://extensions` or `edge://extensions` and turn on **Developer mode**.
3. Choose **Load unpacked** and select this repository's `extension` folder.

The extension manifest targets Chrome-compatible browsers and the Claude, Gemini, and ChatGPT websites listed above.

### Register the MCP server

Add an entry like this to your MCP client's configuration, replacing the executable path with the path on your machine:

```json
{
  "mcpServers": {
    "ai-continuity-bridge": {
      "command": "C:\\Path\\To\\AIContinuityBridge.exe",
      "args": ["--mcp"]
    }
  }
}
```

Available tools: `continuity_list_sessions`, `continuity_get_handoff`, `continuity_search_vault`, `continuity_save_checkpoint`, and `continuity_audit_session`.

Available resources: `continuity://latest/handoff` and `continuity://session/{session_id}/handoff`.

Available prompts: `handoff-latest` and `recall-topic`.

## Build from source

Requirements: Windows, Python 3.12 or newer, and the dependencies declared in `pyproject.toml`.

```powershell
python -m pip install .
python build_app.py
```

The build script uses PyInstaller to produce `AIContinuityBridge.exe` in the project directory.

## Local data and security

The database is stored at `data/continuity.db`. The local bridge uses a generated token stored at `data/local_auth.token`; the extension pairing configuration is written to `extension/local_bridge_config.json`. Treat these files as private because they can provide access to conversation data. If Gemini embeddings are selected, the configured embedding text is sent to the Gemini API.

## Project status

AI Continuity Bridge is currently a Windows-focused desktop application. Browser integration depends on the supported sites' page structure, and local transcript coverage depends on the formats emitted by each agent. The repository does not currently document a release download URL or a project license.
