# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""get_thread_id must not merge two different (session, workflow) pairs."""

from openjiuwen.core.session.checkpointer.base import Checkpointer


class _Session:
    def __init__(self, session_id: str, workflow_id: str):
        self._session_id = session_id
        self._workflow_id = workflow_id

    def session_id(self) -> str:
        return self._session_id

    def workflow_id(self) -> str:
        return self._workflow_id


def test_ids_without_a_colon_keep_the_old_thread_id():
    assert Checkpointer.get_thread_id(_Session("s1", "wf1")) == "s1:wf1"


def test_colon_inside_an_id_is_escaped():
    assert Checkpointer.get_thread_id(_Session("tenant:42", "wf")) == "tenant%3A42:wf"


def test_different_pairs_do_not_share_a_thread_id():
    first = Checkpointer.get_thread_id(_Session("tenant:42", "wf"))
    second = Checkpointer.get_thread_id(_Session("tenant", "42:wf"))

    assert first != second
