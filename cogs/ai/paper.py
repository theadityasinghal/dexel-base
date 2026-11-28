import asyncio
from dataclasses import dataclass, field
import logging
import re
from typing import Dict, List, Optional, Any, Tuple
from urllib.parse import quote, urlencode
import xml.etree.ElementTree as ET

import discord
from discord import app_commands
from discord.ext import commands
import httpx

from utils.rate_limiter import ai_cooldown
from utils.llm import LLMHelper
from utils.ui import COLOR_DEFAULT, ModernV2LayoutView, create_v2_card_view
from utils.ai_cache import ai_cache

logger = logging.getLogger("dexel.paper")

# Category Color Mapping for Discord Embeds/Cards
CATEGORY_COLORS: Dict[str, discord.Color] = {
    "cs": discord.Color.from_rgb(138, 43, 226),       # Purple (Computer Science / AI)
    "stat": discord.Color.from_rgb(245, 158, 11),     # Amber (Statistics)
    "math": discord.Color.from_rgb(245, 158, 11),     # Amber (Mathematics)
    "physics": discord.Color.from_rgb(6, 182, 212),   # Cyan (Physics)
    "quant-ph": discord.Color.from_rgb(6, 182, 212),  # Cyan (Quantum Physics)
    "q-bio": discord.Color.from_rgb(16, 185, 129),    # Emerald (Quantitative Biology)
    "q-fin": discord.Color.from_rgb(234, 179, 8),     # Gold (Quantitative Finance)
    "econ": discord.Color.from_rgb(234, 179, 8),      # Gold (Economics)
}

ARXIV_ID_REGEX = re.compile(
    r"(?:(?:arxiv\.org/(?:abs|pdf|html)/|ar5iv\.labs\.arxiv\.org/html/|huggingface\.co/papers/))?([a-zA-Z\-]+(?:\.[a-zA-Z]{2})?/\d{7}(?:v\d+)?|\d{4}\.\d{4,5}(?:v\d+)?)",
    re.IGNORECASE,
)

CODE_URL_REGEX = re.compile(
    r"https?://(?:www\.)?(?:github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|gitlab\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


@dataclass
class PaperData:
    id: str  # Clean arXiv ID without version, e.g. 2301.12345 or math.GT/0309136
    raw_id: str  # ID with potential version, e.g. 2301.12345v2
    title: str
    authors: List[str] = field(default_factory=list)
    published: str = "Unknown"
    updated: str = "Unknown"
    summary: str = "No summary available."
    primary_category: str = "Unknown"
    categories: List[str] = field(default_factory=list)
    comment: str = ""
    citations: Optional[int] = None
    influential_citations: Optional[int] = None
    tldr: Optional[str] = None
    code_url: Optional[str] = None

    @property
    def embed_color(self) -> discord.Color:
        prefix = self.primary_category.split(".")[0].lower()
        return CATEGORY_COLORS.get(prefix, COLOR_DEFAULT)


class PaperAskModal(discord.ui.Modal):
    """Interactive modal to ask custom technical or conceptual questions about a paper."""

    def __init__(self, paper: PaperData, llm: LLMHelper):
        super().__init__(title="Ask About This Paper")
        self.paper = paper
        self.llm = llm

        self.question_input = discord.ui.TextInput(
            label="Your Question",
            style=discord.TextStyle.paragraph,
            placeholder="e.g. What datasets were used? How does this compare to prior methods?",
            max_length=600,
            required=True,
        )
        self.add_item(self.question_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)

        user_question = self.question_input.value.strip()
        tldr_block = f"Semantic Scholar TLDR: {self.paper.tldr}\n" if self.paper.tldr else ""
        prompt = (
            "You are an expert academic research assistant. Answer the user's question about the following research paper based on its metadata and abstract. Be direct, clear, and technically precise.\n\n"
            f"Paper Title: {self.paper.title}\n"
            f"Authors: {', '.join(self.paper.authors[:6])}\n"
            f"Categories: {', '.join(self.paper.categories or [self.paper.primary_category])}\n"
            f"Published: {self.paper.published}\n"
            f"{tldr_block}"
            f"Abstract: {self.paper.summary}\n\n"
            f"User Question: {user_question}"
        )

        if await ai_cache.over_daily_limit(interaction.client.db_manager, interaction.user.id):

            _msg = "You've used today's AI allowance. It resets at midnight UTC."

            if interaction.response.is_done():

                await interaction.followup.send(_msg, ephemeral=True)

            else:

                await interaction.response.send_message(_msg, ephemeral=True)

            return

        response, tokens = await self.llm.askllm(prompt)
        if tokens > 0 and hasattr(interaction.client, "db_manager") and interaction.client.db_manager:
            ai_cache.record_token_consumption(interaction.client.db_manager, interaction.user.id, tokens)

        view = create_v2_card_view(
            title=f"Q&A: {self.paper.title[:100]}",
            description=str(response),
            fields=[("Question", user_question[:1024], False)],
            footer=f"arXiv:{self.paper.id} • Asked by {interaction.user.display_name}",
            accent_color=self.paper.embed_color,
        )
        await interaction.followup.send(view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Error in PaperAskModal: {error}", exc_info=error)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("An error occurred while answering your question about the paper.", ephemeral=True)
            else:
                await interaction.followup.send("An error occurred while answering your question about the paper.", ephemeral=True)
        except Exception:
            pass


class PaperSelect(discord.ui.Select):
    """Dropdown menu to switch between multiple search results."""

    def __init__(self, papers: List[PaperData], current_index: int):
        options = [
            discord.SelectOption(
                label=f"{i + 1}. {p.title[:90]}",
                description=f"{p.published} • {p.primary_category}"[:100],
                value=str(i),
                default=(i == current_index),
            )
            for i, p in enumerate(papers)
        ]
        super().__init__(placeholder="Select a paper from results...", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: PaperView = self.view  # type: ignore
        view.current_index = int(self.values[0])
        view.refresh_components()
        await interaction.response.edit_message(view=view)


class PaperView(ModernV2LayoutView):
    """Interactive Components V2 view for arXiv papers with pagination, rich links, and AI analysis."""

    def __init__(
        self,
        papers: List[PaperData],
        llm: LLMHelper,
        author_id: int,
        current_index: int = 0,
        timeout: float = 600.0,
    ):
        super().__init__(timeout=timeout)
        self.papers = papers
        self.llm = llm
        self.author_id = author_id
        self.current_index = current_index
        self.message: Optional[discord.Message] = None
        self.refresh_components()

    @property
    def current_paper(self) -> PaperData:
        return self.papers[self.current_index]

    def refresh_components(self) -> None:
        self.clear_items()
        paper = self.current_paper

        container = discord.ui.Container(accent_color=paper.embed_color)

        # Header Title
        title_md = f"## [{paper.title[:256]}](https://arxiv.org/abs/{paper.id})"
        container.add_item(discord.ui.TextDisplay(title_md))

        # Metadata Section
        authors_str = ", ".join(paper.authors[:3])
        if len(paper.authors) > 3:
            authors_str += f" +{len(paper.authors) - 3} more"

        meta_lines = [
            f"**Authors**: {authors_str or 'Unknown'}",
            f"**Published**: {paper.published} • **Category**: `{paper.primary_category}`",
        ]
        if paper.citations is not None:
            cite_text = f"{paper.citations:,}"
            if paper.influential_citations is not None and paper.influential_citations > 0:
                cite_text += f" ({paper.influential_citations:,} influential)"
            meta_lines.append(f"**Citations**: {cite_text}")

        if paper.tldr:
            meta_lines.append(f"**TL;DR**: *{paper.tldr}*")

        container.add_item(discord.ui.TextDisplay("\n".join(meta_lines)))
        container.add_item(discord.ui.Separator(visible=True))

        # Abstract
        abstract = paper.summary
        if len(abstract) > 600:
            abstract = abstract[:597].rstrip() + "..."
        container.add_item(discord.ui.TextDisplay(f"**Abstract**\n{abstract}"))

        footer = f"-# arXiv:{paper.id}"
        if len(self.papers) > 1:
            footer += f" • Paper {self.current_index + 1} of {len(self.papers)}"
        container.add_item(discord.ui.TextDisplay(footer))
        container.add_item(discord.ui.Separator(visible=True))

        # Dropdown if multiple papers
        if len(self.papers) > 1:
            select_row = discord.ui.ActionRow()
            select_row.add_item(PaperSelect(self.papers, self.current_index))
            container.add_item(select_row)

            # Pagination row
            nav_row = discord.ui.ActionRow()
            prev_btn = discord.ui.Button(
                label="Previous",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_index == 0),
            )
            prev_btn.callback = self._on_prev
            nav_row.add_item(prev_btn)

            indicator_btn = discord.ui.Button(
                label=f"{self.current_index + 1} / {len(self.papers)}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
            nav_row.add_item(indicator_btn)

            next_btn = discord.ui.Button(
                label="Next",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_index == len(self.papers) - 1),
            )
            next_btn.callback = self._on_next
            nav_row.add_item(next_btn)
            container.add_item(nav_row)

        # AI Action Buttons
        ai_row = discord.ui.ActionRow()
        insights_btn = discord.ui.Button(
            label="Key Insights",
            style=discord.ButtonStyle.primary,
        )
        insights_btn.callback = self._on_insights
        ai_row.add_item(insights_btn)

        deep_dive_btn = discord.ui.Button(
            label="Deep Dive",
            style=discord.ButtonStyle.secondary,
        )
        deep_dive_btn.callback = self._on_deep_dive
        ai_row.add_item(deep_dive_btn)

        eli5_btn = discord.ui.Button(
            label="ELI5",
            style=discord.ButtonStyle.secondary,
        )
        eli5_btn.callback = self._on_eli5
        ai_row.add_item(eli5_btn)

        ask_btn = discord.ui.Button(
            label="Ask Question",
            style=discord.ButtonStyle.success,
        )
        ask_btn.callback = self._on_ask_question
        ai_row.add_item(ask_btn)
        container.add_item(ai_row)

        # Direct Link Buttons
        link_row = discord.ui.ActionRow()
        link_row.add_item(
            discord.ui.Button(
                label="PDF",
                style=discord.ButtonStyle.link,
                url=f"https://arxiv.org/pdf/{paper.id}.pdf",
            )
        )
        link_row.add_item(
            discord.ui.Button(
                label="HTML",
                style=discord.ButtonStyle.link,
                url=f"https://ar5iv.labs.arxiv.org/html/{paper.id}",
            )
        )
        link_row.add_item(
            discord.ui.Button(
                label="HF Papers",
                style=discord.ButtonStyle.link,
                url=f"https://huggingface.co/papers/{paper.id}",
            )
        )
        if paper.code_url:
            link_row.add_item(
                discord.ui.Button(
                    label="Code",
                    style=discord.ButtonStyle.link,
                    url=paper.code_url,
                )
            )
        container.add_item(link_row)

        self.add_item(container)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if self.current_index > 0:
            self.current_index -= 1
            self.refresh_components()
            await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if self.current_index < len(self.papers) - 1:
            self.current_index += 1
            self.refresh_components()
            await interaction.response.edit_message(view=self)

    async def _on_insights(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        paper = self.current_paper

        prompt = (
            "You are an expert AI researcher. Provide a structured, insightful analysis of this research paper in markdown:\n"
            "- **Problem & Motivation**: What fundamental limitation in prior work does this solve?\n"
            "- **Core Innovation**: What novel methodology, algorithm, or architecture is introduced?\n"
            "- **Key Results & Gains**: What were the primary empirical results or benchmark improvements?\n"
            "- **Practical Impact**: Why does this paper matter for researchers and engineers?\n\n"
            f"Title: {paper.title}\n"
            f"Authors: {', '.join(paper.authors[:6])}\n"
            f"Categories: {', '.join(paper.categories or [paper.primary_category])}\n"
            f"Abstract: {paper.summary}\n"
            f"{'Semantic Scholar TLDR: ' + paper.tldr if paper.tldr else ''}"
        )

        if await ai_cache.over_daily_limit(interaction.client.db_manager, interaction.user.id):

            _msg = "You've used today's AI allowance. It resets at midnight UTC."

            if interaction.response.is_done():

                await interaction.followup.send(_msg, ephemeral=True)

            else:

                await interaction.response.send_message(_msg, ephemeral=True)

            return

        response, tokens = await self.llm.askllm(prompt)
        if tokens > 0 and hasattr(interaction.client, "db_manager") and interaction.client.db_manager:
            ai_cache.record_token_consumption(interaction.client.db_manager, interaction.user.id, tokens)

        view = create_v2_card_view(
            title=f"Key Insights: {paper.title[:100]}",
            description=str(response),
            footer=f"arXiv:{paper.id} • Requested by {interaction.user.display_name}",
            accent_color=paper.embed_color,
        )
        await interaction.followup.send(view=view)

    async def _on_deep_dive(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        paper = self.current_paper

        prompt = (
            "You are an expert research scientist. Provide a deep technical and methodological breakdown of this research paper in markdown:\n"
            "- **Mathematical & Architectural Formulation**: Core equations, loss functions, and architectural design.\n"
            "- **Training Regime & Datasets**: Training scale, benchmarks, compute requirements, or datasets used.\n"
            "- **Limitations & Trade-offs**: Known weaknesses, assumptions, edge cases, or computational bottlenecks.\n\n"
            f"Title: {paper.title}\n"
            f"Authors: {', '.join(paper.authors[:6])}\n"
            f"Categories: {', '.join(paper.categories or [paper.primary_category])}\n"
            f"Abstract: {paper.summary}\n"
            f"{'Semantic Scholar TLDR: ' + paper.tldr if paper.tldr else ''}"
        )

        if await ai_cache.over_daily_limit(interaction.client.db_manager, interaction.user.id):

            _msg = "You've used today's AI allowance. It resets at midnight UTC."

            if interaction.response.is_done():

                await interaction.followup.send(_msg, ephemeral=True)

            else:

                await interaction.response.send_message(_msg, ephemeral=True)

            return

        response, tokens = await self.llm.askllm(prompt)
        if tokens > 0 and hasattr(interaction.client, "db_manager") and interaction.client.db_manager:
            ai_cache.record_token_consumption(interaction.client.db_manager, interaction.user.id, tokens)

        view = create_v2_card_view(
            title=f"Technical Deep Dive: {paper.title[:100]}",
            description=str(response),
            footer=f"arXiv:{paper.id} • Requested by {interaction.user.display_name}",
            accent_color=paper.embed_color,
        )
        await interaction.followup.send(view=view)

    async def _on_eli5(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        paper = self.current_paper

        prompt = (
            "Explain this research paper like I'm 5 years old. Use a simple, intuitive real-world analogy to explain what problem existed, how the paper solved it, and why it's cool. Avoid all technical/ML jargon. Maximum 4-5 engaging sentences.\n\n"
            f"Title: {paper.title}\n"
            f"Abstract: {paper.summary}"
        )

        if await ai_cache.over_daily_limit(interaction.client.db_manager, interaction.user.id):

            _msg = "You've used today's AI allowance. It resets at midnight UTC."

            if interaction.response.is_done():

                await interaction.followup.send(_msg, ephemeral=True)

            else:

                await interaction.response.send_message(_msg, ephemeral=True)

            return

        response, tokens = await self.llm.askllm(prompt)
        if tokens > 0 and hasattr(interaction.client, "db_manager") and interaction.client.db_manager:
            ai_cache.record_token_consumption(interaction.client.db_manager, interaction.user.id, tokens)

        view = create_v2_card_view(
            title=f"ELI5: {paper.title[:100]}",
            description=str(response),
            footer=f"arXiv:{paper.id} • Requested by {interaction.user.display_name}",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)

    async def _on_ask_question(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PaperAskModal(self.current_paper, self.llm))

    async def on_timeout(self) -> None:
        # Disable all interactive buttons and select menus, keep link buttons intact
        for item in self.walk_components():
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                if getattr(item, "url", None) is None:
                    item.disabled = True

        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


class Paper(commands.Cog):
    """arXiv academic research paper search and multi-mode AI explanation cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.llm = LLMHelper()
        self.http_client = httpx.AsyncClient(
            timeout=15.0,
            headers={"User-Agent": "DexelBot/1.0 (Academic Research Assistant; Discord Bot)"},
        )

    async def cog_unload(self) -> None:
        await self.http_client.aclose()

    def _extract_arxiv_id(self, query: str) -> Optional[Tuple[str, str]]:
        """Extract clean arXiv ID and raw matched ID from input or URL. Returns (clean_id, raw_id) or None."""
        clean_query = query.strip()
        match = ARXIV_ID_REGEX.search(clean_query)
        if match:
            raw_id = match.group(1)
            # Strip trailing version (e.g. '2301.12345v2' -> '2301.12345') for API lookups
            clean_id = re.sub(r"v\d+$", "", raw_id)
            return clean_id, raw_id
        return None

    def _extract_code_url(self, text: str) -> Optional[str]:
        """Extract GitHub/GitLab repository URL from text if present."""
        if not text:
            return None
        match = CODE_URL_REGEX.search(text)
        if match:
            return match.group(0).rstrip(".,;)>]")
        return None

    async def _fetch_semanticscholar_data(self, clean_id: str) -> Tuple[Optional[int], Optional[int], Optional[str], Optional[str]]:
        """Fetch citations, influential citations, TLDR, and potential code link from Semantic Scholar."""
        url = f"https://api.semanticscholar.org/graph/v1/paper/arXiv:{clean_id}?fields=citationCount,influentialCitationCount,tldr,openAccessPdf,url"
        try:
            resp = await self.http_client.get(url, timeout=6.0)
            if resp.status_code != 200:
                return None, None, None, None

            data = resp.json()
            citations = data.get("citationCount")
            influential = data.get("influentialCitationCount")
            tldr_dict = data.get("tldr")
            tldr = tldr_dict.get("text") if isinstance(tldr_dict, dict) else None

            # Attempt to extract code URL from openAccessPdf or URL if present
            code_url = None
            for key in ("openAccessPdf", "url"):
                val = data.get(key)
                if isinstance(val, str) and ("github.com" in val or "gitlab.com" in val):
                    code_url = self._extract_code_url(val)
                    if code_url:
                        break

            return citations, influential, tldr, code_url
        except Exception:
            return None, None, None, None

    def _parse_arxiv_xml(self, xml_content: str) -> List[PaperData]:
        """Parse arXiv Atom XML response into a list of PaperData objects."""
        try:
            root = ET.fromstring(xml_content)
        except Exception:
            return []

        ns = {
            "atom": "http://www.w3.org/2005/Atom",
            "arxiv": "http://arxiv.org/schemas/atom",
        }

        papers: List[PaperData] = []
        entries = root.findall("atom:entry", ns)

        for entry in entries:
            entry_id = entry.find("atom:id", ns)
            if entry_id is None or not entry_id.text:
                continue

            raw_paper_id = entry_id.text.split("/abs/")[-1].strip()
            clean_paper_id = re.sub(r"v\d+$", "", raw_paper_id)

            title_elem = entry.find("atom:title", ns)
            title = title_elem.text.strip().replace("\n", " ") if title_elem is not None and title_elem.text else "Untitled"
            title = re.sub(r"\s+", " ", title)

            pub_elem = entry.find("atom:published", ns)
            published = pub_elem.text[:10] if pub_elem is not None and pub_elem.text else "Unknown"

            upd_elem = entry.find("atom:updated", ns)
            updated = upd_elem.text[:10] if upd_elem is not None and upd_elem.text else published

            sum_elem = entry.find("atom:summary", ns)
            summary = sum_elem.text.strip().replace("\n", " ") if sum_elem is not None and sum_elem.text else "No summary available."
            summary = re.sub(r"\s+", " ", summary)

            primary_cat_elem = entry.find("arxiv:primary_category", ns)
            primary_cat = primary_cat_elem.get("term") if primary_cat_elem is not None else "Unknown"

            categories = [
                c.get("term") for c in entry.findall("atom:category", ns) if c.get("term")
            ]

            authors = [
                a.find("atom:name", ns).text.strip()
                for a in entry.findall("atom:author", ns)
                if a.find("atom:name", ns) is not None and a.find("atom:name", ns).text
            ]

            comment_elem = entry.find("arxiv:comment", ns)
            comment = comment_elem.text.strip() if comment_elem is not None and comment_elem.text else ""

            code_url = self._extract_code_url(comment) or self._extract_code_url(summary)

            papers.append(
                PaperData(
                    id=clean_paper_id,
                    raw_id=raw_paper_id,
                    title=title,
                    authors=authors,
                    published=published,
                    updated=updated,
                    summary=summary,
                    primary_category=primary_cat,
                    categories=categories,
                    comment=comment,
                    code_url=code_url,
                )
            )

        return papers

    async def _fetch_papers(self, query: str, max_results: int = 5) -> List[PaperData]:
        """Fetch papers from arXiv API by ID or search query."""
        id_info = self._extract_arxiv_id(query)

        if id_info:
            clean_id, raw_id = id_info
            url = f"https://export.arxiv.org/api/query?id_list={clean_id}&max_results=1"
        else:
            cleaned_query = re.sub(r'[^\w\s\-\'"]', "", query).strip()
            params = {
                "search_query": f'all:"{cleaned_query}"' if " " in cleaned_query else f"all:{cleaned_query}",
                "max_results": max_results,
                "sortBy": "relevance",
                "sortOrder": "descending",
            }
            url = f"https://export.arxiv.org/api/query?{urlencode(params)}"

        resp = await self.http_client.get(url)
        if resp.status_code != 200:
            return []

        papers = self._parse_arxiv_xml(resp.text)
        if not papers:
            return []

        # Concurrently enrich papers with Semantic Scholar data
        s2_tasks = [self._fetch_semanticscholar_data(p.id) for p in papers]
        s2_results = await asyncio.gather(*s2_tasks, return_exceptions=True)

        for paper, result in zip(papers, s2_results):
            if isinstance(result, tuple) and len(result) == 4:
                citations, influential, tldr, s2_code = result
                paper.citations = citations
                paper.influential_citations = influential
                paper.tldr = tldr
                if not paper.code_url and s2_code:
                    paper.code_url = s2_code

        return papers

    @app_commands.command(name="paper", description="Search arXiv research papers with interactive AI analysis")
    @ai_cooldown(user_rate=1, user_per=2.0)
    @app_commands.describe(query="arXiv ID, URL, or paper title / topic to search")
    async def paper(self, interaction: discord.Interaction, query: str) -> None:
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))

        try:
            papers = await self._fetch_papers(query, max_results=5)

            if not papers:
                await interaction.followup.send(
                    "No research papers found. Try an arXiv ID (e.g. `2301.12345`) or specific search keywords.",
                    ephemeral=True,
                )
                return

            view = PaperView(papers=papers, llm=self.llm, author_id=interaction.user.id)
            message = await interaction.followup.send(view=view)
            view.message = message

        except Exception as e:
            await interaction.followup.send(
                f"Error looking up paper: {str(e)[:100]}",
                ephemeral=True,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Paper(bot))