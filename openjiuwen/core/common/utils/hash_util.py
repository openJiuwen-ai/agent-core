# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import hashlib
from typing import Optional


def generate_key(
    api_key: str,
    api_base: str,
    model_provider: str = "openai",
    *,
    verify_ssl: Optional[bool] = None,
    ssl_cert: Optional[str] = None,
) -> str:
    parts = [api_key, api_base, model_provider]
    if verify_ssl is not None:
        parts.append(f"verify_ssl={verify_ssl}")
    if ssl_cert is not None:
        parts.append(f"ssl_cert={ssl_cert}")
    combined = "".join(sorted(parts))
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()
