"""Member lookups must not trust a partial cache (see utils/members.py).

The guardrail fails on any raw cache read of members (`.get_member(`, `guild.members`, `role.members`,
`guild.chunk(`) outside utils/members.py unless the line says why it's safe with `# cache-ok: <reason>`.
The helper tests use fake guilds.
"""

import asyncio
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from utils import members as M

ROOT = Path(__file__).resolve().parent.parent
SCAN = ["cogs", "utils", "api", "bot.py"]
PATTERN = re.compile(r"\.get_member\(|\b\w*(?:guild|role|Guild|Role)\.members\b|\b(?:g|r)\.members\b|\.chunk\(")
MARKER = re.compile(r"#\s*cache-ok:\s*\S")


def _files():
    for entry in SCAN:
        path = ROOT / entry
        yield from ([path] if path.is_file() else sorted(path.rglob("*.py")))


class GuardrailTests(unittest.TestCase):
    def test_no_raw_member_cache_reads(self):
        problems = []
        for path in _files():
            rel = path.relative_to(ROOT).as_posix()
            if rel == "utils/members.py":
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if PATTERN.search(line) and not MARKER.search(line):
                    problems.append(f"{rel}:{n}: {line.strip()[:120]}")
        self.assertEqual(problems, [], "Use utils/members.py (resolve_member, resolve_members, ensure_chunked, "
                                       "person_name) or add `# cache-ok: <reason>`:\n" + "\n".join(problems))


def _member(uid):
    return SimpleNamespace(id=uid, display_name=f"m{uid}", display_avatar=SimpleNamespace(url=f"a{uid}"))


def _guild(cached=(), chunked=False, gid=1):
    cache = {m.id: m for m in cached}
    g = MagicMock()
    g.id = gid
    g.chunked = chunked
    g.get_member = lambda uid: cache.get(uid)
    g.fetch_member = AsyncMock()
    g.query_members = AsyncMock(return_value=[])
    g.chunk = AsyncMock()
    return g


def run(coro):
    return asyncio.run(coro)


class ResolveMemberTests(unittest.TestCase):
    def test_cache_hit_makes_no_request(self):
        g = _guild([_member(5)])
        self.assertEqual(run(M.resolve_member(g, 5)).id, 5)
        g.fetch_member.assert_not_called()

    def test_miss_on_unloaded_guild_fetches(self):
        g = _guild()
        g.fetch_member.return_value = _member(7)
        self.assertEqual(run(M.resolve_member(g, "7")).id, 7)
        g.fetch_member.assert_awaited_once_with(7)

    def test_miss_on_loaded_guild_means_not_a_member(self):
        g = _guild(chunked=True)
        self.assertIsNone(run(M.resolve_member(g, 7)))
        g.fetch_member.assert_not_called()

    def test_not_found_is_none(self):
        g = _guild()
        g.fetch_member.side_effect = discord.NotFound(MagicMock(status=404), "nope")
        self.assertIsNone(run(M.resolve_member(g, 7)))

    def test_bad_input(self):
        self.assertIsNone(run(M.resolve_member(None, 1)))
        self.assertIsNone(run(M.resolve_member(_guild(), "abc")))


class ResolveMembersTests(unittest.TestCase):
    def test_batches_misses_through_one_query(self):
        g = _guild([_member(1)])
        g.query_members.return_value = [_member(2), _member(3)]
        got = run(M.resolve_members(g, [1, 2, "3", 2, None]))
        self.assertEqual(sorted(got), [1, 2, 3])
        g.query_members.assert_awaited_once()
        self.assertEqual(g.query_members.await_args.kwargs["user_ids"], [2, 3])

    def test_splits_into_hundreds(self):
        g = _guild()
        run(M.resolve_members(g, range(1, 251)))
        self.assertEqual(g.query_members.await_count, 3)

    def test_loaded_guild_skips_query(self):
        g = _guild([_member(1)], chunked=True)
        self.assertEqual(list(run(M.resolve_members(g, [1, 2]))), [1])
        g.query_members.assert_not_called()

    def test_query_failure_falls_back_to_fetch(self):
        g = _guild()
        g.query_members.side_effect = RuntimeError("no intent")
        g.fetch_member.return_value = _member(9)
        self.assertEqual(list(run(M.resolve_members(g, [9]))), [9])


class EnsureChunkedTests(unittest.TestCase):
    def test_concurrent_calls_load_once(self):
        g = _guild(gid=42)

        async def slow_chunk(cache=True):
            await asyncio.sleep(0.01)
            g.chunked = True
        g.chunk.side_effect = slow_chunk

        async def go():
            await asyncio.gather(*(M.ensure_chunked(g) for _ in range(5)))
        M._locks.pop(42, None)
        run(go())
        self.assertEqual(g.chunk.await_count, 1)

    def test_loaded_guild_is_a_no_op(self):
        g = _guild(chunked=True)
        run(M.ensure_chunked(g))
        g.chunk.assert_not_called()


class DisplayTests(unittest.TestCase):
    def test_falls_back_to_user_then_id(self):
        bot = SimpleNamespace(get_user=lambda uid: _member(uid) if uid == 2 else None)
        g = _guild([_member(1)])
        self.assertEqual(M.person_name(bot, g, 1), "m1")
        self.assertEqual(M.person_name(bot, g, 2), "m2")
        self.assertEqual(M.person_name(bot, g, 3), "User 3")
        self.assertEqual(M.person_name(bot, g, 3, "Someone"), "Someone")
        self.assertEqual(M.display_person(bot, g, 3), {"id": "3", "name": "User 3", "avatar": None})


if __name__ == "__main__":
    unittest.main()
