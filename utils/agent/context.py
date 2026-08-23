from dataclasses import dataclass, field
from typing import Optional, Any
import discord


@dataclass
class ToolContext:
    """Encapsulates execution context passed to agent tools."""
    bot: Any
    guild: Optional[discord.Guild]
    channel: Any  # discord.TextChannel | discord.DMChannel | discord.Thread
    author: Any   # discord.Member | discord.User
    message: Optional[discord.Message] = None
    interaction: Optional[discord.Interaction] = None
    db: Optional[Any] = None
    status_message: Optional[discord.Message] = None
    attached_view: Optional[discord.ui.View] = None
    staged_actions: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    @property
    def is_dm(self) -> bool:
        return self.guild is None

    @property
    def author_id(self) -> int:
        return self.author.id if self.author else 0

    @property
    def channel_id(self) -> int:
        return getattr(self.channel, "id", 0)

    @property
    def guild_id(self) -> Optional[int]:
        return self.guild.id if self.guild else None
