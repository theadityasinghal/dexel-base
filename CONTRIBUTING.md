# Contributing to Dexel Base

First off, thank you for considering contributing to Dexel Base! It is open-sourced as a reference implementation of an autonomous AI agent, a self-migrating database layer, and a Discord Components V2 design system.

Please take a moment to review this document before submitting issues or pull requests.

---

## Code of Conduct

All participants in this project are expected to adhere to our [Code of Conduct](CODE_OF_CONDUCT.md). Please report any unacceptable behavior to [adityaweb101@gmail.com](mailto:adityaweb101@gmail.com).

---

## Development Setup

### Prerequisites

- **Python 3.11+** (Python 3.11 or 3.12 recommended)
- **PostgreSQL 14+**
- **Git**
- *(Optional, for music features)* **Docker** (to run Lavalink v4 via `lavalink/docker-compose.yml`)

### Local Installation

1. **Fork and clone the repository:**
   ```bash
   git clone https://github.com/<your-username>/dexel-base.git
   cd dexel-base
   ```

2. **Create and activate a virtual environment:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate    # On Windows: .venv\Scripts\activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in your test bot credentials:
   ```bash
   cp .env.example .env
   ```
   At minimum for basic testing, supply:
   - `DISCORD_TOKEN` (from the [Discord Developer Portal](https://discord.com/developers/applications))
   - `DATABASE_URL` (`postgresql://user:password@localhost:5432/dexel`)
   - `GOOGLE_LLM_API` (if testing AI agent features)
   - `ENCRYPTION_KEY` (if testing own API keys in `/ai config`)
   - `OWNER_ID` (your Discord User ID)

5. *(Optional)* **Start Lavalink for music development:**
   ```bash
   cd lavalink && docker compose up -d && cd ..
   ```

---

## Architectural Rules & Conventions

Before making changes, please read [`AGENTS.md`](AGENTS.md). Dexel Base has specific conventions designed to prevent fatal startup and command synchronization failures:

### 1. Slash Commands Only
- Do not add prefix commands.
- `commands.GroupCog` subclasses **must** pass an explicit `description=` ($\le 100$ characters). Do not rely on class docstrings, as long docstrings trigger Discord HTTP 400 error 50035 (`CommandSyncFailure`) at startup.
- Follow Discord size limits strictly:
  - Command / group name $\le 32$ chars
  - Command / group description $\le 100$ chars
  - Embed title $\le 256$ chars, description $\le 4096$ chars
  - Field value $\le 1024$ chars, footer $\le 2048$ chars
  - `TextInput` / `SelectOption` labels $\le 45$ / $100$ chars

### 2. UI-Only Helper Modules
- Every `.py` file under `cogs/` is automatically discovered and loaded by `bot.py`'s extension walker.
- Any UI helper file (e.g. `*_ui.py`) **must** include an empty async setup hook at the bottom to prevent `NoEntryPointError`:
  ```python
  async def setup(bot: commands.Bot) -> None:
      """Empty setup hook to prevent cog loader errors if imported as extension."""
      pass
  ```

### 3. Discord Components V2 UI
- All dashboards, control panels, and interactive cards must use **Discord Components V2** (`ModernV2LayoutView` + `discord.ui.Container` + `discord.ui.Separator` + `TextDisplay` from `utils/ui.py`).
- Do not use legacy embeds for control interfaces.
- **No clock timestamps in footers:** Never set `Embed.timestamp` or place formatted clocks in footer text (Discord natively renders message timestamps). The only exception is preserving the creation date of content that is being permanently deleted (e.g. nuke pins).

### 4. Database Schema & Access
- All tables are declared in `SCHEMA_SQL` in `utils/db/schema.py` using `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS`; it is applied on every startup.
- Database access is organized into domain mixins under `utils/db/mixins/`.
- Module settings are read and written with `db.get_module_config(module, guild_id)` / `db.update_module_config(...)`, driven by the module's `ModuleSpec` in `utils/modules/specs/`.
- Handle JSONB columns safely: getters should handle strings (`json.loads`), lists, and fallbacks; setters must serialize lists with `json.dumps()`.

### 5. Tunable Parameters
- Never hardcode numbers, rate limits, feature caps, loop intervals, or agent budgets in cogs or utilities.
- Add all tunable constants to [`hyperparams.py`](hyperparams.py) and import them.

### 6. AI Agent Tools
- AI tools in `utils/agent/tools/` must be registered with `@registry.register(...)` and provide clear recovery hints on failure.
- Destructive or multi-step actions must stage their execution and attach an approval view rather than modifying state immediately.

### 7. Permissions, gates and members
- Who may run a command or press a button comes from `resources/permissions.json` (`@require_perm` / `utils.permissions.check`). Add an entry for every new command or button.
- New command roots belong to a module in `MODULE_CATALOG` (`utils/command_gate.py`); listeners and loops of a module check `bot.guild_registry.is_config_active(...)`.
- Look up members with `utils.members.resolve_member` (the member cache fills in the background).
- `/help` is generated from the command tree, so there is no catalog to update.

---

## Verification & Testing

Before committing or opening a pull request:

1. **Syntax validation:**
   ```bash
   python3 -m py_compile <all modified .py files>
   ```

2. **Test suite** (no Discord token or database needed):
   ```bash
   python -m unittest discover -s tests -t .
   ```
   It loads every cog into a throwaway bot, checks Discord's command limits, renders the setup panels and
   help pages, checks permission keys and member lookups, and covers the AI agent's security fixes.

---

## Submitting Pull Requests

1. **Branch Naming:** Use clear branch names like `feat/starboard-filters`, `fix/counting-overflow`, or `docs/update-readme`.
2. **Commit Messages:** Write concise, descriptive commit messages describing the *why* and *what*.
3. **Fill Out the PR Template:** Complete all items in the pull request checklist to ensure no startup gotchas are introduced.
4. **Keep PRs Focused:** Small, focused PRs are reviewed and merged much faster than sprawling refactors.

---

## Reporting Bugs & Suggesting Features

- **Bugs:** Use the [Bug Report](https://github.com/theadityasinghal/dexel-base/issues/new?template=bug_report.yml) template. Include steps to reproduce, full traceback logs, and your environment.
- **Features:** Use the [Feature Request](https://github.com/theadityasinghal/dexel-base/issues/new?template=feature_request.yml) template. Clearly describe the problem and proposed design.
- **Security Issues:** Please do **not** open public issues for security vulnerabilities. See [`SECURITY.md`](SECURITY.md) for responsible disclosure instructions.
