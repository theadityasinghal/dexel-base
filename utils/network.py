import ipaddress
import socket
from typing import Optional, Tuple
from urllib.parse import urlparse


def is_safe_url(url_str: str) -> Tuple[bool, Optional[str]]:
    """Validates that a URL does not resolve to private, loopback, link-local, or cloud metadata addresses."""
    try:
        parsed = urlparse(url_str)
        if parsed.scheme not in ("http", "https"):
            return False, "URL scheme must be http or https."

        hostname = parsed.hostname
        if not hostname:
            return False, "Missing hostname in URL."

        lowered = hostname.lower().strip()
        if lowered in ("localhost", "local", "broadcasthost") or lowered.endswith((".local", ".localhost", ".internal")):
            return False, "Access to localhost and internal domain names is blocked."

        try:
            addr_info = socket.getaddrinfo(hostname, None)
        except Exception as e:
            return False, f"Could not resolve host '{hostname}': {e}"

        for family, _, _, _, sockaddr in addr_info:
            ip_str = sockaddr[0]
            try:
                ip = ipaddress.ip_address(ip_str)
                if (
                    ip.is_private
                    or ip.is_loopback
                    or ip.is_link_local
                    or ip.is_multicast
                    or ip.is_reserved
                    or ip.is_unspecified
                ):
                    return False, f"Target resolves to restricted IP address ({ip_str})."
            except ValueError:
                return False, f"Invalid IP address encountered ({ip_str})."

        return True, None
    except Exception as e:
        return False, f"URL validation failed: {e}"


async def check_url_safe(url_str: str) -> Tuple[bool, Optional[str]]:
    """`is_safe_url` without blocking the event loop on the DNS lookup."""
    import asyncio

    return await asyncio.to_thread(is_safe_url, url_str)


class UnsafeURLError(ValueError):
    """The URL (or a redirect it led to) points at a private, loopback or internal address."""


async def safe_get(
    url: str,
    *,
    headers: Optional[dict] = None,
    timeout: float = 15.0,
    max_bytes: int = 2_000_000,
    max_redirects: int = 5,
):
    """GET a public URL: every redirect hop is re-checked with `is_safe_url` and the body is capped at max_bytes.

    Returns (status_code, body_bytes, final_url, content_type). Raises UnsafeURLError for blocked targets.
    The check runs before each request, so a host that changes its DNS answer between the check and the
    request (DNS rebinding) is not covered; keep these fetches to tools that read public pages.
    """
    import httpx
    from urllib.parse import urljoin

    current = url
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for _ in range(max_redirects + 1):
            ok, reason = await check_url_safe(current)
            if not ok:
                raise UnsafeURLError(reason or "Blocked URL.")
            async with client.stream("GET", current, headers=headers) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                    current = urljoin(current, resp.headers["location"])
                    continue
                chunks = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        chunks.append(chunk[: max(0, max_bytes - (size - len(chunk)))])
                        break
                    chunks.append(chunk)
                return resp.status_code, b"".join(chunks), current, resp.headers.get("content-type", "")
    raise UnsafeURLError("Too many redirects.")
