"""Greetings revamp: server-picked card themes, V2 cards, the welcome DM and Dexel's own Ripple welcomes."""

import io
import unittest
from types import SimpleNamespace
from unittest import mock

import discord
from PIL import Image

from utils.modules import get_spec


def _texts(view):
    out = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            out.append(item.content)
    return "\n".join(out)


def _member(**kw):
    guild = SimpleNamespace(name="Cozy Cafe", member_count=12, id=1)
    base = dict(id=7, mention="<@7>", display_name="Maya", name="maya", bot=False, guild=guild)
    base.update(kw)
    return SimpleNamespace(**base)


PLACEHOLDERS = {"mention": "<@7>", "display_name": "Maya", "server": "Cozy Cafe", "member_count": "12",
                "member_count_ordinal": "12th"}


class TestCard(unittest.TestCase):
    def cfg(self, **kw):
        return get_spec("greetings").defaults() | kw

    def test_default_card_has_the_message_line_and_picture(self):
        from cogs.server.greetings import build_greeting_view

        view = build_greeting_view(self.cfg(), "join", PLACEHOLDERS, picture="welcome.png")
        self.assertIn("Welcome to **Cozy Cafe**, <@7>!", _texts(view))
        galleries = [i for i in view.walk_children() if isinstance(i, discord.ui.MediaGallery)]
        self.assertEqual(galleries[0].items[0].media.url, "attachment://welcome.png")

    def test_every_part_in_order(self):
        from cogs.server.greetings import build_greeting_view

        cfg = self.cfg(join_text="Hi {mention}", join_title="Welcome to {server}", join_description="Read the rules",
                       join_footer="You are our {member_count_ordinal} member")
        view = build_greeting_view(cfg, "join", PLACEHOLDERS, test=True)
        body = _texts(view)
        self.assertLess(body.index("Hi <@7>"), body.index("### Welcome to Cozy Cafe"))
        self.assertIn("Read the rules", body)
        self.assertIn("-# You are our 12th member · Test", body)

    def test_cleared_message_line_shows_nothing_but_card_never_empty(self):
        from cogs.server.greetings import build_greeting_view

        view = build_greeting_view(self.cfg(join_text=""), "join", PLACEHOLDERS, picture="welcome.png")
        self.assertNotIn("Welcome to", _texts(view))
        view = build_greeting_view(self.cfg(join_text="", join_card_enabled=False), "join", PLACEHOLDERS)
        self.assertIn("Welcome to **Cozy Cafe**", _texts(view))

class TestSending(unittest.IsolatedAsyncioTestCase):
    async def test_picture_off_sends_no_file(self):
        from cogs.server.greetings import send_greeting

        target = SimpleNamespace(send=mock.AsyncMock())
        cfg = get_spec("greetings").defaults() | {"dm_card_enabled": False}
        await send_greeting(target, _member(), cfg, "dm", PLACEHOLDERS)
        self.assertNotIn("file", target.send.await_args.kwargs)

    async def test_join_posts_and_dms_together_and_closed_dms_are_quiet(self):
        from cogs.server.greetings import Greeting

        bot = SimpleNamespace(guild_registry=None, invite_tracker=SimpleNamespace(
            resolve_inviter=mock.AsyncMock(return_value=(None, 0))), db_manager=None)
        cog = Greeting.__new__(Greeting)
        cog.bot, cog.invite_tracker, cog._config_cache = bot, bot.invite_tracker, {}
        cfg = get_spec("greetings").defaults() | {"join_enabled": True, "join_channel_id": 5, "dm_enabled": True,
                                                  "join_card_enabled": False, "dm_card_enabled": False}
        channel = SimpleNamespace(id=5, send=mock.AsyncMock())
        member = _member(send=mock.AsyncMock(side_effect=discord.Forbidden(mock.Mock(status=403), "closed")))
        member.guild = SimpleNamespace(id=1, name="Cozy Cafe", member_count=12, me=None, get_role=lambda _: None)
        with mock.patch.object(Greeting, "_get_config", mock.AsyncMock(return_value=cfg)), \
                mock.patch.object(Greeting, "_post_channel", mock.AsyncMock(return_value=channel)), \
                mock.patch.object(Greeting, "_get_db", mock.AsyncMock(return_value=None)), \
                mock.patch("cogs.server.greetings.resolve_greeting_placeholders", return_value=PLACEHOLDERS), \
                mock.patch("cogs.server.greetings.avatar_bytes", mock.AsyncMock(return_value=None)):
            await cog.on_member_join(member)
        channel.send.assert_awaited_once()
        member.send.assert_awaited_once()

    async def test_bots_get_no_dm_and_off_means_off(self):
        from cogs.server.greetings import Greeting

        cog = Greeting.__new__(Greeting)
        cog.bot = SimpleNamespace(guild_registry=None)
        cfg = get_spec("greetings").defaults() | {"dm_enabled": True}
        member = _member(bot=True, send=mock.AsyncMock())
        member.guild = SimpleNamespace(id=1, name="Cafe", member_count=3, me=None)
        with mock.patch.object(Greeting, "_get_config", mock.AsyncMock(return_value=cfg)):
            await cog.on_member_join(member)
        member.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
