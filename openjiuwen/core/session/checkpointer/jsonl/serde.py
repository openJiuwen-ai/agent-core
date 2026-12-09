# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Recursive JSON-first encoding with typed leaf fallback for the JSONL checkpointer.

``session.state()`` and ``GraphState`` carry values plain JSON cannot hold
(``InteractiveInput``, ``ToolInterruptionState``, ``PendingNode.exception``,
tuples, ``bytes`` ...). The encoder keeps everything that *is* JSON as readable
JSON and wraps only the offending **leaf** in a tagged object, so one odd field
never turns a whole record into an opaque blob::

    {"__jws_serde__": "pickle_b64", "data": "<base64 of pickle>"}
    {"__jws_serde__": "step_dataclass", "type": "RangeDelta", "fields": {...}}
    {"__jws_serde__": "escaped_dict", "data": {...}}  # business dict that used the marker key

Only *exact* ``dict`` / ``list`` / ``str`` / ``int`` / ``float`` / ``bool`` /
``None`` values are written as JSON. Subclasses (``OrderedDict``, ``IntEnum``,
``str`` enums ...), tuples, sets, non-finite floats, dicts with non-``str`` keys
and any other object round-trip through the pickle leaf, so decoding returns
exactly what was encoded. The JSON text produced by ``json.dumps`` is otherwise
lossy (tuple -> list, ``1`` -> ``"1"`` as key), which is why the checkpointer must
always pass payloads through :func:`to_json_safe` first.

Security: ``pickle_b64`` leaves are unpickled on read. The checkpoint ``root``
must therefore be a trusted, deployer-controlled directory -- the same trust
level as the pickle serializer used by the ``persistence`` backend.
"""

import base64
import dataclasses
import math
import pickle
from typing import Any

from openjiuwen.core.session.checkpointer.step_delta import RangeDelta, StepRecord
from openjiuwen.core.session.vcs.models import MessageDelta, StateDelta

SERDE_MARKER = "__jws_serde__"
SERDE_KIND_PICKLE = "pickle_b64"
SERDE_KIND_DATACLASS = "step_dataclass"
SERDE_KIND_ESCAPED_DICT = "escaped_dict"

_JSON_SCALARS = (type(None), bool, int, str)

# Known increment types written as readable JSON objects (name -> class).
_KNOWN_TYPES: dict[str, type] = {
    "MessageDelta": MessageDelta,
    "RangeDelta": RangeDelta,
    "StateDelta": StateDelta,
    "StepRecord": StepRecord,
}
_KNOWN_BY_CLASS: dict[type, str] = {cls: name for name, cls in _KNOWN_TYPES.items()}


class JsonlSerdeError(RuntimeError):
    """A value could not be encoded to / decoded from the JSON-safe form."""


def _known_fields(obj: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(obj):
        return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    return {name: getattr(obj, name) for name in type(obj).model_fields}


def _pickle_leaf(obj: Any) -> dict:
    try:
        raw = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as exc:
        raise JsonlSerdeError(f"cannot serialize {type(obj).__name__} for checkpoint: {exc}") from exc
    return {SERDE_MARKER: SERDE_KIND_PICKLE, "data": base64.b64encode(raw).decode("ascii")}


def to_json_safe(obj: Any) -> Any:
    """Return a strictly JSON-encodable structure that :func:`from_json_safe` restores exactly."""
    cls = type(obj)
    if cls in _JSON_SCALARS:
        return obj
    if cls is float:
        return obj if math.isfinite(obj) else _pickle_leaf(obj)
    if cls is list:
        return [to_json_safe(item) for item in obj]
    if cls is dict:
        if not all(isinstance(key, str) and key.__class__ is str for key in obj):
            return _pickle_leaf(obj)
        encoded = {key: to_json_safe(value) for key, value in obj.items()}
        if SERDE_MARKER in obj:
            return {SERDE_MARKER: SERDE_KIND_ESCAPED_DICT, "data": encoded}
        return encoded
    known = _KNOWN_BY_CLASS.get(cls)
    if known is not None:
        fields = {name: to_json_safe(value) for name, value in _known_fields(obj).items()}
        return {SERDE_MARKER: SERDE_KIND_DATACLASS, "type": known, "fields": fields}
    return _pickle_leaf(obj)


def from_json_safe(obj: Any) -> Any:
    """Inverse of :func:`to_json_safe`; raises :class:`JsonlSerdeError` on malformed tagged leaves."""
    if isinstance(obj, list):
        return [from_json_safe(item) for item in obj]
    if not isinstance(obj, dict):
        return obj
    if SERDE_MARKER not in obj:
        return {key: from_json_safe(value) for key, value in obj.items()}

    kind = obj.get(SERDE_MARKER)
    try:
        if kind == SERDE_KIND_PICKLE:
            return pickle.loads(base64.b64decode(obj["data"]))
        if kind == SERDE_KIND_ESCAPED_DICT:
            return {key: from_json_safe(value) for key, value in obj["data"].items()}
        if kind == SERDE_KIND_DATACLASS:
            cls = _KNOWN_TYPES[obj["type"]]
            return cls(**{name: from_json_safe(value) for name, value in obj["fields"].items()})
    except Exception as exc:
        raise JsonlSerdeError(f"cannot restore {kind!r} value from checkpoint: {exc}") from exc
    raise JsonlSerdeError(f"unknown serde kind {kind!r}")
