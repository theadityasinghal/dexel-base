# AGENTS.md: Working Notes for AI Agents

Niche rules, conventions, and startup-breaking gotchas that are not obvious from the code.
Read this before adding cogs, commands, tables, or tools. The README covers features;
this file covers **how not to break things**.

## Environment & Verification

- Use a Python 3.11+ venv with `requirements.txt` installed for import checks and smoke tests.
- There is **no test suite**. Minimum verification for any change:
  1. `python3 -m py_compile <changed files>`
  2. Import smoke test with the venv python (catches missing names, bad imports).
  3. Startup simulation: load every cog into a throwaway `commands.Bot` and walk
     `bot.tree.get_commands()`, asserting each name ≤ 32 and description ≤ 100 chars.
  4. For UI/builders, unit-test pure functions with fake objects (`SimpleNamespace`).
- The bot is started with `python bot.py`. A bad command definition is **fatal at
  startup** (command sync throws and the process exits), so always run the startup
  simulation before considering a change done.

## Hard Rules That Break Startup or Sync

1. **`commands.GroupCog` subclasses MUST pass an explicit `description=` (≤ 100 chars).**
   discord.py falls back to the class docstring as the slash-command group description.
   A long docstring triggers HTTP 400 error 50035 `CommandSyncFailure` at startup and
   the bot exits. Keep the class docstring short or always pass the kwarg.

2. **Every `.py` file under `cogs/` is loaded by `bot.py`'s extension walker**, including
   UI-only helper modules (`*_ui.py`). Any file without an async `setup(bot)` fails with
   `NoEntryPointError` (non-fatal but noisy). UI-only modules must end with:
   ```python
   async def setup(bot: commands.Bot) -> None:
       """Empty setup hook to prevent cog loader errors if imported as extension."""
       pass
   ```

3. **Discord size limits.** Violating any of these fails command sync or message send:
   command/group name ≤ 32 chars, command/group description ≤ 100 chars,
   embed title ≤ 256, embed description ≤ 4096, embed author name ≤ 256,
   field value ≤ 1024, footer ≤ 2048, `TextInput`/`SelectOption` labels ≤ 45/100.
   Truncate user-supplied content defensively.

4. **All new DB tables must be added inside `DatabaseSchema.create_tables()` in
   `utils/db/schema.py`** using `CREATE TABLE IF NOT EXISTS` (+ `CREATE INDEX IF NOT EXISTS`).
   The bot self-migrates at startup; never rely on a manual SQL file being run.

## Codebase Conventions

### Operational limits live in `hyperparams.py`
Every rate limit, quota, feature cap, loop cadence, and agent budget belongs in
`hyperparams.py` at the repo root. Never hardcode a number in a cog or utility.
Import it as `import hyperparams` and reference the constant.

### Database (`utils/db/` package)
- Plain SQL over `asyncpg`; works with **any** Postgres 14+ DSN (`config.DATABASE_URL`).
- Modular architecture: `DatabaseManager` in `utils/db/manager.py` inherits from domain mixins in `utils/db/mixins/` (`ActivityMixin`, `AFKMixin`, `AIMixin`, `AutoLogMixin`, `CountingMixin`, `FeedsMixin`, `GiveawayMixin`, `ModerationMixin`, `RemindersMixin`, `StarboardMixin`, `TicketsMixin`).
- Guild config pattern: `get_<name>_config(guild_id)` returns a **dict with defaults**
  when no row exists; `update_<name>_config(guild_id, **kwargs)` does an
  `INSERT ... ON CONFLICT (guild_id) DO UPDATE` upsert built dynamically.
  Copy `get_starboard_config` / `update_starboard_config` as the reference.
- **JSONB columns** (lists of IDs etc.): the getter must handle `str` (json.loads),
  `list`, and anything else (fallback to `[]`); the setter must `json.dumps()` lists.

### Cogs & slash commands
- Slash commands only. `bot.py` sets `command_prefix="!"` but **no prefix commands
  exist**; do not add any.
- Standard decorator stack: `@app_commands.default_permissions(...)` (when gated),
  `@require_bot_in_guild()` (from `utils/decorators.py`), `@command_cooldown(rate, per)`
  (from `utils/rate_limiter.py`). Note the call syntax on the first two.
- AI-backed commands use `@ai_cooldown()`, which adds the bot-wide AI window.
- DB access inside cogs: use the `_get_db()` fallback helper (check `bot.db_manager`,
  else wrap `bot.db_pool` in a new `DatabaseManager`); copy from any cog.
- Guild permission checks are done **manually inside the command body** (in addition
  to `default_permissions`), sending an ephemeral V2 card on failure. See `/starboard config`.

### UI (Components V2 only; no legacy embeds for interfaces)
- Use `ModernV2LayoutView` + `discord.ui.Container(accent_color=COLOR_DEFAULT)` +
  `discord.ui.Separator` + `TextDisplay` from `utils/ui.py` (pure white `#FFFFFF`).
- Helpers: `create_v2_card_view(...)` for simple cards, `EMOJI_REPLY`/`EMOJI_REPLYCONT`
  for tree-style bullet lists.
- Dashboard pattern: slash command opens a `<name>DashboardView` defined in
  `cogs/<area>/<name>_ui.py`; `interaction_check` restricts to the opener
  (`author_id`); `update_view()` re-fetches config and rebuilds via `build_components()`;
  callbacks wire buttons/selects by assigning `btn.callback = self._handler` on plain
  `discord.ui.Button` objects inside `discord.ui.ActionRow`s.
- Interactive data posts (starboard embeds, log cards sent to channels) may use classic
  `discord.Embed`; V2 is required for control panels/interfaces.
- **No clock timestamps in embed footers.** Never set `Embed.timestamp` or put a
  formatted time ("Today at 11:32 AM") in footer text; Discord already shows each
  message's native send time. Sole exception: embeds that preserve the creation date
  of content that gets deleted. The nuke pin-preservation embeds in
  `cogs/moderation/moderation.py` and `utils/agent/tools/moderation_tools.py` use
  `timestamp=pin_msg.created_at` because the original message is destroyed; keep those.

### Caching across components
Cogs that poll configs per event keep a TTL cache (e.g. `Starboard._config_cache`).
Any write path outside the cog (dashboard view, background job) must invalidate it
via `bot.get_cog("<CogName>").invalidate_config_cache(guild_id)`.
The cog lookup name is the class name (e.g. `get_cog("Starboard")`).

### Reaction-driven features
- Use `on_raw_reaction_*` listeners, never `on_reaction_*`; raw events fire for
  uncached/old messages. Raw payloads carry only IDs; fetch the message to read
  reaction counts. Guard: DMs (`guild_id is None`), the bot's own reactions, and
  self-referential channels (don't process the starboard channel itself).

### AI agent (`utils/agent/`)
- Register tools with the `@registry.register(...)` decorator; declare a
  `required_perm` when the tool maps to a Discord permission so the registry can
  filter it per-caller. Return dicts; on failure include a `recovery_hint` key so
  the LLM can self-correct.
- Destructive/multi-step tools must stage actions and attach an approval view
  (`ctx.staged_actions` / `ctx.attached_view`) instead of executing directly;
  see `moderation_tools.py` and `planning_tools.py` for the pattern.
- External/untrusted content fed to the LLM must be wrapped in `<untrusted_*>` tags
  (see `build_dynamic_system_prompt` in `utils/llm.py`).

## Checklist: Adding a New Feature

1. Tables + accessor methods in `utils/db.py` (`CREATE TABLE IF NOT EXISTS` inside
   `create_tables()`; get/update config pattern; JSONB handling).
2. Cog in the right `cogs/<category>/` folder. GroupCog needs an explicit short
   `description=`; non-GroupCog single commands work too (see `/dehoist`).
3. If the cog has a UI-only `_ui.py` file, append the empty `setup` hook.
4. Any new limits/cadences go in `hyperparams.py`, then wire them in.
5. `cogs/meta/help.py`'s command catalog is a hand-maintained dict; add new commands
   there too (it does not auto-generate).
6. README updates: feature tour table and architecture tree.
7. Verify: `py_compile`, then venv import smoke test, then startup simulation
   (throwaway `commands.Bot`, walk `bot.tree.get_commands()`, assert name ≤ 32
   and description ≤ 100).

## Known Quirks

- `utils/agent/registry.py` has a duplicated unreachable `return res` (~line 339).
- The owner reference in agent system prompts is injected from `config.OWNER_ID`
  at import time; run with `OWNER_ID` unset and the prompts degrade to generic text.
- `cogs/meta/help.py`'s command catalog is hand-maintained (see checklist).
- The bot may log `403 Forbidden ... error log channel` on startup if it lost access
  to the configured Discord error-log channel. That is a server-side permission
  issue, not code.
- `google_web_search` in `external_tools.py` is actually a DuckDuckGo HTML scrape.
  No API key needed, but it is the fragilest external dependency in the agent.
