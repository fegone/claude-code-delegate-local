# Contributing to claude-code-delegate-local

Issues, pull requests, and discussions are welcome.

## Quick start for developers

```bash
git clone https://github.com/fegone/claude-code-delegate-local.git
cd claude-code-delegate-local
uv sync
```

Run a smoke test against a local backend:

```bash
DELEGATE_LOCAL_KEY=your-key uv run python server.py
# Starts MCP on stdio. Press Ctrl+C to stop.
```

Test the tools manually from a Python REPL:

```python
import asyncio, server
server.LITELLM_URL = "http://localhost:4000/v1/messages"
server.LITELLM_KEY = "your-key"
print(asyncio.run(server.local_backend_status()))
print(asyncio.run(server.list_local_agents()))
```

## How suggestions are handled

Start an idea in the Ideas category of [GitHub Discussions](https://github.com/fegone/claude-code-delegate-local/discussions) or open a [feature request](https://github.com/fegone/claude-code-delegate-local/issues/new?template=feature_request.yml).

Maintainers use these labels to track suggestions.

- `idea` for a proposal under consideration.
- `needs-info` when more detail is needed.
- `accepted` when maintainers approve the proposal.
- `wontfix` when the proposal is declined.

Accepted suggestions move forward through a pull request. Report security issues privately using the [security policy](SECURITY.md).

## Submitting changes

1. For significant changes, start with a discussion or feature request.
2. Fork the repo, create a feature branch (`feat/your-feature` or `fix/your-bug`).
3. Keep each pull request focused on one change.
4. Add a CHANGELOG entry under `[Unreleased]` if your change is user-visible.
5. If you add a new model prefix to the dual-format routing, document it in `docs/CONFIGURATION.md`.

## Code style

- Python 3.11+ (matches the `.python-version` in the repo).
- Type hints on public functions.
- `httpx` for HTTP (already a dep).
- Keep dependencies minimal to keep the MCP server small.
- Match the existing module layout: helpers grouped by section with comment dividers (`# ────...`).

## Testing changes

No formal test suite yet (PRs welcome to add one). For now, the minimum bar before submitting is:

1. `local_backend_status()` returns successfully against your backend.
2. `list_local_agents()` returns at least one agent.
3. `delegate_to_local_agent` with a tiny task (e.g., "write 'hello world' to /tmp/hi.txt") completes in 1-2 turns without errors.
4. If you touched the OpenAI-format codepath, repeat #3 with a `deepseek-*` or `openai-*` model.

## Reporting bugs

Use the [bug report form](https://github.com/fegone/claude-code-delegate-local/issues/new?template=bug_report.yml). Include the relevant details below and redact secrets, private hosts and paths, and personal data.

- Backend type (LiteLLM proxy / llama.cpp direct / Ollama / DeepSeek direct / etc.)
- Model name as configured
- The tool call and relevant response JSON, both redacted
- Server logs if available (`uv run python server.py` and copy stderr)

For HTTP 4xx errors from the backend, the response body is usually the most informative part.

## Things we'd love help with

- A small pytest-based test suite (mocked backend, no real network calls).
- Sample agent definitions in `examples/agents/` to make first-run easier.
- A walkthrough video or GIF for the README.
- Translations of the README to other languages (currently EN/ES).
- A Docker compose file that bundles LiteLLM + sample local model + this MCP for one-command setup.

## License

By contributing you agree your contributions are licensed under the project's MIT license.
