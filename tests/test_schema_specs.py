"""Every module setup spec must point at real tables and columns in utils/db/schema.py."""

import re
import unittest

from utils.db.schema import SCHEMA_SQL
from utils.modules import all_specs


def schema_columns():
    tables = {}
    for match in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\s*\);", SCHEMA_SQL, re.S):
        names = set()
        for line in match.group(2).splitlines():
            words = line.strip().split()
            if words and not words[0].startswith("--") and words[0].upper() not in (
                    "PRIMARY", "UNIQUE", "CONSTRAINT", "FOREIGN", "CHECK"):
                names.add(words[0].strip(',"'))
        tables[match.group(1)] = names
    return tables


class SchemaSpecTests(unittest.TestCase):
    def test_every_spec_field_is_a_column(self):
        tables = schema_columns()
        for spec in all_specs():
            key = spec.key
            if not spec.table:
                continue
            with self.subTest(module=key):
                self.assertIn(spec.table, tables, f"{key}: table {spec.table} is not in the schema")
                missing = [f.key for f in spec.fields if f.key not in tables[spec.table]]
                self.assertEqual(missing, [], f"{key}: fields without a column in {spec.table}")

    def test_tables_are_created_once(self):
        names = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA_SQL)
        self.assertEqual(len(names), len(set(names)))

    def test_no_row_level_security_or_drops(self):
        self.assertNotIn("ROW LEVEL SECURITY", SCHEMA_SQL)
        self.assertNotRegex(SCHEMA_SQL, r"DROP TABLE")


if __name__ == "__main__":
    unittest.main()
