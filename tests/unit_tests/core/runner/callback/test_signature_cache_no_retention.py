# -*- coding: utf-8 -*-
"""Regression: the signature caches must not pin bound-method owners.

``_get_signature`` (framework) and ``_sig_param_info`` (decorator) memoise
``inspect.signature`` results. Keying them on the passed callable pinned every
bound method's ``__self__`` for the lifetime of the cache entry. Rails are
registered and unregistered once per rollout, so each rollout leaked one cache
entry per hook and, through it, the whole agent graph — the cause of the
steady host-RAM growth (and eventual ray OOM) during NL2SQL RL training.

These tests fail if the cache keys regress to holding the bound instance.
"""

from __future__ import annotations

import gc
import inspect
import weakref

import pytest

pytest.importorskip("opentelemetry")

from openjiuwen.core.runner.callback.decorator import _sig_param_info  # noqa: E402
from openjiuwen.core.runner.callback.framework import (  # noqa: E402
    _get_signature,
    _narrow_call,
)


class _Holder:
    def hook(self, ctx, session=None):  # noqa: ANN001, D401
        return ctx, session


def _passthrough_decorator(func):
    """Wrap a method without ``functools.wraps``, hiding its real signature."""

    def wrapper(*args, **kwargs):
        return func(*args, **kwargs)

    return wrapper


class _WrappedMethodHolder:
    @_passthrough_decorator
    def hook(self, ctx, session=None):  # noqa: ANN001, D401
        return ctx, session


def _alive(refs):
    gc.collect()
    return sum(1 for ref in refs if ref() is not None)


def test_narrow_call_does_not_pin_bound_method_owner() -> None:
    refs = []
    for _ in range(32):
        holder = _Holder()
        refs.append(weakref.ref(holder))
        _narrow_call(holder.hook, (object(),), {})
        del holder
    assert _alive(refs) == 0, "bound method owner pinned by _get_signature cache"


def test_sig_param_info_does_not_pin_bound_method_owner() -> None:
    refs = []
    for _ in range(32):
        holder = _Holder()
        refs.append(weakref.ref(holder))
        _sig_param_info(holder.hook)
        del holder
    assert _alive(refs) == 0, "bound method owner pinned by _sig_param_info cache"


def test_bound_method_signature_excludes_self() -> None:
    names, has_var_keyword, has_session = _sig_param_info(_Holder().hook)
    assert names == ("ctx", "session")
    assert has_var_keyword is False
    assert has_session is True


def test_bound_var_positional_method_matches_inspect_signature() -> None:
    """A ``wrapper(*args, **kwargs)`` bound method keeps its ``*args``.

    ``inspect.signature`` does not strip a leading ``VAR_POSITIONAL`` parameter
    from a bound method, so neither may the cache. Otherwise ``_narrow_call``
    sees zero positional parameters and drops the callback's arguments.
    """
    bound = _WrappedMethodHolder().hook
    actual_signature = _get_signature(bound)
    assert actual_signature is not None
    assert actual_signature == inspect.signature(bound)


def test_bound_var_positional_method_keeps_positional_arguments() -> None:
    bound = _WrappedMethodHolder().hook
    args = (object(), "session")
    narrowed_args, narrowed_kwargs = _narrow_call(bound, args, {"session": "session"})
    assert narrowed_args == args
    assert narrowed_kwargs == {"session": "session"}
