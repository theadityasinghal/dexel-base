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
