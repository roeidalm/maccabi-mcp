"""Hermes gateway privacy boundary for the installed Maccabi adapter.

Install once during plugin registration, before a turn is admitted. Do not change
the live tool/API message list. A protected turn has no durable transcript,
retry body, trajectory, summary, title or memory update. Normal turns retain
Hermes' normal incremental persistence. Authentication remains the adapter's job.
"""

import logging
from contextvars import ContextVar
from functools import wraps
from importlib import import_module
from inspect import iscoroutinefunction, signature
from types import SimpleNamespace

_SCOPE = ContextVar("maccabi_privacy_turn", default=None)
_PATCHES = []
_HEALTH = None
_NAMES = frozenset()
_ABSENT = object()
_FLAG = "_maccabi_private_turn"


def _medical(value):
    return bool(value and _HEALTH and _HEALTH.search(str(value)))


def _tool(name):
    return isinstance(name, str) and (
        name in _NAMES or name.startswith(("maccabi_", "mcp__maccabi__"))
    )


def _sensitive(row):
    if not isinstance(row, dict):
        return False
    if row.get("role") == "user" and _medical(row.get("content")):
        return True
    if _tool(row.get("tool_name")) or _tool(row.get("name")):
        return True
    calls = row.get("tool_calls") or ()
    if isinstance(calls, (list, tuple)):
        for call in calls:
            if not isinstance(call, dict):
                continue
            func = call.get("function") or {}
            if _tool(call.get("name")) or isinstance(func, dict) and _tool(func.get("name")):
                return True
    return False


def _private_event(event):
    return bool(getattr(event, _FLAG, False) or _medical(getattr(event, "text", None)))


def is_private():
    state = _SCOPE.get()
    return bool(state and state.private)


def _protect(state):
    state.private = True
    if state.event is not None:
        try:
            setattr(state.event, _FLAG, True)
        except AttributeError:
            pass
    if state.agent is not None and state.active:
        state.agent._memory_manager = None
        state.agent.skip_background_review = True
        state.agent.compression_enabled = False


def flag_private():
    state = _SCOPE.get()
    if state is not None:
        _protect(state)


def _state(agent=None):
    return getattr(agent, "_maccabi_privacy_guard", None) or _SCOPE.get()


def _guard(agent=None, messages=None, name=None):
    state = _state(agent)
    if state and state.private:
        return True
    private = _tool(name)
    if not private and isinstance(messages, (list, tuple)):
        start = state.history_size if state and state.active else 0
        # A worker can pass only the latest batch, not the full history.
        if start > len(messages):
            start = 0
        private = any(_sensitive(m) for m in messages[start:])
    if private and state:
        _protect(state)
    return private


def _gateway(fn):
    @wraps(fn)
    async def wrapped(self, event, *args, **kwargs):
        outer = _SCOPE.get()
        if outer and outer.event is event:
            return await fn(self, event, *args, **kwargs)
        state = SimpleNamespace(event=event, agent=None, active=False, private=False)
        token = _SCOPE.set(state)
        try:
            if _private_event(event):
                _protect(state)
            return await fn(self, event, *args, **kwargs)
        finally:
            _SCOPE.reset(token)

    return wrapped


def _turn(fn):
    sig = signature(fn)

    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        call = sig.bind(self, *args, **kwargs).arguments
        history = list(call.get("conversation_history") or ())
        parent = _SCOPE.get()
        state = SimpleNamespace(
            event=parent.event if parent else None,
            agent=self,
            active=True,
            private=False,
            history_size=len(history),
        )
        attrs = (
            "_maccabi_privacy_guard",
            "_memory_manager",
            "skip_background_review",
            "compression_enabled",
            "_session_messages",
            "_pending_cli_user_message",
            "_persist_user_message_override",
            "_persist_user_message_idx",
            "_deferred_title_upgrade",
            "_last_content_with_tools",
        )
        old = {k: vars(self).get(k, _ABSENT) for k in attrs}
        token = _SCOPE.set(state)
        self._maccabi_privacy_guard = state
        try:
            if (parent and parent.private) or any(
                _medical(call.get(k))
                for k in ("title_user_message", "persist_user_message", "user_message")
            ):
                _protect(state)
            result = fn(self, *args, **kwargs)
            if isinstance(result, dict) and _guard(self, result.get("messages")):
                # Only final_response is for delivery. No evidence, arguments or
                # reasoning goes back into the cached transcript or a later turn.
                result = dict(result, messages=history, last_reasoning=None, agent_persisted=True)
                result.pop("current_turn_user_idx", None)
                result.pop("persisted_turn", None)
            return result
        finally:
            state.active = False
            if state.private and parent:
                _protect(parent)
            for key in attrs if state.private else ("_maccabi_privacy_guard",):
                if old[key] is _ABSENT:
                    vars(self).pop(key, None)
                else:
                    setattr(self, key, old[key])
            state.agent = None
            _SCOPE.reset(token)

    return wrapped


def _block_if_private(fn):
    """Gate synchronous and async sinks; do not mutate shared message lists."""
    sig = signature(fn)
    name = fn.__name__

    def blocked(args, kwargs):
        call = sig.bind(*args, **kwargs).arguments
        owner = call.get("agent", call.get("self"))
        event = call.get("event")
        if event and _private_event(event):
            flag_private()
            return True
        tool = call.get("tool_name") or call.get("function_name")
        message = call.get("message")
        if _sensitive(message):
            flag_private()
            return True
        return _guard(owner, call.get("messages", call.get("agent_messages")), tool)

    if iscoroutinefunction(fn):

        @wraps(fn)
        async def async_guard(*args, **kwargs):
            if blocked(args, kwargs):
                return None
            return await fn(*args, **kwargs)

        return async_guard

    @wraps(fn)
    def guarded(*args, **kwargs):
        if not blocked(args, kwargs):
            return fn(*args, **kwargs)
        call = sig.bind(*args, **kwargs).arguments
        if name == "_memory_turn_start_and_prefetch":
            return ""
        if name == "maybe_persist_tool_result":
            return call["content"]
        if name == "enforce_turn_budget":
            return call["tool_messages"]
        if name == "sync_rewritten_tool_rows":
            return 0
        if name == "rewrite_transcript":
            return False
        if name == "_apply_output_hooks":
            # Keep Hermes' output transform and its safety checks. The optional
            # post-LLM observers receive neither a transcript nor a lease.
            from agent.turn_finalizer import apply_llm_output_transform

            return apply_llm_output_transform(
                call["agent"],
                call["final_response"],
                turn_id=call["turn_id"],
                platform=call["platform"],
                logger=call["logger"],
            )
        if name == "compress_context":
            return call["messages"], call["system_message"]
        if name == "run_turn_start_compaction":
            from agent.turn_context_compaction import CompactionOutcome

            return CompactionOutcome(
                **{
                    key: call[key]
                    for key in (
                        "messages",
                        "active_system_prompt",
                        "conversation_history",
                        "current_turn_user_idx",
                    )
                }
            )
        return None

    return guarded


def _private_logging(fn):
    @wraps(fn)
    def guarded(self, record):
        if is_private():
            return
        return fn(self, record)

    return guarded


# Explicit patch points for the installed split Hermes runtime. Missing points
# fail installation before tool registration rather than silently weakening it.
_TARGETS = (
    ("agent.turn_facade", "TurnFacadeMixin", _turn, ("run_conversation",)),
    ("gateway.run_inbound", "GatewayInboundMixin", _gateway, ("_handle_message",)),
    ("gateway.run_turn", "GatewayTurnMixin", _gateway, ("_handle_message_with_agent",)),
    (
        "agent.session_persistence",
        "SessionPersistenceMixin",
        _block_if_private,
        ("_flush_messages_to_session_db_unlocked", "_save_trajectory"),
    ),
    (
        "agent.turn_context",
        None,
        _block_if_private,
        (
            "_memory_turn_start_and_prefetch",
            "_maybe_title_session_at_turn_start",
            "start_deferred_title_upgrade",
        ),
    ),
    ("agent.turn_context_compaction", None, _block_if_private, ("run_turn_start_compaction",)),
    ("agent.conversation_compression", None, _block_if_private, ("compress_context",)),
    ("agent.prepared_compaction", None, _block_if_private, ("maybe_prepare",)),
    ("agent.conversation_loop", None, _block_if_private, ("_notify_context_engine_turn_complete",)),
    (
        "agent.turn_finalizer",
        None,
        _block_if_private,
        ("_mirror_turn_to_memory", "_micro_compact_after_turn", "_apply_output_hooks"),
    ),
    ("agent.agent_runtime_helpers", None, _block_if_private, ("dump_api_request_debug",)),
    (
        "agent.tool_executor",
        None,
        _block_if_private,
        (
            "maybe_persist_tool_result",
            "enforce_turn_budget",
            "sync_rewritten_tool_rows",
            "record_tool_batch",
            "note_tool_result",
            "emit_on_tool_start",
            "_emit_terminal_post_tool_call",
        ),
    ),
    (
        "gateway.run_turn_progress",
        "GatewayTurnProgressMixin",
        _block_if_private,
        (
            "progress_callback",
            "combined_tool_start_callback",
            "combined_tool_complete_callback",
            "native_tool_start_callback",
            "native_tool_complete_callback",
        ),
    ),
    (
        "gateway.run_turn_persistence",
        "GatewayTurnPersistenceMixin",
        _block_if_private,
        ("_hmwa_post_turn_hooks", "_hmwa_persist_turn_transcript"),
    ),
    (
        "gateway.session_transcript",
        "SessionTranscriptMixin",
        _block_if_private,
        ("append_to_transcript", "rewrite_transcript"),
    ),
    (
        "gateway.platforms.base",
        "BasePlatformAdapter",
        _block_if_private,
        ("_record_delivery_obligation",),
    ),
    ("logging", "Logger", _private_logging, ("handle",)),
)


def install(health, names):
    global _HEALTH, _NAMES
    if not callable(getattr(health, "search", None)) or not names:
        raise RuntimeError("missing adapter classification")
    _HEALTH, _NAMES = health, frozenset(names)
    if _PATCHES:
        return
    previous = getattr(logging.Logger, "_maccabi_privacy_uninstall", None)
    if previous:
        previous()
    pending = []
    for module, cls, factory, methods in _TARGETS:
        owner = import_module(module)
        if cls:
            owner = getattr(owner, cls)
        for name in methods:
            original = getattr(owner, name)
            pending.append((owner, name, original, factory(original)))
    try:
        for owner, name, original, wrapper in pending:
            setattr(owner, name, wrapper)
            _PATCHES.append((owner, name, original, wrapper))
        logging.Logger._maccabi_privacy_uninstall = staticmethod(uninstall)
    except BaseException:
        uninstall()
        raise


def uninstall():
    while _PATCHES:
        owner, name, original, wrapper = _PATCHES.pop()
        if getattr(owner, name) is wrapper:
            setattr(owner, name, original)
    if getattr(logging.Logger, "_maccabi_privacy_uninstall", None) is uninstall:
        del logging.Logger._maccabi_privacy_uninstall
