import asyncio
import base64
import json
import logging
from typing import Optional, List, Dict, Any, Tuple, Callable, Coroutine, Union
import aiohttp
from google import genai
from google.genai import types
from openai import AsyncOpenAI

from config import config
import hyperparams
from utils.agent.context import ToolContext
from utils.agent.registry import registry
# Import tools so they are loaded in registry
import utils.agent.tools  # noqa: F401
from utils.ai_errors import AIErrorKind, AIUnavailableError, exhausted, wrap
from utils.llm_pool import llm_pool, PoolWorker

# Suppress AFC warning since Dexel intentionally executes its own tool calls
logging.getLogger("google_genai.models").setLevel(logging.ERROR)

logger = logging.getLogger("dexel.agent")

DEFAULT_CASCADE_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
]

DEFAULT_PROVIDER_MODELS = {
    "google": "gemini-3.5-flash-lite",
    "openai": "gpt-4o",
    "groq": "llama-3.3-70b-versatile",
    "grok": "grok-2",
    "anthropic": "claude-3-5-sonnet-latest",
    "openrouter": "deepseek/deepseek-r1",
    "nvidia": "deepseek-ai/deepseek-v4-flash-0731",
    "custom": "gpt-4o",
}

DEFAULT_BASE_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "grok": "https://api.x.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
}


def _truncate_tool_payload(obj: Any, max_str_len: int = hyperparams.AGENT_TOOL_PAYLOAD_MAX_CHARS, max_list_items: int = hyperparams.AGENT_TOOL_PAYLOAD_MAX_ITEMS) -> Any:
    """Recursively truncates large strings and lists in tool payloads to optimize token consumption."""
    if isinstance(obj, str):
        if len(obj) > max_str_len:
            return obj[:max_str_len] + f"... [truncated {len(obj) - max_str_len} chars to optimize tokens]"
        return obj
    elif isinstance(obj, list):
        if len(obj) > max_list_items:
            truncated_list = [_truncate_tool_payload(x, max_str_len, max_list_items) for x in obj[:max_list_items]]
            truncated_list.append(f"... [and {len(obj) - max_list_items} more items omitted for token efficiency]")
            return truncated_list
        return [_truncate_tool_payload(x, max_str_len, max_list_items) for x in obj]
    elif isinstance(obj, dict):
        return {k: _truncate_tool_payload(v, max_str_len, max_list_items) for k, v in obj.items()}
    return obj


async def _timed(coro: Any) -> Any:
    """One provider call, cut off after AI_CALL_TIMEOUT_SECONDS so a hung provider can't stall a turn."""
    return await asyncio.wait_for(coro, timeout=hyperparams.AI_CALL_TIMEOUT_SECONDS)


async def _run_calls(calls: List[Any], name_of: Callable[[Any], str], run_one: Callable[[Any], Coroutine]) -> List[Any]:
    """Run one reply's tool calls. When any of them changes something they run one by one in the model's order
    (a later step may use what an earlier one staged or created); read-only batches run concurrently."""
    if any(registry.is_mutation(name_of(c)) for c in calls):
        results: List[Any] = []
        for c in calls:
            try:
                results.append(await run_one(c))
            except Exception as e:  # same shape as gather(return_exceptions=True)
                results.append(e)
        return results
    return list(await asyncio.gather(*(run_one(c) for c in calls), return_exceptions=True))


def _history_parts(user_prompt: str, images: Optional[List[Tuple[bytes, str]]]) -> List[types.Part]:
    """The user turn as kept in channel history: text only. Image bytes stay out of history, so they aren't
    re-sent (and re-billed) on every later turn or held in memory."""
    text = user_prompt
    if images:
        text = f"[{len(images)} image(s) were attached to this message]\n{user_prompt}"
    return [types.Part.from_text(text=text)]


async def _server_disabled_categories(ctx: ToolContext) -> List[str]:
    """Tool categories the server switched off in its AI settings (web search, admin, moderation)."""
    if not getattr(ctx, "guild", None) or not getattr(ctx, "db", None):
        return []
    try:
        from utils.ai_cache import ai_cache

        cfg = await ai_cache.get_ai_config(ctx.db, ctx.guild.id) or {}
    except Exception:
        return []
    out: List[str] = []
    if not cfg.get("tools_web_search", True):
        out += ["external", "research"]
    if not cfg.get("tools_admin", True):
        out += ["admin", "server_admin"]
    if not cfg.get("tools_moderation", True):
        out.append("moderation")
    return out


class AgentRunner:
    """Multi-turn autonomous ReAct execution engine supporting Google Gemini, OpenAI, Groq, Grok, Anthropic, and OpenRouter."""

    def __init__(
        self,
        provider: str = "google",
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        model_name: Optional[str] = None,
    ):
        self.provider = provider.lower().strip() if provider else "google"
        self.is_custom_provider = bool(
            api_key
            and api_key not in getattr(config, "GOOGLE_LLM_API_KEYS", [config.GOOGLE_LLM_API])
            and api_key != config.GOOGLE_LLM_API
            and api_key != getattr(config, "NVIDIA_API_KEY", "")
            and api_key != config.GROQ_API_KEY
        )
        self.api_key = api_key or (config.GOOGLE_LLM_API if self.provider == "google" else "")
        self.model = model or model_name or DEFAULT_PROVIDER_MODELS.get(self.provider, "gemini-3.5-flash-lite")
        self.base_url = base_url or DEFAULT_BASE_URLS.get(self.provider)

        # Clients
        self.gemini_client: Optional[genai.Client] = None
        self.openai_client: Optional[AsyncOpenAI] = None

        if self.provider == "google":
            if self.is_custom_provider and self.api_key:
                self.gemini_client = llm_pool.get_gemini_client(self.api_key)
        elif self.provider in ("openai", "groq", "grok", "openrouter", "nvidia", "custom"):
            self.openai_client = llm_pool.get_openai_client(
                api_key=self.api_key or "no-key",
                base_url=self.base_url,
            )

    @staticmethod
    def _sanitize_contents(contents: List[types.Content]) -> List[types.Content]:
        """Sanitizes a list of Content objects to strictly satisfy Gemini API conversation invariants."""
        if not contents:
            return []

        cleaned_raw: List[types.Content] = []
        for c in contents:
            raw_role = getattr(c, "role", "user") or "user"
            role = "model" if raw_role == "model" else "user"
            parts = []
            for p in (getattr(c, "parts", None) or []):
                if getattr(p, "thought", False):
                    continue
                parts.append(p)

            if not parts:
                continue

            cleaned_raw.append(types.Content(role=role, parts=parts))

        if not cleaned_raw:
            return []

        paired_contents: List[types.Content] = []
        i = 0
        n = len(cleaned_raw)

        while i < n:
            curr = cleaned_raw[i]
            has_func_call = curr.role == "model" and any(
                getattr(p, "function_call", None) is not None for p in (curr.parts or [])
            )
            has_func_resp = curr.role == "user" and any(
                getattr(p, "function_response", None) is not None for p in (curr.parts or [])
            )

            if has_func_call:
                if i + 1 < n and cleaned_raw[i + 1].role == "user" and any(
                    getattr(p, "function_response", None) is not None for p in (cleaned_raw[i + 1].parts or [])
                ):
                    paired_contents.append(curr)
                    paired_contents.append(cleaned_raw[i + 1])
                    i += 2
                    continue
                else:
                    curr_parts = curr.parts or []
                    non_call_parts = [p for p in curr_parts if getattr(p, "function_call", None) is None]
                    call_names = [p.function_call.name for p in curr_parts if getattr(p, "function_call", None) is not None]
                    text_fallback = f"[Executed {', '.join(call_names)}]"
                    if not non_call_parts:
                        non_call_parts = [types.Part.from_text(text=text_fallback)]
                    paired_contents.append(types.Content(role="model", parts=non_call_parts))
                    i += 1
                    continue

            if has_func_resp:
                i += 1
                continue

            paired_contents.append(curr)
            i += 1

        if not paired_contents:
            return []

        start_idx = 0
        while start_idx < len(paired_contents) and paired_contents[start_idx].role != "user":
            start_idx += 1

        valid_stream = paired_contents[start_idx:]
        if not valid_stream:
            return []

        merged: List[types.Content] = []
        for turn in valid_stream:
            if not merged:
                merged.append(turn)
                continue

            prev = merged[-1]
            prev_is_func_resp = prev.role == "user" and any(
                getattr(p, "function_response", None) is not None for p in (prev.parts or [])
            )
            turn_is_func_resp = turn.role == "user" and any(
                getattr(p, "function_response", None) is not None for p in (turn.parts or [])
            )

            if prev.role == turn.role and not prev_is_func_resp and not turn_is_func_resp:
                prev_parts = list(prev.parts or [])
                curr_parts = list(turn.parts or [])
                merged[-1] = types.Content(role=prev.role, parts=prev_parts + curr_parts)
            else:
                merged.append(turn)

        return merged

    async def _call_gemini_cascade(
        self,
        contents: List[types.Content],
        system_instruction: str,
        tools: List[types.Tool],
        models_to_try: Optional[List[str]] = None,
        requires_vision: bool = False,
    ) -> Tuple[Any, str]:
        """Executes Google Gemini model cascade with pooled (Model + API Key) rotation."""
        sanitized_contents = self._sanitize_contents(contents)
        last_error = None

        def _is_valid_candidate(cand: Any) -> bool:
            if not cand or not getattr(cand, "content", None):
                return False
            cand_parts = getattr(cand.content, "parts", None) or []
            if not cand_parts:
                return False
            has_func = any(getattr(p, "function_call", None) is not None for p in cand_parts)
            has_text = any(getattr(p, "text", None) and not getattr(p, "thought", False) and p.text.strip() for p in cand_parts)
            return has_func or has_text

        # Custom BYOK override path
        if self.is_custom_provider:
            if not self.gemini_client and self.api_key:
                self.gemini_client = llm_pool.get_gemini_client(self.api_key)

            candidates = models_to_try or ([self.model] if self.model not in DEFAULT_CASCADE_MODELS else DEFAULT_CASCADE_MODELS)
            candidate_fallback = None
            for model_name in candidates:
                try:
                    is_gemini_3 = "3." in model_name or "flash-lite" in model_name
                    model_tools = None if "gemma" in model_name.lower() else tools

                    if is_gemini_3:
                        response = await _timed(self.gemini_client.aio.models.generate_content(
                            model=model_name,
                            contents=sanitized_contents,
                            config=types.GenerateContentConfig(
                                system_instruction=system_instruction,
                                tools=model_tools,
                                temperature=0.4,
                                thinking_config=types.ThinkingConfig(
                                    thinking_level=types.ThinkingLevel.LOW
                                ),
                            ),
                        ))
                    else:
                        response = await _timed(self.gemini_client.aio.models.generate_content(
                            model=model_name,
                            contents=sanitized_contents,
                            config=types.GenerateContentConfig(
                                system_instruction=system_instruction,
                                tools=model_tools,
                                temperature=0.4,
                            ),
                        ))
                    if response and response.candidates:
                        candidate = response.candidates[0]
                        if candidate.content and candidate.content.parts:
                            if _is_valid_candidate(candidate):
                                return response, model_name
                            candidate_fallback = (response, model_name)
                        finish_reason = getattr(candidate, "finish_reason", "UNKNOWN")
                        logger.warning(
                            f"[AgentRunner] Custom model '{model_name}' returned empty non-thought text ({finish_reason}). Trying fallback..."
                        )
                        last_error = f"Empty parts ({finish_reason})"
                except Exception as e:
                    logger.warning(f"[AgentRunner] Custom model '{model_name}' failed: {e}. Trying fallback...")
                    last_error = e

            if candidate_fallback:
                return candidate_fallback

            raise exhausted("All Gemini models failed for the custom key.", last_error)

        # Default bot pool path (Round-Robin across Google keys for Tier 1 Gemini 3.5, Tier 2 Gemini 3.1, etc.)
        google_workers = llm_pool.get_candidate_workers(providers=["google"], requires_vision=requires_vision,
                                                        healthy_only=True)
        if not google_workers:
            # Everything is cooling down: a short overload bench is worth one more try, long benches are not.
            google_workers = llm_pool.soonest_recovering(providers=["google"])
        if not google_workers:
            raise exhausted("All Google Gemini workers are cooling down.")
        google_workers = google_workers[:hyperparams.AI_MAX_WORKER_ATTEMPTS]

        candidate_fallback = None
        for worker in google_workers:
            try:
                client = llm_pool.get_gemini_client(worker.api_key)
                model_name = worker.model
                is_gemini_3 = "3." in model_name or "flash-lite" in model_name
                model_tools = None if "gemma" in model_name.lower() else tools

                if is_gemini_3:
                    response = await _timed(client.aio.models.generate_content(
                        model=model_name,
                        contents=sanitized_contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            tools=model_tools,
                            temperature=0.4,
                            thinking_config=types.ThinkingConfig(
                                thinking_level=types.ThinkingLevel.LOW
                            ),
                        ),
                    ))
                else:
                    response = await _timed(client.aio.models.generate_content(
                        model=model_name,
                        contents=sanitized_contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            tools=model_tools,
                            temperature=0.4,
                        ),
                    ))

                if response and response.candidates:
                    candidate = response.candidates[0]
                    if candidate.content and candidate.content.parts:
                        if _is_valid_candidate(candidate):
                            llm_pool.mark_success(worker)
                            return response, model_name
                        candidate_fallback = (response, model_name)
                    finish_reason = getattr(candidate, "finish_reason", "UNKNOWN")
                    logger.warning(
                        f"[AgentRunner] Worker '{worker.label}' returned empty non-thought text ({finish_reason}). Trying fallback..."
                    )
                    last_error = f"Empty parts ({finish_reason})"
            except Exception as e:
                logger.warning(f"[AgentRunner] Worker '{worker.label}' failed: {e}. Trying fallback...")
                llm_pool.mark_cooldown(worker, e)
                last_error = e
                continue

        if candidate_fallback:
            return candidate_fallback

        raise exhausted("All pooled Gemini workers failed.", last_error)

    async def _run_gemini_loop(
        self,
        ctx: ToolContext,
        user_prompt: str,
        system_instruction: str,
        chat_history: Optional[List[types.Content]] = None,
        images: Optional[List[Tuple[bytes, str]]] = None,
        models: Optional[List[str]] = None,
        max_iterations: int = hyperparams.AGENT_MAX_ITERATIONS,
        status_callback: Optional[Callable[[Union[Dict[str, Any], str]], Coroutine]] = None,
        allowed_categories: Optional[List[str]] = None,
        allowed_subagents: Optional[List[str]] = None,
        disabled_categories: Optional[List[str]] = None,
        is_orchestrator: bool = True,
    ) -> Tuple[str, int, List[types.Content]]:
        """Executes native Gemini ReAct loop."""
        contents: List[types.Content] = []
        if chat_history:
            contents.extend(chat_history)

        user_parts: List[types.Part] = []
        if images:
            for img_bytes, mime_type in images:
                user_parts.append(types.Part.from_bytes(data=img_bytes, mime_type=mime_type))
        user_parts.append(types.Part.from_text(text=user_prompt))
        contents.append(types.Content(role="user", parts=user_parts))

        tools = [
            registry.get_tool_definitions(
                ctx=ctx,
                allowed_categories=allowed_categories,
                allowed_subagents=allowed_subagents,
                disabled_categories=disabled_categories,
                is_orchestrator=is_orchestrator,
            )
        ]

        total_tokens = 0
        previous_call_signatures: List[Tuple[str, Tuple[Tuple[str, str], ...]]] = []
        consecutive_stall_count = 0

        for iteration in range(max_iterations):
            try:
                response, used_model = await self._call_gemini_cascade(
                    contents=contents,
                    system_instruction=system_instruction,
                    tools=tools,
                    models_to_try=models,
                    requires_vision=bool(images),
                )
            except Exception as e:
                logger.error(f"[AgentRunner] Gemini ReAct iteration {iteration + 1} failed: {e}")
                raise wrap(e)

            usage = getattr(response, "usage_metadata", None)
            if usage:
                iteration_tokens = getattr(usage, "total_token_count", 0) or (
                    getattr(usage, "prompt_token_count", 0) + getattr(usage, "candidates_token_count", 0)
                )
                total_tokens += iteration_tokens

            if not response.candidates or not response.candidates[0].content or not response.candidates[0].content.parts:
                finish_reason = getattr(response.candidates[0], "finish_reason", "UNKNOWN") if (response and response.candidates) else "NO_CANDIDATES"
                logger.warning(f"[AgentRunner] Gemini returned empty or filtered response ({finish_reason})")
                raise AIUnavailableError(f"Empty or filtered response ({finish_reason})", kind=AIErrorKind.BLOCKED,
                                         retryable=False)

            candidate = response.candidates[0]
            candidate_content = candidate.content
            contents.append(candidate_content)
            parts = candidate_content.parts or []

            function_calls = [part.function_call for part in parts if getattr(part, "function_call", None) is not None]

            if not function_calls:
                final_text = "".join(
                    part.text for part in parts if hasattr(part, "text") and not getattr(part, "thought", False) and getattr(part, "text", None)
                ).strip()

                if not final_text:
                    thought_parts = [
                        part.text.strip() for part in parts
                        if getattr(part, "thought", False) and getattr(part, "text", None) and part.text.strip()
                    ]
                    if thought_parts:
                        final_text = thought_parts[-1]
                    else:
                        final_text = "I have processed your request."

                final_text = final_text.strip() or "I have processed your request."

                clean_history = list(chat_history) if chat_history else []
                clean_history.append(types.Content(role="user", parts=_history_parts(user_prompt, images)))
                clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=final_text)]))
                clean_history = self._sanitize_contents(clean_history)
                return final_text, total_tokens, clean_history

            current_signatures = []
            for call in function_calls:
                args_dict = dict(call.args) if hasattr(call, "args") and call.args else {}
                args_tuple = tuple(sorted((k, str(v)) for k, v in args_dict.items()))
                current_signatures.append((call.name, args_tuple))

            if current_signatures and current_signatures == previous_call_signatures:
                consecutive_stall_count += 1
            else:
                consecutive_stall_count = 0
            previous_call_signatures = current_signatures

            async def _run_single_tool(call: Any) -> Tuple[str, Any, int]:
                tool_name = call.name
                tool_args = dict(call.args) if hasattr(call, "args") and call.args else {}
                t0 = asyncio.get_event_loop().time()
                tool_result = await registry.execute(tool_name, ctx, **tool_args)
                duration_ms = max(1, int((asyncio.get_event_loop().time() - t0) * 1000))
                return tool_name, tool_result, duration_ms

            results = await _run_calls(function_calls, lambda c: c.name, _run_single_tool)

            tool_response_parts: List[types.Part] = []
            for i, res in enumerate(results):
                call = function_calls[i]
                tool_args = dict(call.args) if hasattr(call, "args") and call.args else {}
                args_summary = ", ".join(f"{k}={v!r}" for k, v in list(tool_args.items())[:2])

                if isinstance(res, Exception):
                    tool_name = call.name
                    payload = {"error": f"Tool execution failed: {str(res)}"}
                    duration_ms = 0
                else:
                    tool_name, payload, duration_ms = res

                if hasattr(ctx, "executed_tools"):
                    ctx.executed_tools.append({
                        "name": tool_name,
                        "args": tool_args,
                        "result": payload,
                        "duration_ms": duration_ms,
                    })

                if consecutive_stall_count >= 2 and isinstance(payload, dict):
                    payload["stall_warning"] = "Loop detected: Identical tool call repeated without progress."

                if status_callback:
                    subagent = registry.get_subagent_info(tool_name)
                    dur_str = f" ({duration_ms}ms)" if duration_ms > 0 else ""
                    is_err = isinstance(payload, dict) and "error" in payload
                    err_icon = "❌ " if is_err else ""
                    event_payload = {
                        "subagent_id": subagent.get("id", "general"),
                        "subagent_name": subagent.get("name", "Agent"),
                        "subagent_emoji": subagent.get("emoji", "🤖"),
                        "subagent_title": subagent.get("title", "Agent"),
                        "tool_name": tool_name,
                        "args_summary": args_summary,
                        "duration_ms": duration_ms,
                        "line": f"{err_icon}`{tool_name}({args_summary})`{dur_str}",
                    }
                    try:
                        await status_callback(event_payload)
                    except Exception:
                        pass

                truncated_payload = _truncate_tool_payload(payload)
                response_dict = truncated_payload if isinstance(truncated_payload, dict) else {"result": truncated_payload}
                tool_response_parts.append(
                    types.Part.from_function_response(name=tool_name, response=response_dict)
                )

            contents.append(types.Content(role="user", parts=tool_response_parts))

        fallback_msg = "I completed the requested actions, but reached the maximum reasoning steps before finalizing a response."
        clean_history = list(chat_history) if chat_history else []
        clean_history.append(types.Content(role="user", parts=_history_parts(user_prompt, images)))
        clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=fallback_msg)]))
        clean_history = self._sanitize_contents(clean_history)
        return fallback_msg, total_tokens, clean_history

    async def _run_openai_loop(
        self,
        ctx: ToolContext,
        user_prompt: str,
        system_instruction: str,
        chat_history: Optional[List[types.Content]] = None,
        images: Optional[List[Tuple[bytes, str]]] = None,
        max_iterations: int = hyperparams.AGENT_MAX_ITERATIONS,
        status_callback: Optional[Callable[[Union[Dict[str, Any], str]], Coroutine]] = None,
        allowed_categories: Optional[List[str]] = None,
        allowed_subagents: Optional[List[str]] = None,
        disabled_categories: Optional[List[str]] = None,
        is_orchestrator: bool = True,
    ) -> Tuple[str, int, List[types.Content]]:
        """Executes OpenAI / Grok / OpenRouter ReAct loop using AsyncOpenAI."""
        if not self.openai_client:
            self.openai_client = AsyncOpenAI(api_key=self.api_key or "no-key", base_url=self.base_url)

        tools = registry.get_openai_tools(
            ctx=ctx,
            allowed_categories=allowed_categories,
            allowed_subagents=allowed_subagents,
            disabled_categories=disabled_categories,
            is_orchestrator=is_orchestrator,
        )

        messages: List[Dict[str, Any]] = [{"role": "system", "content": system_instruction}]

        # Convert Gemini chat history if present
        if chat_history:
            for turn in chat_history:
                role = "assistant" if turn.role == "model" else "user"
                turn_text = "".join(
                    p.text for p in (turn.parts or []) if hasattr(p, "text") and getattr(p, "text", None)
                )
                if turn_text:
                    messages.append({"role": role, "content": turn_text})

        # Build current user turn
        if images:
            user_content_list: List[Dict[str, Any]] = [{"type": "text", "text": user_prompt}]
            for img_bytes, mime_type in images:
                b64_str = base64.b64encode(img_bytes).decode("utf-8")
                user_content_list.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64_str}"},
                })
            messages.append({"role": "user", "content": user_content_list})
        else:
            messages.append({"role": "user", "content": user_prompt})

        total_tokens = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0

        for iteration in range(max_iterations):
            try:
                kwargs: Dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "temperature": 0.4,
                }
                if tools:
                    kwargs["tools"] = tools

                response = await _timed(self.openai_client.chat.completions.create(**kwargs))
            except Exception as e:
                logger.error(f"[AgentRunner] {self.provider} ReAct iteration {iteration + 1} failed: {e}")
                raise wrap(e)

            if response.usage:
                total_prompt_tokens += response.usage.prompt_tokens or 0
                total_completion_tokens += response.usage.completion_tokens or 0
                total_tokens += response.usage.total_tokens or (total_prompt_tokens + total_completion_tokens)

            choice = response.choices[0]
            msg = choice.message

            if not msg.tool_calls:
                final_text = (msg.content or "").strip()
                if not final_text:
                    reasoning = getattr(msg, "reasoning_content", None) or ""
                    if reasoning.strip():
                        final_text = reasoning.strip()
                    else:
                        final_text = "I have processed your request."
                # Return standard Gemini Content list for history compatibility
                clean_history = list(chat_history) if chat_history else []
                clean_history.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))
                clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=final_text)]))
                return final_text, total_tokens, clean_history

            # Append assistant turn with tool calls
            messages.append(msg.model_dump())

            async def _run_single_openai_tool(tc: Any) -> Tuple[str, str, Any, int]:
                tool_id = tc.id
                tool_name = tc.function.name
                try:
                    tool_args = json.loads(tc.function.arguments) if tc.function.arguments else {}
                except Exception:
                    tool_args = {}
                t0 = asyncio.get_event_loop().time()
                tool_result = await registry.execute(tool_name, ctx, **tool_args)
                duration_ms = max(1, int((asyncio.get_event_loop().time() - t0) * 1000))
                return tool_id, tool_name, tool_result, duration_ms

            results = await _run_calls(msg.tool_calls, lambda tc: tc.function.name, _run_single_openai_tool)

            for i, res in enumerate(results):
                tc = msg.tool_calls[i]
                if isinstance(res, Exception):
                    tool_id = tc.id
                    tool_name = tc.function.name
                    payload = {"error": f"Tool execution failed: {str(res)}"}
                    duration_ms = 0
                else:
                    tool_id, tool_name, payload, duration_ms = res

                if hasattr(ctx, "executed_tools"):
                    ctx.executed_tools.append({
                        "name": tool_name,
                        "args": tc.function.arguments if hasattr(tc, "function") else {},
                        "result": payload,
                        "duration_ms": duration_ms,
                    })

                if status_callback:
                    subagent = registry.get_subagent_info(tool_name)
                    dur_str = f" ({duration_ms}ms)" if duration_ms > 0 else ""
                    is_err = isinstance(payload, dict) and "error" in payload
                    err_icon = "❌ " if is_err else ""
                    event_payload = {
                        "subagent_id": subagent.get("id", "general"),
                        "subagent_name": subagent.get("name", "Agent"),
                        "subagent_emoji": subagent.get("emoji", "🤖"),
                        "subagent_title": subagent.get("title", "Agent"),
                        "tool_name": tool_name,
                        "args_summary": tc.function.arguments[:50] if tc.function.arguments else "",
                        "duration_ms": duration_ms,
                        "line": f"{err_icon}`{tool_name}`{dur_str}",
                    }
                    try:
                        await status_callback(event_payload)
                    except Exception:
                        pass

                truncated_payload = _truncate_tool_payload(payload)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_id,
                    "name": tool_name,
                    "content": json.dumps(truncated_payload, default=str),
                })

        fallback_msg = "Completed requested actions (reasoning step limit reached)."
        clean_history = list(chat_history) if chat_history else []
        clean_history.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))
        clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=fallback_msg)]))
        return fallback_msg, total_tokens, clean_history

    async def _run_anthropic_loop(
        self,
        ctx: ToolContext,
        user_prompt: str,
        system_instruction: str,
        chat_history: Optional[List[types.Content]] = None,
        images: Optional[List[Tuple[bytes, str]]] = None,
        max_iterations: int = hyperparams.AGENT_MAX_ITERATIONS,
        status_callback: Optional[Callable[[Union[Dict[str, Any], str]], Coroutine]] = None,
        allowed_categories: Optional[List[str]] = None,
        allowed_subagents: Optional[List[str]] = None,
        disabled_categories: Optional[List[str]] = None,
        is_orchestrator: bool = True,
    ) -> Tuple[str, int, List[types.Content]]:
        """Executes Anthropic Claude ReAct loop via direct async HTTP."""
        tools = registry.get_anthropic_tools(
            ctx=ctx,
            allowed_categories=allowed_categories,
            allowed_subagents=allowed_subagents,
            disabled_categories=disabled_categories,
            is_orchestrator=is_orchestrator,
        )

        messages: List[Dict[str, Any]] = []
        if chat_history:
            for turn in chat_history:
                role = "assistant" if turn.role == "model" else "user"
                turn_text = "".join(
                    p.text for p in (turn.parts or []) if hasattr(p, "text") and getattr(p, "text", None)
                )
                if turn_text:
                    messages.append({"role": role, "content": turn_text})

        if images:
            user_blocks: List[Dict[str, Any]] = []
            for img_bytes, mime_type in images:
                b64_str = base64.b64encode(img_bytes).decode("utf-8")
                user_blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime_type, "data": b64_str},
                })
            user_blocks.append({"type": "text", "text": user_prompt})
            messages.append({"role": "user", "content": user_blocks})
        else:
            messages.append({"role": "user", "content": user_prompt})

        total_tokens = 0
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        async with aiohttp.ClientSession() as session:
            for iteration in range(max_iterations):
                payload_data: Dict[str, Any] = {
                    "model": self.model,
                    "system": system_instruction,
                    "messages": messages,
                    "max_tokens": 4096,
                    "temperature": 0.4,
                }
                if tools:
                    payload_data["tools"] = tools

                try:
                    async with session.post(
                        "https://api.anthropic.com/v1/messages",
                        headers=headers,
                        json=payload_data,
                        timeout=aiohttp.ClientTimeout(total=hyperparams.AI_CALL_TIMEOUT_SECONDS),
                    ) as resp:
                        if resp.status != 200:
                            err_text = await resp.text()
                            logger.error(f"[AgentRunner] Anthropic HTTP {resp.status}: {err_text[:500]}")
                            err = RuntimeError(f"Anthropic HTTP {resp.status}")
                            err.status_code = resp.status  # type: ignore[attr-defined]
                            raise wrap(err)
                        data = await resp.json()
                except AIUnavailableError:
                    raise
                except Exception as e:
                    logger.error(f"[AgentRunner] Anthropic call failed: {e}")
                    raise wrap(e)

                usage = data.get("usage", {})
                total_tokens += (usage.get("input_tokens", 0) + usage.get("output_tokens", 0))

                content_blocks = data.get("content", [])
                tool_use_blocks = [b for b in content_blocks if b.get("type") == "tool_use"]

                if not tool_use_blocks:
                    final_text = "".join(b.get("text", "") for b in content_blocks if b.get("type") == "text").strip()
                    clean_history = list(chat_history) if chat_history else []
                    clean_history.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))
                    clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=final_text)]))
                    return final_text, total_tokens, clean_history

                messages.append({"role": "assistant", "content": content_blocks})

                async def _run_single_anthropic_tool(tu: Any) -> Tuple[str, str, Any, int]:
                    tu_id = tu.get("id", "")
                    tu_name = tu.get("name", "")
                    tu_input = tu.get("input", {})
                    t0 = asyncio.get_event_loop().time()
                    tool_result = await registry.execute(tu_name, ctx, **tu_input)
                    duration_ms = max(1, int((asyncio.get_event_loop().time() - t0) * 1000))
                    return tu_id, tu_name, tool_result, duration_ms

                results = await _run_calls(tool_use_blocks, lambda tu: tu.get("name", ""), _run_single_anthropic_tool)

                tool_result_blocks = []
                for i, res in enumerate(results):
                    tu = tool_use_blocks[i]
                    if isinstance(res, Exception):
                        tu_id = tu.get("id", "")
                        tu_name = tu.get("name", "")
                        payload = {"error": f"Tool execution failed: {str(res)}"}
                        duration_ms = 0
                    else:
                        tu_id, tu_name, payload, duration_ms = res

                    if hasattr(ctx, "executed_tools"):
                        ctx.executed_tools.append({
                            "name": tu_name,
                            "args": tu.get("input", {}),
                            "result": payload,
                            "duration_ms": duration_ms,
                        })

                    if status_callback:
                        subagent = registry.get_subagent_info(tu_name)
                        dur_str = f" ({duration_ms}ms)" if duration_ms > 0 else ""
                        is_err = isinstance(payload, dict) and "error" in payload
                        err_icon = "❌ " if is_err else ""
                        event_payload = {
                            "subagent_id": subagent.get("id", "general"),
                            "subagent_name": subagent.get("name", "Agent"),
                            "subagent_emoji": subagent.get("emoji", "🤖"),
                            "subagent_title": subagent.get("title", "Agent"),
                            "tool_name": tu_name,
                            "args_summary": "",
                            "duration_ms": duration_ms,
                            "line": f"{err_icon}`{tu_name}`{dur_str}",
                        }
                        try:
                            await status_callback(event_payload)
                        except Exception:
                            pass

                    truncated_payload = _truncate_tool_payload(payload)
                    tool_result_blocks.append({
                        "type": "tool_result",
                        "tool_use_id": tu_id,
                        "content": json.dumps(truncated_payload, default=str),
                    })

                messages.append({"role": "user", "content": tool_result_blocks})

        fallback_msg = "Completed requested actions (reasoning step limit reached)."
        clean_history = list(chat_history) if chat_history else []
        clean_history.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))
        clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=fallback_msg)]))
        return fallback_msg, total_tokens, clean_history

    async def run(self, ctx: ToolContext, *args: Any, disabled_categories: Optional[List[str]] = None, **kwargs: Any) -> Tuple[str, int, List[types.Content]]:
        """Run one agent turn with the server's AI tool switches applied and tool calls limited to the tools
        this turn was offered (a model can't call a tool by name that was filtered out).

        The switches come from the server's AI config whatever the caller passes, so every path (AI channel,
        /ai chat, DMs, plan turns, tickets, delegated specialists) obeys them."""
        disabled = set(disabled_categories or [])
        disabled |= set(await _server_disabled_categories(ctx))
        allowed_categories = kwargs.get("allowed_categories")
        allowed_subagents = kwargs.get("allowed_subagents")
        is_orchestrator = kwargs.get("is_orchestrator")
        if is_orchestrator is None:
            is_orchestrator = allowed_subagents is None and allowed_categories is None
        offered = {
            name for name, _ in registry._eligible_tools(
                ctx, allowed_categories, allowed_subagents, sorted(disabled) or None, is_orchestrator)
        }
        if ctx.extra.get("specialist_depth", 0) >= 1:
            offered.discard("delegate_to_specialist")  # specialists don't delegate again
        previous = ctx.extra.get("offered_tools")
        ctx.extra["offered_tools"] = offered
        try:
            return await self._run(ctx, *args, disabled_categories=sorted(disabled) or None, **kwargs)
        finally:
            if previous is None:
                ctx.extra.pop("offered_tools", None)
            else:
                ctx.extra["offered_tools"] = previous

    async def _run(
        self,
        ctx: ToolContext,
        user_prompt: str,
        system_instruction: str,
        chat_history: Optional[List[types.Content]] = None,
        images: Optional[List[Tuple[bytes, str]]] = None,
        models: Optional[List[str]] = None,
        max_iterations: int = hyperparams.AGENT_MAX_ITERATIONS,
        status_callback: Optional[Callable[[Union[Dict[str, Any], str]], Coroutine]] = None,
        allowed_categories: Optional[List[str]] = None,
        allowed_subagents: Optional[List[str]] = None,
        disabled_categories: Optional[List[str]] = None,
        is_orchestrator: Optional[bool] = None,
    ) -> Tuple[str, int, List[types.Content]]:
        """
        Executes a multi-turn ReAct loop across the configured provider:
        - provider='google': Gemini SDK ReAct cascade
        - provider='openai' | 'grok' | 'openrouter' | 'custom': AsyncOpenAI chat completion tool calling
        - provider='anthropic': Claude messages tool use API
        """
        if status_callback:
            ctx.extra["status_callback"] = status_callback

        if is_orchestrator is None:
            # If specific subagents or categories are requested (e.g. from delegation or tickets), we are not in orchestrator mode
            is_orchestrator = (allowed_subagents is None and allowed_categories is None)

        if self.provider == "google":
            try:
                return await self._run_gemini_loop(
                    ctx=ctx,
                    user_prompt=user_prompt,
                    system_instruction=system_instruction,
                    chat_history=chat_history,
                    images=images,
                    models=models,
                    max_iterations=max_iterations,
                    status_callback=status_callback,
                    allowed_categories=allowed_categories,
                    allowed_subagents=allowed_subagents,
                    disabled_categories=disabled_categories,
                    is_orchestrator=is_orchestrator,
                )
            except Exception as e:
                if not self.is_custom_provider:
                    logger.warning(f"[AgentRunner] Google agent execution failed ({e}). Checking secondary pool fallbacks...")
                    fallback_workers = [
                        w for w in llm_pool.get_candidate_workers(requires_vision=bool(images), healthy_only=True)
                        if w.provider != "google"
                    ][:3]
                    for fb_worker in fallback_workers:
                        try:
                            logger.info(f"[AgentRunner] Cascading agent execution to fallback worker: {fb_worker.label}")
                            temp_runner = AgentRunner(
                                provider=fb_worker.provider,
                                api_key=fb_worker.api_key,
                                model=fb_worker.model,
                                base_url=fb_worker.base_url,
                            )
                            res = await temp_runner._run_openai_loop(
                                ctx=ctx,
                                user_prompt=user_prompt,
                                system_instruction=system_instruction,
                                chat_history=chat_history,
                                images=images,
                                max_iterations=max_iterations,
                                status_callback=status_callback,
                                allowed_categories=allowed_categories,
                                allowed_subagents=allowed_subagents,
                                disabled_categories=disabled_categories,
                                is_orchestrator=is_orchestrator,
                            )
                            llm_pool.mark_success(fb_worker)
                            return res
                        except Exception as fb_err:
                            logger.warning(f"[AgentRunner] Fallback worker {fb_worker.label} failed: {fb_err}")
                            llm_pool.mark_cooldown(fb_worker, fb_err)
                            continue
                raise wrap(e)
        elif self.provider in ("openai", "groq", "grok", "openrouter", "nvidia", "custom"):
            return await self._run_openai_loop(
                ctx=ctx,
                user_prompt=user_prompt,
                system_instruction=system_instruction,
                chat_history=chat_history,
                images=images,
                max_iterations=max_iterations,
                status_callback=status_callback,
                allowed_categories=allowed_categories,
                allowed_subagents=allowed_subagents,
                disabled_categories=disabled_categories,
                is_orchestrator=is_orchestrator,
            )
        elif self.provider == "anthropic":
            return await self._run_anthropic_loop(
                ctx=ctx,
                user_prompt=user_prompt,
                system_instruction=system_instruction,
                chat_history=chat_history,
                images=images,
                max_iterations=max_iterations,
                status_callback=status_callback,
                allowed_categories=allowed_categories,
                allowed_subagents=allowed_subagents,
                disabled_categories=disabled_categories,
                is_orchestrator=is_orchestrator,
            )
        else:
            # Fallback to Google Gemini
            return await self._run_gemini_loop(
                ctx=ctx,
                user_prompt=user_prompt,
                system_instruction=system_instruction,
                chat_history=chat_history,
                images=images,
                models=models,
                max_iterations=max_iterations,
                status_callback=status_callback,
                allowed_categories=allowed_categories,
                allowed_subagents=allowed_subagents,
                disabled_categories=disabled_categories,
                is_orchestrator=is_orchestrator,
            )
