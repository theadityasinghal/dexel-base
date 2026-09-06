import httpx
import discord
from discord import app_commands
from discord.ext import commands
from utils.rate_limiter import command_cooldown
from utils.ui import COLOR_DEFAULT, create_v2_card_view

LEETCODE_GRAPHQL = "https://leetcode.com/graphql"

QUERY = """
query userStats($username: String!) {
  matchedUser(username: $username) {
    username
    submitStats: submitStatsGlobal {
      acSubmissionNum {
        difficulty
        count
      }
    }
    profile {
      ranking
      reputation
    }
  }
}
"""

class LeetCode(commands.Cog):
    """LeetCode user stats lookup cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="leetcode", description="Get LeetCode stats for a user")
    @command_cooldown(1, 3.0)
    @app_commands.describe(userid="The LeetCode username to look up")
    async def leetcode(self, interaction: discord.Interaction, userid: str) -> None:
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    LEETCODE_GRAPHQL,
                    json={"query": QUERY, "variables": {"username": userid}},
                    headers={"Content-Type": "application/json"},
                )
                if resp.status_code != 200:
                    await interaction.followup.send(
                        f"LeetCode API returned HTTP status {resp.status_code}."
                    )
                    return
                data = resp.json()
        except Exception as e:
            await interaction.followup.send(f"Failed to fetch LeetCode stats: `{e}`")
            return

        user = data.get("data", {}).get("matchedUser")
        if not user:
            await interaction.followup.send(f"LeetCode user `{userid}` not found.")
            return

        stats = {s["difficulty"]: s["count"] for s in user["submitStats"]["acSubmissionNum"]}
        total_solved = stats.get("All", 0)
        easy_solved = stats.get("Easy", 0)
        medium_solved = stats.get("Medium", 0)
        hard_solved = stats.get("Hard", 0)
        ranking = user.get("profile", {}).get("ranking", "N/A")

        fields = [
            ("Global Ranking", f"#{ranking:,}" if isinstance(ranking, int) else str(ranking), False),
            ("Total Solved", str(total_solved), True),
            ("Easy", str(easy_solved), True),
            ("Medium", str(medium_solved), True),
            ("Hard", str(hard_solved), True),
        ]
        view = create_v2_card_view(
            title=f"LeetCode Stats: {user['username']}",
            fields=fields,
            footer="Dexel Utility • LeetCode Lookup",
            accent_color=COLOR_DEFAULT,
        )

        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LeetCode(bot))

