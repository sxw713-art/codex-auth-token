"""
Wrapper for the compiled auth_core sentinel token generator.
Falls back to empty string if binary not available — requests may still succeed
without sentinel on some flows.
"""
import os
import sys

_generate_fn = None


def _load():
    global _generate_fn
    if _generate_fn is not None:
        return _generate_fn

    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.join(here, "..")
    if root not in sys.path:
        sys.path.insert(0, root)

    try:
        from auth_core import generate_payload
        _generate_fn = generate_payload
        return _generate_fn
    except ImportError:
        pass

    def _noop(*args, **kwargs):
        return ""

    _generate_fn = _noop
    return _generate_fn


def generate_sentinel(
    did: str = "",
    flow: str = "authorize_continue",
    proxy: str = "",
    user_agent: str = "",
    ctx: dict = None,
) -> str:
    fn = _load()
    try:
        return fn(
            did=did,
            flow=flow,
            proxy=proxy,
            user_agent=user_agent,
            impersonate="chrome110",
            ctx=ctx or {},
        ) or ""
    except Exception:
        return ""
