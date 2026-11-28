# AGENTS.md: Working Notes for AI Agents

Niche rules, conventions, and startup-breaking gotchas that are not obvious from the code.
Read this before adding cogs, commands, tables, or tools. The README covers features;
this file covers **how not to break things**.

## Environment & Verification

- Use a Python 3.11+ venv (`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`).
- Tests live in `tests/` (plain `unittest`, no Discord token or database needed):
  `.venv/bin/python -m unittest discover -s tests -t .`
- Minimum verification for any change:
  1. `python -m py_compile <changed files>`
  2. The test suite. `tests/test_startup.py` loads every cog into a throwaway bot, checks Discord's
     command limits, renders every help page and checks every permission key used in code exists.
  3. For UI/builders, unit-test pure functions with fake objects (`SimpleNamespace`); see the
     setup-panel tests (`tests/test_setup_*.py`) for the pattern.
- The bot is started with `python bot.py`. A bad command definition is **fatal at startup**
  (command sync throws and the process exits).

## Hard Rules That Break Startup or Sync

1. **`commands.GroupCog` subclasses MUST pass an explicit `description=` (≤ 100 chars).**
   discord.py falls back to the class docstring as the group description; a long docstring makes
   command sync fail (HTTP 400, error 50035) and the bot exits.

2. **Every `.py` file under `cogs/` is loaded by `bot.py`'s extension walker**, including UI-only
   helper modules (`*_ui.py`, `giveaways/logic.py`). Any file without an async `setup(bot)` fails with
   `NoEntryPointError`. UI-only modules end with:
   ```python
   async def setup(bot: commands.Bot) -> None:
       """Empty setup hook to prevent cog loader errors if imported as extension."""
       pass
   ```

3. **Discord size limits.** command/group name ≤ 32, description ≤ 100, 25 options and 25 subcommands,
   embed title ≤ 256, embed description ≤ 4096, field value ≤ 1024, footer ≤ 2048, `TextInput`/`SelectOption`
   labels ≤ 45/100, 40 components per V2 message, and **never an empty `ActionRow`** (Discord rejects it).
   Truncate member-supplied content defensively.

4. **Every table lives in `utils/db/schema.py`** (`SCHEMA_SQL`, applied on every startup). It must stay
   idempotent: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`. Every column a mixin or a
   `ModuleSpec` field uses must exist there (`tests/test_schema_specs.py` checks the specs).

## Codebase Conventions

### Operational limits live in `hyperparams.py`
Every rate limit, quota, feature cap and agent budget belongs in `hyperparams.py`. Never hardcode a
number in a cog or utility; `import hyperparams` and reference the constant. Remove a constant when
nothing reads it.

### Database (`utils/db/` package)
- Plain SQL over `asyncpg`; works with any Postgres 14+ DSN (`config.DATABASE_URL`).
- `DatabaseManager` (`utils/db/manager.py`) inherits from the domain mixins in `utils/db/mixins/`.
- `bot.get_db()` is a plain method (never `await` it). Cogs use their `_get_db()` helper or
  `bot.db_manager`.
- Module settings go through `db.get_module_config(module, guild_id)` / `db.update_module_config(...)`
  (`utils/db/mixins/module_config.py`), driven by the module's `ModuleSpec`.
- **JSONB columns**: the getter handles `str` (json.loads), `list`, and anything else (fallback `[]`);
  the setter `json.dumps()` lists.
- Snowflakes are `BIGINT`. Writes are never retried by the pool proxy (a retry after a lost commit
  would apply the write twice); reads are retried once.

### Gates (module on/off and command rules)
- **configGate** = "is this module's background work (listeners, loops, polling) on in this server?"
  Stored only in `guild_gates.config_gates`. Defaults are in `MODULE_CATALOG` (`utils/command_gate.py`):
  OFF for modules with constant listeners or polling, ON otherwise. A catalogued module without a
  configGate (moderation, music, ai, utility) always counts as active.
- **commandGate** = "may members use this module's commands and buttons here?" Stored in
  `guild_gates.command_modules` / `command_commands`, edited in `/dashboard`.
- While a module is off, its commands are refused except its `config_command` and any
  `config_gate_exempt` roots.
- **Write only through `utils/gates.py`** (`set_config_gate`, `set_module_commands_enabled`,
  `update_command_rules`); they invalidate every cache involved.
- **Every listener and `tasks.loop` in a gated module checks
  `await bot.guild_registry.is_config_active(guild_id, "<module>")`** before acting. Pure housekeeping is exempt.
- New module or command root? Add it to `MODULE_CATALOG`; a new view package goes in
  `VIEW_MODULE_PREFIXES` so its buttons obey the commandGate. `tests/test_startup.py` fails on a root
  command that belongs to no module.
- `DynamicItem` callbacks bypass the view gate, so they call `CommandGate.check_component` and
  `guild_registry.is_config_active` themselves (see `cogs/giveaways/giveaway_ui.py`).

### Permissions (`resources/permissions.json`)
- Single source of truth for who may run every slash command and component action. Use
  `@require_perm("<module>", "<command name>")` (`utils/permissions.py`) on slash commands and
  `check(member, module, kind, key, record_owner_id=...)` in views. Never hardcode
  `has_permissions(...)` or ad-hoc `guild_permissions.X` checks for member access.
- Do NOT use `@app_commands.default_permissions(...)`: commands stay visible to everyone and the
  JSON decides who may run them. Bot-permission checks (can Dexel post here?) stay in code.
- A missing entry inherits the module default, so add an entry for every new command or button
  (`tests/test_startup.py` checks keys used in code exist).
- Pings: any send containing member-written text or a member-chosen role uses
  `utils.mentions.allowed_mentions_for(member, channel, roles=[...])`.

### Members (`utils/members.py`)
- The bot starts without chunking; `MemberLoader` loads every server's member list in the background.
  Until then `guild.get_member`, `guild.members` and `role.members` only know members Dexel has seen,
  so a cache miss is never "not a member".
- IDs from pickers, the DB or the AI go through `await resolve_member(guild, id)`; whole-server or
  whole-role loops call `await ensure_chunked(guild)` first. Display names use `person_name`.
- `tests/test_member_lookups.py` fails on any raw `.get_member(`, `guild.members`, `role.members` or
  `.chunk(` outside `utils/members.py` unless the line ends with `# cache-ok: <reason>`.
- A permission check that can't find the member fails **closed**.

### Cogs & slash commands
- Slash commands only; no prefix commands.
- Decorator stack: `@require_bot_in_guild()` (`utils/decorators.py`), `@command_cooldown(rate, per)`
  (`utils/rate_limiter.py`), `@require_perm(...)`. AI-backed commands add `@ai_cooldown()`.
- Services that buttons, commands and the AI share live on the cog and return `(ok, text)`
  (e.g. `Tickets.close_ticket`); every caller uses the same one.

### UI (Components V2 only for interfaces)
- `ModernV2LayoutView` + `discord.ui.Container` + `TextDisplay`/`Separator` from `utils/ui.py`.
  Cards are plain white; module themes in `utils/theme.py` only map words to icons.
- Icons come from `utils/icons.py` (unicode, no uploaded app emojis), so panels work with any bot token.
- **Setup panels** (`/<module> setup`, or the bare `/greetings`, `/autolog`, `/dehoist`, `/feeds`) use
  `utils/modules/panel.py`: a `ModuleSpec` in `utils/modules/specs/<module>.py` (fields, defaults,
  `is_ready`, a 1-click `TargetStage`) and a `SetupPanel` subclass in `cogs/<area>/<module>_ui.py`.
  Home page: status, a short "how it works", `[Settings] [Turn on/off] [More]`, then
  `[1-click setup] [Step by step]`. Panels are public; results go out as separate ephemeral messages.
- Interactive data posts (starboard, log cards) may use classic `discord.Embed`.
- **No clock timestamps in embed footers.** Discord shows each message's send time. Sole exception:
  embeds that preserve the creation date of deleted content (nuke pin preservation).

### Caching across components
Cogs that read config per event keep a TTL cache. Writes outside the cog invalidate it through
`utils.config_cache.ConfigCacheManager.invalidate_guild(bot, guild_id, module)`.

### Reaction-driven features
Use `on_raw_reaction_*` listeners, never `on_reaction_*`. Guard DMs, the bot's own reactions and
self-referential channels.

### AI agent (`utils/agent/`)
- Register tools with `@registry.register(...)`; declare `required_perm` when the tool needs a Discord
  permission (the registry checks the caller, and plan Execute re-checks it). Tools that read or act on
  another channel check the caller can read it (`caller_cannot_read` in `discord_tools.py`).
- `*_id` integer params are sent to the model as strings and converted back (snowflakes lose digits as
  JSON numbers); `registry.execute` drops unknown arguments, coerces types and reports missing ones.
- Destructive or multi-step tools stage actions (`ctx.staged_actions` / `ctx.attached_view`) instead of
  executing directly. Tools that change something run in the model's order (`registry.is_mutation`).
- Outbound HTTP to a member- or model-supplied URL goes through `utils.network.safe_get` /
  `check_url_safe` (SSRF guard, every redirect re-checked, body capped).
- **AI failures are typed**: the runner raises `utils.ai_errors.AIUnavailableError`, never returns
  "⚠️ ..." text. Members see `utils/ai_error_ui.notify(...)`; the raw error goes to the error log.
- Token spend goes through `ai_cache.record_token_consumption` (or provider telemetry for own keys)
  so quotas stay correct.
- Own provider keys need `ENCRYPTION_KEY`; there is no fallback secret.
- External content fed to the LLM is wrapped in `<untrusted_*>` tags.

## Checklist: Adding a New Feature

1. Table(s) in `utils/db/schema.py`, methods in `utils/db/mixins/<area>.py`.
2. Cog in the right `cogs/<area>/` folder (GroupCog with a short `description=`).
3. A `ModuleSpec` and `SetupPanel` if it has settings; add it to `MODULE_CATALOG` and
   `VIEW_MODULE_PREFIXES`.
4. Permission entries in `resources/permissions.json`.
5. Listeners and loops check the configGate.
6. Limits in `hyperparams.py`.
7. README: feature table and project tree. `/help` builds itself from the command tree.
8. Run the test suite.

## Known Quirks

- The owner reference in agent system prompts comes from `config.OWNER_ID` at import time; with it
  unset the prompts use generic text.
- The bot may log `403 Forbidden ... error log channel` if it lost access to a configured log channel.
  That is a server-side permission issue, not code.
- The web search fallback in `external_tools.py` scrapes DuckDuckGo HTML when no `KEENABLE_API_KEY` is set;
  it is the most fragile external dependency in the agent.
- The SSRF guard checks the address before each request, so a host that changes its DNS answer between
  the check and the request (DNS rebinding) isn't covered.
