"""Shared agentic loop used by the webhook agent, the inbox processor, and chat.

Callers supply the prompt, tool definitions, and an async `dispatch(name, input)`
that executes one tool call; the loop handles the model round-trips, audit
recording, error capture, and tool_result assembly.
"""

import logging
from typing import Any, Awaitable, Callable

from app.ai import llm
from app.handlers import audit

log = logging.getLogger(__name__)

Dispatch = Callable[[str, dict], Awaitable[str]]
# on_action(tool_name, tool_input, result, error) — error is None on success
OnAction = Callable[[str, dict, str, Exception | None], None]


async def run_agent_loop(
    *,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    dispatch: Dispatch,
    model: str,
    max_turns: int,
    max_tokens: int,
    audit_source: str,
    on_action: OnAction | None = None,
    effort: str | None = None,
) -> str:
    """Run the tool-use loop until the model stops calling tools or max_turns.

    Mutates `messages` in place (so callers can keep conversation history) and
    returns the text of the model's final assistant message.
    """
    if tools:
        # cache_control on the last tool caches the whole tool list prefix
        tools = [*tools[:-1], {**tools[-1], "cache_control": {"type": "ephemeral"}}]

    extra: dict[str, Any] = {"output_config": {"effort": effort}} if effort else {}

    final_text = ""
    for turn in range(max_turns):
        response = await llm.get_client().messages.create(
            model=model,
            max_tokens=max_tokens,
            system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
            tools=tools,
            messages=messages,
            # Auto-cache the conversation so far: each later turn reads the previous
            # turns' tool results at the cache rate instead of re-paying full input.
            # Only helps within one run — the 5-min TTL never spans runs.
            cache_control={"type": "ephemeral"},
            **extra,
            **llm.FALLBACK_KWARGS,
        )
        u = getattr(response, "usage", None)
        log.info(
            "%s turn %d: stop_reason=%s usage in=%s cache_read=%s cache_write=%s out=%s",
            audit_source, turn, response.stop_reason,
            getattr(u, "input_tokens", None), getattr(u, "cache_read_input_tokens", None),
            getattr(u, "cache_creation_input_tokens", None), getattr(u, "output_tokens", None),
        )
        llm.log_stop(log, f"{audit_source} turn {turn}", response, max_tokens)

        content = llm.known_blocks(response.content)
        # A refusal before any output has empty content; appending an empty
        # assistant turn would 400 every later request in a stored chat history.
        if not content:
            break
        messages.append({"role": "assistant", "content": content})

        text_parts = [b.text for b in content if b.type == "text"]
        if text_parts:
            final_text = "\n".join(text_parts)

        if response.stop_reason != "tool_use":
            if turn == 0:
                log.info("%s took no tool action. Model said: %s", audit_source, final_text or "(no text)")
            break

        tool_results = []
        for block in content:
            if block.type != "tool_use":
                continue

            log.info("%s tool call: %s %s", audit_source, block.name, block.input)
            error: Exception | None = None
            try:
                result = await dispatch(block.name, block.input)
            except Exception as exc:
                log.exception("Tool %s failed", block.name)
                error = exc
                result = f"Error: {exc}"

            log.info("%s tool result: %.200s", audit_source, result)

            try:
                await audit.record(block.name, block.input, result, source=audit_source)
            except Exception:
                log.exception("Audit logging failed for %s", block.name)

            if on_action is not None:
                on_action(block.name, block.input, result, error)

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": result,
            })

        messages.append({"role": "user", "content": tool_results})

    return final_text
