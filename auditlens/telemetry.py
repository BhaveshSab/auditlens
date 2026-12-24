"""Summarize stored provider usage traces for the review UI.

The summary reads only the usage entries already stored with an investigation.
It never stores prompts, sources, or secrets.
"""


def _token_counts(entry):
    if entry.get("outcome") != "response_received":
        return None
    tokens = entry.get("tokens")
    if not isinstance(tokens, dict):
        return None
    provider = entry.get("provider")
    if provider in {"openai", "deepseek"}:
        incoming = tokens.get("prompt_tokens")
        outgoing = tokens.get("completion_tokens")
    elif provider == "gemini":
        incoming = tokens.get("promptTokenCount")
        total = tokens.get("totalTokenCount")
        outgoing = (
            total - incoming
            if isinstance(incoming, int)
            and isinstance(total, int)
            and not isinstance(incoming, bool)
            and not isinstance(total, bool)
            and total >= incoming
            else None
        )
    else:
        return None
    valid = (
        isinstance(incoming, int)
        and isinstance(outgoing, int)
        and not isinstance(incoming, bool)
        and not isinstance(outgoing, bool)
        and incoming >= 0
        and outgoing >= 0
    )
    return (incoming, outgoing) if valid else None


def _entries(usage):
    return [row for row in (usage or []) if isinstance(row, dict)]


def _cost_sum(entries):
    if not entries:
        return 0.0
    costs = [row.get("cost_usd") for row in entries]
    if any(
        not isinstance(cost, (int, float)) or isinstance(cost, bool)
        for cost in costs
    ):
        return None
    return round(sum(costs), 9)


def _token_sum(entries):
    if not entries:
        return 0, 0
    counts = [_token_counts(row) for row in entries]
    if any(item is None for item in counts):
        return None, None
    return (
        sum(item[0] for item in counts),
        sum(item[1] for item in counts),
    )


def summarize_usage(usage=None, embedding_usage=None, elapsed_seconds=None):
    """Return bounded counts, latency, and cost from stored usage entries.

    Token or cost totals become null when any call lacks recorded usage or
    configured pricing. Unknown usage is never presented as zero cost.
    """
    chat = _entries(usage)
    embedding = _entries(embedding_usage)
    input_tokens, output_tokens = _token_sum(chat)
    chat_cost = _cost_sum(chat)
    embedding_cost = _cost_sum(embedding)
    total_cost = (
        None
        if chat_cost is None or embedding_cost is None
        else round(chat_cost + embedding_cost, 9)
    )
    total_tokens = (
        None
        if input_tokens is None or output_tokens is None
        else input_tokens + output_tokens
    )
    return {
        "elapsed_seconds": round(float(elapsed_seconds), 4)
        if elapsed_seconds is not None
        else None,
        "generation_calls": len(chat),
        "embedding_calls": len(embedding),
        "successful_generation_calls": sum(
            row.get("outcome") == "response_received" for row in chat
        ),
        "failed_generation_calls": sum(
            row.get("outcome") != "response_received" for row in chat
        ),
        "failed_embedding_calls": sum(
            row.get("outcome") != "response_received" for row in embedding
        ),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "chat_cost_usd": chat_cost,
        "embedding_cost_usd": embedding_cost,
        "total_cost_usd": total_cost,
        "cost_complete": total_cost is not None,
    }
