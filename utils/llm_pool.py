import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Tuple, Any
from google import genai
from openai import AsyncOpenAI

from config import config

# Defensive patch for google.genai BaseApiClient.aclose attribute error on cleanup
try:
    from google.genai import _api_client
    _orig_base_aclose = getattr(_api_client.BaseApiClient, "aclose", None)
    if _orig_base_aclose:
        async def _safe_base_aclose(self) -> None:
            httpx_client = getattr(self, "_async_httpx_client", None)
            if httpx_client is not None:
                try:
                    await httpx_client.aclose()
                except Exception:
                    pass
            aio_session = getattr(self, "_aiohttp_session", None)
            http_opts = getattr(self, "_http_options", None)
            if aio_session and http_opts and not getattr(http_opts, "aiohttp_client", None):
                try:
                    await aio_session.close()
                except Exception:
                    pass

        _api_client.BaseApiClient.aclose = _safe_base_aclose
except Exception:
    pass

logger = logging.getLogger("dexel.llm_pool")

DEFAULT_COOLDOWN_SECONDS = 60.0
EXTENDED_COOLDOWN_SECONDS = 180.0


@dataclass
class PoolWorker:
    """Represents a single executable model + API key endpoint within the pool."""
    provider: str
    model: str
    api_key: str
    base_url: Optional[str] = None
    priority: int = 1
    weight: int = 1
    cooldown_until: float = 0.0
    failure_count: int = 0
    last_used_at: float = 0.0
    is_active: bool = True

    @property
    def key_suffix(self) -> str:
        if not self.api_key:
            return "none"
        return self.api_key[-4:] if len(self.api_key) >= 4 else self.api_key

    @property
    def label(self) -> str:
        return f"{self.provider.upper()}:{self.model} (key: ...{self.key_suffix})"

    def is_healthy(self, now: Optional[float] = None) -> bool:
        if not self.is_active or not self.api_key:
            return False
        current_time = now if now is not None else time.time()
        return current_time >= self.cooldown_until


def is_rate_limit_or_overloaded_error(error: Any) -> bool:
    """Detects 429s, Quotas, Service Overload, and Transient timeouts."""
    if not error:
        return False
    msg = str(error).lower()
    
    # Check for HTTP status attributes
    status_code = getattr(error, "status_code", getattr(error, "status", None))
    if status_code in (429, 503, 504):
        return True

    indicators = (
        "429",
        "resource_exhausted",
        "resourceexhausted",
        "quota",
        "rate limit",
        "ratelimit",
        "too many requests",
        "503",
        "service unavailable",
        "model is overloaded",
        "overloaded",
        "server is busy",
        "temporarily unavailable",
        "504",
        "gateway timeout",
        "timeout",
    )
    return any(ind in msg for ind in indicators)


def is_auth_error(error: Any) -> bool:
    """Detects invalid or expired API keys."""
    if not error:
        return False
    msg = str(error).lower()
    status_code = getattr(error, "status_code", getattr(error, "status", None))
    if status_code in (401, 403):
        return True
    return "api_key_invalid" in msg or "invalid api key" in msg or "unauthorized" in msg or "permissiondenied" in msg


class LLMPoolManager:
    """
    Centralized, thread-safe manager for (Model + API Key) endpoint pooling,
    intra-tier round-robin load-balancing, automatic 429 circuit breaking,
    and multi-tier cascading fallback.
    """

    def __init__(self):
        self.workers: List[PoolWorker] = []
        self._gemini_clients: Dict[str, genai.Client] = {}
        self._openai_clients: Dict[Tuple[str, Optional[str]], AsyncOpenAI] = {}
        self._tier_round_robin: Dict[int, int] = {}
        self._lock = asyncio.Lock()
        self._initialized = False
        self.initialize_from_config()

    def initialize_from_config(self) -> None:
        """Constructs the tiered worker pool from environment and config."""
        self.workers.clear()
        self._tier_round_robin.clear()

        # 1. Google GenAI Keys
        google_keys = list(config.GOOGLE_LLM_API_KEYS)
        if not google_keys and config.GOOGLE_LLM_API:
            google_keys = [config.GOOGLE_LLM_API]

        # Tier 1: Gemini 3.5 Flash Lite (Primary - load balanced across all Google keys)
        for key in google_keys:
            if key and key.strip():
                self.workers.append(
                    PoolWorker(
                        provider="google",
                        model="gemini-3.5-flash-lite",
                        api_key=key.strip(),
                        priority=1,
                    )
                )

        # Tier 2: Gemini 3.1 Flash Lite (Secondary Google Fallback)
        for key in google_keys:
            if key and key.strip():
                self.workers.append(
                    PoolWorker(
                        provider="google",
                        model="gemini-3.1-flash-lite",
                        api_key=key.strip(),
                        priority=2,
                    )
                )

        # Tier 3: NVIDIA NIM - DeepSeek v4 Flash (Cross-Provider Backup 1)
        if config.NVIDIA_API_KEY and config.NVIDIA_API_KEY.strip():
            self.workers.append(
                PoolWorker(
                    provider="nvidia",
                    model="deepseek-ai/deepseek-v4-flash-0731",
                    api_key=config.NVIDIA_API_KEY.strip(),
                    base_url="https://integrate.api.nvidia.com/v1",
                    priority=3,
                )
            )

        # Tier 4: NVIDIA NIM - Nemotron 3.5 Lightning (Cross-Provider Backup 2)
        if config.NVIDIA_API_KEY and config.NVIDIA_API_KEY.strip():
            self.workers.append(
                PoolWorker(
                    provider="nvidia",
                    model="nvidia/nemotron-3.5-lightning-30b-a3b",
                    api_key=config.NVIDIA_API_KEY.strip(),
                    base_url="https://integrate.api.nvidia.com/v1",
                    priority=4,
                )
            )

        # Tier 5: Groq - Llama 3.3 70B (Fast Backup if configured)
        if config.GROQ_API_KEY and config.GROQ_API_KEY.strip():
            self.workers.append(
                PoolWorker(
                    provider="groq",
                    model="llama-3.3-70b-versatile",
                    api_key=config.GROQ_API_KEY.strip(),
                    base_url="https://api.groq.com/openai/v1",
                    priority=5,
                )
            )

        # Tier 6: Google GenAI - Gemini 2.5 Flash (Reliable Flash Fallback)
        for key in google_keys:
            if key and key.strip():
                self.workers.append(
                    PoolWorker(
                        provider="google",
                        model="gemini-2.5-flash",
                        api_key=key.strip(),
                        priority=6,
                    )
                )

        self._initialized = True
        logger.info(f"[LLMPoolManager] Initialized {len(self.workers)} workers across priority tiers.")

    def ensure_initialized(self) -> None:
        if not self._initialized or not self.workers:
            self.initialize_from_config()

    def get_gemini_client(self, api_key: str) -> genai.Client:
        """Retrieves or creates a cached Google GenAI Client for an API key."""
        if api_key not in self._gemini_clients:
            self._gemini_clients[api_key] = genai.Client(api_key=api_key)
        return self._gemini_clients[api_key]

    def get_openai_client(self, api_key: str, base_url: Optional[str] = None) -> AsyncOpenAI:
        """Retrieves or creates a cached AsyncOpenAI Client for an API key and base URL."""
        cache_key = (api_key, base_url)
        if cache_key not in self._openai_clients:
            self._openai_clients[cache_key] = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
            )
        return self._openai_clients[cache_key]

    def get_primary_google_key(self) -> str:
        """Returns the healthiest Google API key (for embeddings or direct tools)."""
        self.ensure_initialized()
        now = time.time()
        google_workers = [w for w in self.workers if w.provider == "google" and w.is_healthy(now)]
        if google_workers:
            # Round-robin among healthy Google workers
            idx = self._tier_round_robin.get(0, 0)
            chosen = google_workers[idx % len(google_workers)]
            self._tier_round_robin[0] = idx + 1
            return chosen.api_key

        # Fallback to any Google key
        all_google = [w for w in self.workers if w.provider == "google"]
        if all_google:
            return all_google[0].api_key
        return config.GOOGLE_LLM_API

    def get_candidate_workers(
        self,
        providers: Optional[List[str]] = None,
        max_priority: Optional[int] = None,
    ) -> List[PoolWorker]:
        """
        Returns an ordered list of workers to attempt.
        Within each priority tier:
          - Healthy workers are placed first and balanced via Round-Robin.
          - In-cooldown workers are placed at the end of the tier as fallback.
        Tiers are processed in ascending order of priority (1 -> 2 -> 3...).
        """
        self.ensure_initialized()
        now = time.time()

        filtered_workers = self.workers
        if providers:
            prov_set = {p.lower() for p in providers}
            filtered_workers = [w for w in filtered_workers if w.provider.lower() in prov_set]
        if max_priority is not None:
            filtered_workers = [w for w in filtered_workers if w.priority <= max_priority]

        # Group by priority tier
        tiers: Dict[int, List[PoolWorker]] = {}
        for w in filtered_workers:
            tiers.setdefault(w.priority, []).append(w)

        ordered_healthy: List[PoolWorker] = []
        ordered_cooldown: List[PoolWorker] = []

        for prio in sorted(tiers.keys()):
            tier_workers = tiers[prio]
            healthy = [w for w in tier_workers if w.is_healthy(now)]
            on_cooldown = [w for w in tier_workers if not w.is_healthy(now)]

            # Rotate healthy workers within the tier
            if len(healthy) > 1:
                rr_index = self._tier_round_robin.get(prio, 0)
                rotated_healthy = healthy[rr_index % len(healthy):] + healthy[:rr_index % len(healthy)]
                self._tier_round_robin[prio] = rr_index + 1
                ordered_healthy.extend(rotated_healthy)
            else:
                ordered_healthy.extend(healthy)

            ordered_cooldown.extend(on_cooldown)

        return ordered_healthy + ordered_cooldown

    def mark_cooldown(self, worker: PoolWorker, error: Optional[Any] = None) -> None:
        """Places a worker on cooldown due to rate-limit, overload, or temporary error."""
        duration = DEFAULT_COOLDOWN_SECONDS
        if error:
            if is_auth_error(error):
                duration = EXTENDED_COOLDOWN_SECONDS * 5  # 15 mins for invalid key
            elif is_rate_limit_or_overloaded_error(error):
                duration = DEFAULT_COOLDOWN_SECONDS
            else:
                duration = 30.0

        worker.cooldown_until = time.time() + duration
        worker.failure_count += 1
        logger.warning(
            f"[LLMPoolManager] Worker '{worker.label}' placed on cooldown for {duration:.0f}s "
            f"(failure_count={worker.failure_count}). Reason: {error}"
        )

    def mark_success(self, worker: PoolWorker) -> None:
        """Marks a worker as successfully executed."""
        worker.failure_count = 0
        worker.last_used_at = time.time()


# Global Singleton Pool Manager Instance
llm_pool = LLMPoolManager()
