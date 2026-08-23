import asyncio
import logging
from typing import Optional, List, Dict, Any, Tuple, Callable, Coroutine, Union
from google import genai
from google.genai import types

from config import config
import hyperparams
from utils.agent.context import ToolContext
from utils.agent.registry import registry
# Import tools so they are loaded in registry
import utils.agent.tools  # noqa: F401

logger = logging.getLogger("dexel.agent")

DEFAULT_CASCADE_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemma-4-31b-it",
]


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


class AgentRunner:
    """Multi-turn autonomous ReAct execution engine for Dexel AI."""

    def __init__(self, api_key: Optional[str] = None):
        key = api_key or config.GOOGLE_LLM_API
        self.client = genai.Client(api_key=key)

    @staticmethod
    def _sanitize_contents(contents: List[types.Content]) -> List[types.Content]:
        """
        Sanitizes a list of Content objects to strictly satisfy Gemini API conversation invariants:
        1. All roles must be 'user' or 'model' ('user' for prompts and function responses).
        2. First turn must be role='user'.
        3. Every model turn with function_call parts must be immediately followed by a user turn with matching function_response parts.
        4. No orphaned function responses or orphaned function calls.
        5. No consecutive standard turns with the same role (merges parts).
        6. Thought parts from past turns are stripped to prevent cascade/validation errors.
        """
        if not contents:
            return []

        # Step 1: Clean parts within each content & normalize roles
        cleaned_raw: List[types.Content] = []
        for c in contents:
            raw_role = getattr(c, "role", "user") or "user"
            role = "model" if raw_role == "model" else "user"
            parts = []
            for p in (getattr(c, "parts", None) or []):
                # Strip thought parts from past turns
                if getattr(p, "thought", False):
                    continue
                parts.append(p)

            if not parts:
                continue

            cleaned_raw.append(types.Content(role=role, parts=parts))

        if not cleaned_raw:
            return []

        # Step 2: Validate turn sequences & function call/response pairings
        paired_contents: List[types.Content] = []
        i = 0
        n = len(cleaned_raw)

        while i < n:
            curr = cleaned_raw[i]

            # Check if this content is a model turn with function calls
            has_func_call = curr.role == "model" and any(
                getattr(p, "function_call", None) is not None for p in (curr.parts or [])
            )

            # Check if this content is a user turn with function responses
            has_func_resp = curr.role == "user" and any(
                getattr(p, "function_response", None) is not None for p in (curr.parts or [])
            )

            if has_func_call:
                # The next turn MUST be a user turn with function responses
                if i + 1 < n and cleaned_raw[i + 1].role == "user" and any(
                    getattr(p, "function_response", None) is not None for p in (cleaned_raw[i + 1].parts or [])
                ):
                    paired_contents.append(curr)
                    paired_contents.append(cleaned_raw[i + 1])
                    i += 2
                    continue
                else:
                    # Orphaned function call: convert to text part so it doesn't break history
                    curr_parts = curr.parts or []
                    non_call_parts = [
                        p for p in curr_parts if getattr(p, "function_call", None) is None
                    ]
                    call_names = [
                        p.function_call.name for p in curr_parts if getattr(p, "function_call", None) is not None
                    ]
                    text_fallback = f"[Executed {', '.join(call_names)}]"
                    if not non_call_parts:
                        non_call_parts = [types.Part.from_text(text=text_fallback)]
                    paired_contents.append(types.Content(role="model", parts=non_call_parts))
                    i += 1
                    continue

            if has_func_resp:
                # Orphaned function response without preceding function call model turn -> discard
                i += 1
                continue

            paired_contents.append(curr)
            i += 1

        if not paired_contents:
            return []

        # Step 3: Ensure history starts with 'user'
        start_idx = 0
        while start_idx < len(paired_contents) and paired_contents[start_idx].role != "user":
            start_idx += 1

        valid_stream = paired_contents[start_idx:]
        if not valid_stream:
            return []

        # Step 4: Merge consecutive standard turns with the same role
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

            # Only merge if both are of same role AND neither is a function response turn
            if prev.role == turn.role and not prev_is_func_resp and not turn_is_func_resp:
                prev_parts = list(prev.parts or [])
                curr_parts = list(turn.parts or [])
                merged[-1] = types.Content(role=prev.role, parts=prev_parts + curr_parts)
            else:
                merged.append(turn)

        return merged

    async def _call_model_with_cascade(
        self,
        contents: List[types.Content],
        system_instruction: str,
        tools: List[types.Tool],
        models_to_try: Optional[List[str]] = None,
    ) -> Tuple[Any, str]:
        """Tries models in priority order: gemini-3.5-flash-lite -> gemini-3.1-flash-lite -> gemma-4-31b-it."""
        candidates = models_to_try or DEFAULT_CASCADE_MODELS
        last_error = None
        sanitized_contents = self._sanitize_contents(contents)

        for model_name in candidates:
            try:
                is_gemini_3 = "3." in model_name or "flash-lite" in model_name
                # Gemma models do not support function declarations/tools in Gemini API
                model_tools = None if "gemma" in model_name.lower() else tools

                if is_gemini_3:
                    response = await self.client.aio.models.generate_content(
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
                    )
                else:
                    response = await self.client.aio.models.generate_content(
                        model=model_name,
                        contents=sanitized_contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            tools=model_tools,
                            temperature=0.4,
                        ),
                    )
                if response and response.candidates:
                    candidate = response.candidates[0]
                    if candidate.content and candidate.content.parts:
                        return response, model_name
                    finish_reason = getattr(candidate, "finish_reason", "UNKNOWN")
                    logger.warning(
                        f"[AgentRunner] Model '{model_name}' returned empty or missing parts (finish_reason={finish_reason}). Trying fallback..."
                    )
                    last_error = f"Empty parts (finish_reason={finish_reason})"
            except Exception as e:
                logger.warning(f"[AgentRunner] Model '{model_name}' failed: {e}. Trying fallback...")
                last_error = e

        raise RuntimeError(f"All cascade models failed. Last error: {last_error}")

    async def run(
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
    ) -> Tuple[str, int, List[types.Content]]:
        """
        Executes a multi-turn ReAct loop:
        1. Sends context + tools to Gemini / Gemma cascade (hardcoded ThinkingLevel.LOW).
        2. If model requests tool calls, detects loops/stalls and executes them via ToolRegistry.
        3. Appends tool results and loops until model produces final text response.
        4. Returns (final_text, total_tokens_used, updated_history).
        """
        # Store status callback in ctx.extra for subagent delegation
        if status_callback:
            ctx.extra["status_callback"] = status_callback

        # Prepare contents
        contents: List[types.Content] = []
        if chat_history:
            contents.extend(chat_history)

        # Build current user turn
        user_parts: List[types.Part] = []
        if images:
            for img_bytes, mime_type in images:
                user_parts.append(types.Part.from_bytes(data=img_bytes, mime_type=mime_type))
        user_parts.append(types.Part.from_text(text=user_prompt))
        contents.append(types.Content(role="user", parts=user_parts))

        # Get dynamically filtered tools from registry based on caller & context & scopes
        tools = [
            registry.get_tool_definitions(
                ctx=ctx,
                allowed_categories=allowed_categories,
                allowed_subagents=allowed_subagents,
                disabled_categories=disabled_categories,
            )
        ]

        total_tokens = 0
        previous_call_signatures: List[Tuple[str, Tuple[Tuple[str, str], ...]]] = []
        consecutive_stall_count = 0

        for iteration in range(max_iterations):
            try:
                response, used_model = await self._call_model_with_cascade(
                    contents=contents,
                    system_instruction=system_instruction,
                    tools=tools,
                    models_to_try=models,
                )
            except Exception as e:
                logger.error(f"[AgentRunner] ReAct iteration {iteration + 1} failed: {e}")
                return f"⚠️ An error occurred while generating AI response: {str(e)}", total_tokens, (chat_history or [])

            # Accumulate token usage
            usage = getattr(response, "usage_metadata", None)
            if usage:
                iteration_tokens = getattr(usage, "total_token_count", 0) or (
                    getattr(usage, "prompt_token_count", 0) + getattr(usage, "candidates_token_count", 0)
                )
                total_tokens += iteration_tokens

            if (
                not response.candidates
                or not response.candidates[0].content
                or not response.candidates[0].content.parts
            ):
                finish_reason = getattr(response.candidates[0], "finish_reason", "UNKNOWN") if (response and response.candidates) else "NO_CANDIDATES"
                logger.warning(f"[AgentRunner] Model returned empty or filtered response. finish_reason={finish_reason}")
                return f"⚠️ Empty or filtered response received from AI model ({finish_reason}).", total_tokens, (chat_history or [])

            candidate_content = response.candidates[0].content
            contents.append(candidate_content)

            parts = candidate_content.parts or []

            # Check for function calls
            function_calls = [
                part.function_call
                for part in parts
                if getattr(part, "function_call", None) is not None
            ]

            if not function_calls:
                # Pure text response achieved
                final_text = "".join(
                    part.text
                    for part in parts
                    if hasattr(part, "text") and not getattr(part, "thought", False) and getattr(part, "text", None)
                ).strip()

                # Build clean updated conversation history for multi-turn chat persistence
                clean_history = list(chat_history) if chat_history else []
                clean_history.append(types.Content(role="user", parts=user_parts))
                clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=final_text)]))
                clean_history = self._sanitize_contents(clean_history)

                return final_text, total_tokens, clean_history

            # Extract signatures for Loop & Stall Detection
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

            # Execute requested tool calls concurrently via asyncio.gather
            async def _run_single_tool(call: Any) -> Tuple[str, Any, int]:
                tool_name = call.name
                tool_args = dict(call.args) if hasattr(call, "args") and call.args else {}
                logger.info(f"[AgentRunner] Executing tool '{tool_name}' with args: {tool_args}")
                t0 = asyncio.get_event_loop().time()
                tool_result = await registry.execute(tool_name, ctx, **tool_args)
                duration_ms = max(1, int((asyncio.get_event_loop().time() - t0) * 1000))
                return tool_name, tool_result, duration_ms

            tasks = [_run_single_tool(call) for call in function_calls]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            tool_response_parts: List[types.Part] = []
            for i, res in enumerate(results):
                call = function_calls[i]
                tool_args = dict(call.args) if hasattr(call, "args") and call.args else {}
                args_summary = ", ".join(f"{k}={v!r}" for k, v in list(tool_args.items())[:2])

                if isinstance(res, Exception):
                    logger.error(f"[AgentRunner] Tool '{call.name}' threw unhandled exception: {res}")
                    tool_name = call.name
                    payload = {
                        "error": f"Tool execution failed: {str(res)}",
                        "recovery_hint": "Verify your arguments or use a lookup tool to verify valid IDs.",
                    }
                    duration_ms = 0
                else:
                    tool_name, payload, duration_ms = res

                # If stalled on repeat calls, inject anti-stall guidance
                if consecutive_stall_count >= 2:
                    if isinstance(payload, dict):
                        payload["stall_warning"] = (
                            "Loop detected: Identical tool call was attempted multiple times without making new progress. "
                            "Please adjust your parameters, check server state with lookup tools, or explain the status to the user."
                        )

                # Stream granular step with sub-agent metadata, arguments, and duration
                if status_callback:
                    subagent = registry.get_subagent_info(tool_name)
                    dur_str = f" ({duration_ms}ms)" if duration_ms > 0 else ""
                    event_payload = {
                        "subagent_id": subagent.get("id", "general"),
                        "subagent_name": subagent.get("name", "Agent"),
                        "subagent_emoji": subagent.get("emoji", "🤖"),
                        "subagent_title": subagent.get("title", "Agent"),
                        "tool_name": tool_name,
                        "args_summary": args_summary,
                        "duration_ms": duration_ms,
                        "line": f"`{tool_name}({args_summary})`{dur_str}",
                    }
                    try:
                        await status_callback(event_payload)
                    except Exception:
                        pass

                truncated_payload = _truncate_tool_payload(payload)
                response_dict = truncated_payload if isinstance(truncated_payload, dict) else {"result": truncated_payload}
                tool_response_parts.append(
                    types.Part.from_function_response(
                        name=tool_name,
                        response=response_dict,
                    )
                )

            # Append tool responses as user turn (role="user")
            contents.append(types.Content(role="user", parts=tool_response_parts))

        # Max iterations reached without terminal text
        fallback_msg = "I completed the requested actions, but reached the maximum reasoning steps before finalizing a response."
        clean_history = list(chat_history) if chat_history else []
        clean_history.append(types.Content(role="user", parts=user_parts))
        clean_history.append(types.Content(role="model", parts=[types.Part.from_text(text=fallback_msg)]))
        clean_history = self._sanitize_contents(clean_history)
        return fallback_msg, total_tokens, clean_history
