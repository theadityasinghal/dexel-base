"""Every table named in SQL inside utils/ and cogs/ is created by utils/db/schema.py."""

import os
import re
import unittest

from utils.db.schema import SCHEMA_SQL

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TABLE_RE = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_][a-z0-9_]*)\b")
IGNORED = {"set", "the", "a", "each", "excluded", "unnest", "jsonb_array_elements", "generate_series", "information_schema",
           "pg_catalog", "values", "select", "lateral"}


class TableReferenceTests(unittest.TestCase):
    def test_tables_exist(self):
        created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA_SQL))
        missing = set()
        for base in ("utils/db/mixins", "cogs", "utils"):
            for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
                for f in files:
                    if not f.endswith(".py"):
                        continue
                    src = open(os.path.join(dirpath, f)).read()
                    for sql in re.findall(r'"""(.*?)"""|"((?:SELECT|INSERT|UPDATE|DELETE)[^"]*)"', src, re.S):
                        text = sql[0] or sql[1]
                        if not re.search(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", text):
                            continue
                        for t in TABLE_RE.findall(text):
                            if t not in created and t not in IGNORED and "_" in t:
                                missing.add(f"{f}: {t}")
        self.assertEqual(sorted(missing), [])


if __name__ == "__main__":
    unittest.main()
