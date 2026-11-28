"""Every local import (including imports inside functions) names a module and attribute that exist.

Lazy imports only fail when their code path runs, so they are resolved statically here.
"""

import ast
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = ("utils", "cogs", "config", "hyperparams", "bot")


def module_file(name):
    path = os.path.join(ROOT, *name.split("."))
    for candidate in (path + ".py", os.path.join(path, "__init__.py")):
        if os.path.isfile(candidate):
            return candidate
    return "<namespace>" if os.path.isdir(path) else None


def top_level_names(path):
    tree = ast.parse(open(path).read())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node in tree.body:
            names.add(node.name)
    for node in tree.body:
        for sub in ast.walk(node):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and isinstance(node, (ast.If, ast.Try)):
                names.add(sub.name)
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store) and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(sub.id)
            if isinstance(sub, (ast.Import, ast.ImportFrom)) and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for alias in sub.names:
                    names.add((alias.asname or alias.name).split(".")[0])
    return names


class ImportTests(unittest.TestCase):
    def test_local_imports_resolve(self):
        problems = []
        files = ["bot.py", "config.py"]
        for base in ("cogs", "utils"):
            for dirpath, _, fs in os.walk(os.path.join(ROOT, base)):
                files += [os.path.relpath(os.path.join(dirpath, f), ROOT) for f in fs if f.endswith(".py")]
        for rel in files:
            tree = ast.parse(open(os.path.join(ROOT, rel)).read())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module \
                        and node.module.split(".")[0] in LOCAL:
                    target = module_file(node.module)
                    if target is None:
                        problems.append(f"{rel}:{node.lineno} no module {node.module}")
                        continue
                    have = top_level_names(target) if target != "<namespace>" else set()
                    for alias in node.names:
                        if alias.name != "*" and alias.name not in have and not module_file(f"{node.module}.{alias.name}"):
                            problems.append(f"{rel}:{node.lineno} {node.module} has no {alias.name}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
