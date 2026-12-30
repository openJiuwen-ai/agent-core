# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""has_subscribers 的订阅判定：全局过滤器不算观察者。"""

import pytest

from openjiuwen.core.runner.callback import CircuitBreakerFilter, EventFilter


def test_event_without_callback_has_no_subscribers(framework):
    assert framework.has_subscribers("nobody_listens") is False


def test_global_filter_is_not_a_subscriber(framework):
    framework.add_global_filter(CircuitBreakerFilter(failure_threshold=1, timeout=1.0))

    assert framework.has_subscribers("nobody_listens") is False


def test_event_filter_is_not_a_subscriber(framework):
    framework.add_filter("nobody_listens", EventFilter())

    assert framework.has_subscribers("nobody_listens") is False


def test_callback_makes_event_subscribed(framework):
    framework.add_global_filter(CircuitBreakerFilter(failure_threshold=1, timeout=1.0))

    @framework.on("watched")
    async def watcher():
        return None

    assert framework.has_subscribers("watched") is True


def test_history_flag_keeps_event_subscribed(framework):
    framework.enable_event_history(True)

    assert framework.has_subscribers("nobody_listens") is True
