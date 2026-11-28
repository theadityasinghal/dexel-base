## Description

<!-- Provide a brief summary of the changes introduced in this pull request and the motivation behind them. -->

## Related Issue

<!-- Link the issue this PR fixes or addresses. Example: Fixes #123 or Closes #456 -->
Fixes #

## Type of Change

- [ ] :bug: Bug fix (non-breaking change fixing an issue)
- [ ] :sparkles: New feature (non-breaking change adding functionality)
- [ ] :zap: Performance improvement
- [ ] :recycle: Code refactoring / cleanup
- [ ] :memo: Documentation update
- [ ] :boom: Breaking change (fix or feature that alters existing behavior or schema)

## Engineering & Architecture Checklist

Please verify each item based on the guidelines in [`AGENTS.md`](../AGENTS.md) and [`CONTRIBUTING.md`](../CONTRIBUTING.md):

- [ ] **Compilation & tests:** `python3 -m py_compile` passes on modified files and `python -m unittest discover -s tests -t .` passes.
- [ ] **Operational limits:** No limits, quotas, budgets, or cadences are hardcoded in cogs or utilities; all tunable numbers live in `hyperparams.py`.
- [ ] **GroupCog description:** All `commands.GroupCog` subclasses define an explicit `description=` ($\le 100$ characters).
- [ ] **Discord size limits:** Command names $\le 32$ chars, command descriptions $\le 100$ chars, embed titles $\le 256$ chars, field values $\le 1024$ chars.
- [ ] **UI helper setup hook:** Any helper `.py` module inside `cogs/` (such as `*_ui.py`) has the empty `async def setup(bot)` entry point.
- [ ] **Database changes:** Any new tables or indices are declared in `SCHEMA_SQL` in `utils/db/schema.py` using `IF NOT EXISTS`.
- [ ] **Components V2 design system:** Control panels and dashboards use Components V2 (`ModernV2LayoutView` + `Container`). No legacy embeds for UI panels; no clock timestamps in embed footers.
- [ ] **Permissions & gates:** New commands/buttons have entries in `resources/permissions.json`, belong to a module in `MODULE_CATALOG`, and their listeners check the module's configGate.
- [ ] **Documentation:** `README.md` and/or `AGENTS.md` have been updated if new features, cogs, or architectures were introduced.

## Screenshots / UI Cards (if applicable)

<!-- If your changes affect Discord Components V2 cards or interactive views, attach screenshots here. -->
