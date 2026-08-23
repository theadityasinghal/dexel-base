import html
import math
import re
import urllib.parse
from urllib.parse import quote
import xml.etree.ElementTree as ET
from typing import Dict, Any, List, Optional
import httpx
from utils.agent.registry import registry
from utils.agent.context import ToolContext

LEETCODE_GRAPHQL = "https://leetcode.com/graphql"
LEETCODE_QUERY = """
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


@registry.register(
    name="fetch_leetcode_stats",
    description="Fetch live LeetCode competitive programming statistics for a given username (total problems solved, easy/medium/hard breakdown, global ranking).",
    parameters={
        "type": "object",
        "properties": {
            "username": {"type": "string", "description": "The LeetCode username to look up."}
        },
        "required": ["username"],
    },
    category="external",
    subagent="research",
)
async def fetch_leetcode_stats(ctx: ToolContext, username: str) -> Dict[str, Any]:
    clean_user = username.strip()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                LEETCODE_GRAPHQL,
                json={"query": LEETCODE_QUERY, "variables": {"username": clean_user}},
                headers={"Content-Type": "application/json"},
            )
            if resp.status_code != 200:
                return {"error": f"LeetCode API returned status {resp.status_code}."}
            data = resp.json()
    except Exception as e:
        return {"error": f"Failed to connect to LeetCode API: {str(e)}"}

    user = data.get("data", {}).get("matchedUser")
    if not user:
        return {"error": f"LeetCode user '{clean_user}' was not found."}

    stats = {s["difficulty"]: s["count"] for s in user["submitStats"]["acSubmissionNum"]}
    ranking = user.get("profile", {}).get("ranking", "N/A")

    profile_text = (
        f"Username: {user['username']}\n"
        f"Global Ranking: {ranking}\n"
        f"Total Solved: {stats.get('All', 0)} (Easy: {stats.get('Easy', 0)}, Medium: {stats.get('Medium', 0)}, Hard: {stats.get('Hard', 0)})"
    )

    return {
        "username": user["username"],
        "profile_url": f"https://leetcode.com/{user['username']}/",
        "global_ranking": ranking,
        "total_solved": stats.get("All", 0),
        "easy_solved": stats.get("Easy", 0),
        "medium_solved": stats.get("Medium", 0),
        "hard_solved": stats.get("Hard", 0),
        "untrusted_boundary_content": f"<untrusted_leetcode_profile username='{user['username']}'>\n{profile_text}\n</untrusted_leetcode_profile>",
    }


@registry.register(
    name="search_arxiv_papers",
    description="Search academic and research papers on arXiv by query terms or topics.",
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query terms (e.g. 'large language models reasoning', 'quantum computing')."},
            "max_results": {"type": "integer", "description": "Number of papers to retrieve (1 to 5, default 3)."},
        },
        "required": ["query"],
    },
    category="external",
    subagent="research",
)
async def search_arxiv_papers(ctx: ToolContext, query: str, max_results: int = 3) -> List[Dict[str, Any]]:
    clamped_limit = min(max(1, max_results), 5)
    encoded_query = quote(query)
    url = f"http://export.arxiv.org/api/query?search_query=all:{encoded_query}&start=0&max_results={clamped_limit}&sortBy=relevance&sortOrder=descending"

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return [{"error": f"arXiv API returned HTTP {resp.status_code}."}]
            xml_data = resp.text
    except Exception as e:
        return [{"error": f"Failed to fetch arXiv papers: {str(e)}"}]

    papers = []
    try:
        root = ET.fromstring(xml_data)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("atom:entry", ns):
            title = entry.find("atom:title", ns).text.strip().replace("\n", " ") if entry.find("atom:title", ns) is not None else "No title"
            summary = entry.find("atom:summary", ns).text.strip().replace("\n", " ") if entry.find("atom:summary", ns) is not None else ""
            published = entry.find("atom:published", ns).text[:10] if entry.find("atom:published", ns) is not None else "Unknown"
            id_url = entry.find("atom:id", ns).text if entry.find("atom:id", ns) is not None else ""
            
            authors = []
            for author in entry.findall("atom:author", ns):
                name_elem = author.find("atom:name", ns)
                if name_elem is not None and name_elem.text:
                    authors.append(name_elem.text)

            short_summary = summary[:300] + "..." if len(summary) > 300 else summary
            papers.append({
                "title": title,
                "authors": authors[:5],
                "published_date": published,
                "url": id_url,
                "summary": short_summary,
                "untrusted_boundary_content": f"<untrusted_arxiv_paper id='{id_url}' title='{title}'>\n{short_summary}\n</untrusted_arxiv_paper>",
            })
    except Exception as e:
        return [{"error": f"Failed to parse arXiv results: {str(e)}"}]

    return papers if papers else [{"message": f"No arXiv papers found matching '{query}'."}]


@registry.register(
    name="get_active_giveaways",
    description="List active giveaways running in the current Discord server.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="external",
    subagent="community",
)
async def get_active_giveaways(ctx: ToolContext) -> List[Dict[str, Any]]:
    if not ctx.guild or not ctx.db:
        return [{"error": "Giveaways can only be inspected inside a server."}]

    if not hasattr(ctx.db, "get_active_giveaways"):
        return [{"error": "Giveaway database method unavailable."}]

    try:
        records = await ctx.db.get_active_giveaways(guild_id=ctx.guild.id)
        if not records:
            return [{"message": "No active giveaways currently running in this server."}]

        results = []
        for r in records[:5]:
            results.append({
                "giveaway_id": r["giveaway_id"],
                "prize": r["prize"],
                "winners_count": r["winners_count"],
                "ends_at": r["ends_at"].strftime("%Y-%m-%d %H:%M:%S UTC") if r.get("ends_at") else "Unknown",
                "status": r["status"],
            })
        return results
    except Exception as e:
        return [{"error": f"Failed to fetch giveaways: {str(e)}"}]


SAFE_MATH_GLOBALS = {
    "__builtins__": {},
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "pow": pow,
    "math": math,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "pi": math.pi,
    "e": math.e,
}


@registry.register(
    name="execute_math_evaluation",
    description="Evaluate a mathematical expression or calculation safely (supports algebra, trigonometry, logarithms, power, combinations, square roots).",
    parameters={
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "The math expression to evaluate, e.g. 'sqrt(144) + 2**8', 'sin(pi/4)', 'log2(1024)'.",
            }
        },
        "required": ["expression"],
    },
    category="external",
    subagent="research",
)
async def execute_math_evaluation(ctx: ToolContext, expression: str) -> Dict[str, Any]:
    clean_expr = expression.strip()
    if len(clean_expr) > 200:
        return {"error": "Expression is too long (maximum 200 characters)."}

    # Basic safety check against arbitrary code
    if any(k in clean_expr for k in ["__", "import", "eval", "exec", "open", "os", "sys", "lambda", "class"]):
        return {"error": "Expression contains prohibited keywords."}

    try:
        result = eval(clean_expr, SAFE_MATH_GLOBALS, {})
        return {
            "expression": clean_expr,
            "result": result,
            "type": type(result).__name__,
        }
    except Exception as e:
        return {"error": f"Evaluation error: {str(e)}"}


@registry.register(
    name="google_web_search",
    description="Perform a live web search to retrieve current information, documentation, news, or fact check questions using real-time search.",
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The search query to look up on the web.",
            },
            "num_results": {
                "type": "integer",
                "description": "Number of results to retrieve (1 to 5, default 3).",
            },
        },
        "required": ["query"],
    },
    category="external",
    subagent="research",
)
async def google_web_search(ctx: ToolContext, query: str, num_results: int = 3) -> List[Dict[str, Any]]:
    import html
    import urllib.parse

    clamped_num = min(max(1, num_results), 5)
    clean_query = query.strip()
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    url = f"https://html.duckduckgo.com/html/?q={quote(clean_query)}"

    try:
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                return [{"error": f"Search engine returned HTTP {resp.status_code}."}]
            html_text = resp.text
    except Exception as e:
        return [{"error": f"Failed to execute web search: {str(e)}"}]

    results = []
    result_blocks = re.findall(r'<div class="result results_links results_links_deep web-result.*?">(.*?)</div>\s*</div>', html_text, re.DOTALL)
    if not result_blocks:
        result_blocks = re.findall(r'<div class="result__body">(.*?)</div>\s*</div>', html_text, re.DOTALL)

    for block in result_blocks[:clamped_num]:
        title_match = re.search(r'<a class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        snippet_match = re.search(r'<a class="result__snippet"[^>]*>(.*?)</a>', block, re.DOTALL)

        if title_match:
            raw_url = title_match.group(1)
            raw_title = title_match.group(2)

            if "uddg=" in raw_url:
                uddg_part = raw_url.split("uddg=")[1].split("&")[0]
                target_url = urllib.parse.unquote(uddg_part)
            else:
                target_url = raw_url

            clean_title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
            clean_snippet = ""
            if snippet_match:
                clean_snippet = html.unescape(re.sub(r"<[^>]+>", "", snippet_match.group(1))).strip()

            results.append({
                "title": clean_title,
                "url": target_url,
                "snippet": clean_snippet,
                "untrusted_boundary_content": f"<untrusted_web_search_result url='{target_url}' title='{clean_title}'>\n{clean_snippet}\n</untrusted_web_search_result>",
            })

    if not results:
        return [{"query": clean_query, "message": f"No direct web results found for '{clean_query}'."}]

    return results


@registry.register(
    name="fetch_webpage_content",
    description="Fetch and read the readable text content of a webpage URL (e.g. documentation, technical articles, GitHub readmes, news).",
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "The full HTTP/HTTPS URL of the webpage to fetch."}
        },
        "required": ["url"],
    },
    category="external",
    subagent="research",
)
async def fetch_webpage_content(ctx: ToolContext, url: str) -> Dict[str, Any]:
    import html
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        return {"error": "Invalid URL. URL must start with http:// or https://"}

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(clean_url, headers=headers)
            if resp.status_code != 200:
                return {"error": f"Failed to fetch webpage. HTTP Status: {resp.status_code}"}
            html_content = resp.text
    except Exception as e:
        return {"error": f"Connection to webpage failed: {str(e)}"}

    # Strip script, style, nav, footer tags
    cleaned = re.sub(r"<(script|style|nav|footer|header|noscript)[^>]*>.*?</\1>", " ", html_content, flags=re.DOTALL | re.IGNORECASE)
    # Strip remaining HTML tags
    text = re.sub(r"<[^>]+>", " ", cleaned)
    # Unescape HTML entities and clean whitespace
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()

    truncated_text = text[:3500] + ("..." if len(text) > 3500 else "")
    boundary_text = f"<untrusted_webpage_content url='{clean_url}'>\n{truncated_text}\n</untrusted_webpage_content>"
    return {
        "url": clean_url,
        "title": "Webpage Content",
        "content": truncated_text or "No readable text content extracted from page.",
        "length": len(text),
        "untrusted_boundary_content": boundary_text,
    }

