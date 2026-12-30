"""A pre-API compression pass skipped on a held lock (or a transient pause) must not
send a request the model window cannot hold.

Live failure (2026-12-29, Studio Muse Glimmer 1.5, ctx 131,072): a 263K-token Desktop
session was switched to Muse. While the gateway's compaction held the session lock,
the pre-API pass no-oped on lock contention, the ~262K-token request went to the
provider anyway, and llama.cpp rejected it with HTTP 400 ``exceed_context_size_error``
— surfaced to the chat as a generic "The AI service returned an error".

Guard: when a lock/transient no-op left the request unchanged AND it does not fit the
window with its output reserve (and this is not the provider-proven overflow path),
end the turn with the soft, retryable ``compression_deferred`` result — never
``compression_exhausted`` — and make no provider call. A request that still fits the
window keeps today's behaviour (send it uncompressed).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent


LOCK_HOLDER = "pid=4242:tid=1:agent=deadbeef:nonce=abcd1234"

_PREFILL = [
    {"role": "user", "content": "previous question"},
    {"role": "assistant", "content": "previous answer"},
]


@pytest.fixture(autouse=True)
def _no_compression_sleep(monkeypatch):
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0)


def _mock_response(content="done"):
    msg = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None, reasoning=None)
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    resp = SimpleNamespace(choices=[choice], model="test/model")
    resp.usage = None
    return resp


def _make_agent(*, context_length: int, threshold_tokens: int):
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.tool_delay = 0
    agent.save_trajectories = False
    agent.compression_enabled = True
    # Compressor stub: pressure only at the pre-API site (the turn-context preflight
    # stands down via the low turn-context estimate patched in _run_with_noop_pass).
    agent.context_compressor = SimpleNamespace(
        protect_first_n=3,
        protect_last_n=20,
        threshold_tokens=threshold_tokens,
        context_length=context_length,
        last_prompt_tokens=0,
        should_compress=lambda t: t >= threshold_tokens,
        should_defer_preflight_to_real_usage=lambda _t: False,
        get_active_compression_failure_cooldown=lambda: None,
    )
    return agent


def _run_with_noop_pass(agent, *, signal="lock"):
    """Run a turn whose pre-API compression pass no-ops (lock held or transient pause).

    The estimate is patched so the fully-assembled request reads as ~500K tokens —
    above the 131K window in the over-window tests and inside the 1M window in the
    fitting-request control.
    """
    compress_calls = []

    def _noop_compress(messages, _system_message, **_kwargs):
        compress_calls.append(len(messages))
        if signal == "lock":
            agent._compression_skipped_due_to_lock = LOCK_HOLDER
        else:
            agent._compression_blocked_transient = signal
        return messages, "You are helpful."

    with (
        patch("agent.turn_context.estimate_request_tokens_rough", return_value=10),
        patch("agent.model_metadata.estimate_request_tokens_rough", return_value=500_000),
        patch("agent.model_metadata.estimate_messages_tokens_rough", return_value=500_000),
        patch.object(agent, "_compress_context", side_effect=_noop_compress),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello", conversation_history=list(_PREFILL))
    return result, compress_calls


def test_lock_skipped_pass_on_over_window_request_defers_without_calling_provider():
    agent = _make_agent(context_length=131_072, threshold_tokens=98_304)
    agent.client.chat.completions.create.return_value = _mock_response()

    result, compress_calls = _run_with_noop_pass(agent)

    assert compress_calls, "the pre-API compression pass should have run"
    assert agent.client.chat.completions.create.call_count == 0, (
        "an over-window request must not be sent while a concurrent compaction holds the lock"
    )
    assert result.get("compression_deferred") is True
    assert not result.get("compression_exhausted")
    assert result.get("failed") is False
    assert result.get("partial") is True
    assert "already running" in (result.get("final_response") or "")


def test_lock_skipped_pass_on_fitting_request_still_sends_uncompressed():
    """Control: when the request still fits the window, a lock no-op keeps today's
    behaviour — the request goes to the provider as-is."""
    agent = _make_agent(context_length=1_000_000, threshold_tokens=100_000)
    agent.client.chat.completions.create.return_value = _mock_response()

    result, compress_calls = _run_with_noop_pass(agent)

    assert compress_calls
    assert agent.client.chat.completions.create.call_count == 1
    assert result.get("completed") is True
    assert result["final_response"] == "done"
    assert not result.get("compression_deferred")
    assert not result.get("compression_exhausted")


def test_transient_blocked_pass_on_over_window_request_defers_with_paused_message():
    agent = _make_agent(context_length=131_072, threshold_tokens=98_304)
    agent.client.chat.completions.create.return_value = _mock_response()

    result, compress_calls = _run_with_noop_pass(agent, signal="summary_cooldown:30")

    assert compress_calls
    assert agent.client.chat.completions.create.call_count == 0
    assert result.get("compression_deferred") is True
    assert not result.get("compression_exhausted")
    assert "temporarily paused" in (result.get("final_response") or "")


def test_output_reserve_counts_toward_the_window_fit():
    """A request that fits the raw window but not window − max_tokens is still deferred."""
    agent = _make_agent(context_length=120_000, threshold_tokens=90_000)
    agent.max_tokens = 32_768
    # 100K request: below the 120K window, but 100K + 32,768 > 120K.
    agent.client.chat.completions.create.return_value = _mock_response()

    with (
        patch("agent.turn_context.estimate_request_tokens_rough", return_value=10),
        patch("agent.model_metadata.estimate_request_tokens_rough", return_value=100_000),
        patch("agent.model_metadata.estimate_messages_tokens_rough", return_value=100_000),
        patch.object(
            agent,
            "_compress_context",
            side_effect=lambda messages, _sys, **_kw: (
                setattr(agent, "_compression_skipped_due_to_lock", LOCK_HOLDER) or (messages, "You are helpful.")
            ),
        ),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello", conversation_history=list(_PREFILL))

    assert agent.client.chat.completions.create.call_count == 0
    assert result.get("compression_deferred") is True
