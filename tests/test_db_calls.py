"""Every awaited DatabaseManager call targets a coroutine method, and non-awaited ones a plain method.

A method that becomes a plain/static function while callers still `await` it (or the other way round)
only fails when that code path runs, so this checks the call sites statically.
"""

import ast
import inspect
import os
import re
import unittest

from utils.db import DatabaseManager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_NAMES = {"db", "self.db", "self.bot.db_manager", "bot.db_manager", "ctx.db", "self.db_manager",
            "interaction.client.db_manager", "self"}


def receiver(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return ""


class DbCallTests(unittest.TestCase):
    def test_awaits_match_method_kind(self):
        methods = {name: obj for name, obj in inspect.getmembers(DatabaseManager) if not name.startswith("__")}
        problems = []
        for base in ("cogs", "utils"):
            for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
                for f in files:
                    if not f.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, f)
                    in_mixin = "utils/db/mixins" in path.replace(os.sep, "/")
                    tree = ast.parse(open(path).read())
                    awaited = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Await)}
                    # Coroutines handed to create_task / gather / wait_for count as awaited.
                    for n in ast.walk(tree):
                        if isinstance(n, ast.Call) and receiver(n.func).split(".")[-1] in (
                                "create_task", "gather", "ensure_future", "wait_for", "shield"):
                            awaited.update(id(a) for a in n.args)
                    for call in ast.walk(tree):
                        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                            continue
                        recv = receiver(call.func.value)
                        if recv == "self" and not in_mixin:
                            continue
                        if recv not in DB_NAMES:
                            continue
                        name = call.func.attr
                        if name not in methods:
                            continue
                        is_coro = inspect.iscoroutinefunction(methods[name])
                        was_awaited = id(call) in awaited
                        if was_awaited and not is_coro:
                            problems.append(f"{os.path.relpath(path, ROOT)}:{call.lineno} awaits plain {name}()")
                        if is_coro and not was_awaited and re.match(r"(get|set|update|add|delete|create)_", name) \
                                and recv != "self":
                            problems.append(f"{os.path.relpath(path, ROOT)}:{call.lineno} forgets await on {name}()")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
