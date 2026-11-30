# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for TeamDatabase module"""

import asyncio
import json
import re
import warnings
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import mysql as mysql_dialects
from sqlalchemy.dialects import sqlite as sqlite_dialects
from sqlalchemy.exc import OperationalError, SAWarning

from openjiuwen.agent_teams.context import (
    reset_session_id,
    set_session_id,
)
from openjiuwen.agent_teams.paths import (
    configure_openjiuwen_home,
    reset_openjiuwen_home,
    team_session_worktrees_dir,
)
from openjiuwen.agent_teams.schema.task import NewTaskSpec
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    MemberExecutionUpdateResult,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.database.engine import (
    _create_index_if_absent,
    _drop_column_idempotent,
    _drop_index_if_present,
    _ensure_dynamic_table_indexes,
    _ensure_team_member_options_column,
    _quote_ident,
    _widen_text_columns,
)
from openjiuwen.agent_teams.tools.member_options import (
    build_member_options,
    get_member_options,
    load_member_options,
)
from openjiuwen.agent_teams.tools.models import (
    Team,
    TeamMember,
    TeamSessionSettings,
    _get_message_model,
    _get_message_read_status_model,
    _get_review_vote_model,
    _get_task_dependency_model,
    _get_task_model,
    _sanitize_session_id_for_table,
)
from openjiuwen.core.single_agent import AgentCard


@pytest.fixture
def db_config():
    """Provide in-memory database config for testing"""
    return DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")


@pytest_asyncio.fixture
async def db(db_config):
    """Provide initialized database instance"""
    token = set_session_id("session_id")
    database = TeamDatabase(db_config)
    try:
        await database.initialize()
        yield database
    finally:
        # Close and cleanup database
        await database.close()
        reset_session_id(token)


class TestDatabaseConfig:
    """Test DatabaseConfig class;"""

    @pytest.mark.level0
    def test_database_config_default(self):
        """Test default database configuration"""
        config = DatabaseConfig()
        assert config.db_type == DatabaseType.SQLITE
        assert config.connection_string == ""

    @pytest.mark.level0
    def test_database_config_custom_custom(self):
        """Test custom database configuration"""
        config = DatabaseConfig(
            db_type=DatabaseType.POSTGRESQL,
            connection_string="postgresql://user:pass@localhost/db"
        )
        assert config.db_type == DatabaseType.POSTGRESQL
        assert config.connection_string == "postgresql://user:pass@localhost/db"


class TestDatabaseType:
    """Test DatabaseType class;"""

    @pytest.mark.level0
    def test_database_type_values(self):
        """Test database type enum values"""
        assert DatabaseType.SQLITE == "sqlite"
        assert DatabaseType.POSTGRESQL == "postgresql"
        assert DatabaseType.MYSQL == "mysql"


class TestTeamDatabaseInit:
    """Test TeamDatabase initialization"""

    @pytest.mark.level0
    def test_options_migration_backfills_and_drops_legacy_model_ref_json_column(self):
        """Legacy model_ref_json data is copied into options, then the old column is removed."""
        engine = create_engine("sqlite:///:memory:")
        legacy_model_ref = '{"model_name": "gpt-4", "model_index": 1}'
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_member (
                        member_name TEXT NOT NULL,
                        team_name TEXT NOT NULL,
                        options TEXT,
                        model_ref_json TEXT,
                        PRIMARY KEY (member_name, team_name)
                    )
                    """
                )
                conn.exec_driver_sql(
                    """
                    INSERT INTO team_member (member_name, team_name, options, model_ref_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("member_options", "team_options", None, legacy_model_ref),
                )

                _ensure_team_member_options_column(conn)

                columns = {col["name"] for col in inspect(conn).get_columns("team_member")}
                row = conn.exec_driver_sql(
                    """
                    SELECT options FROM team_member
                    WHERE member_name = ? AND team_name = ?
                    """,
                    ("member_options", "team_options"),
                ).mappings().one()

            assert "model_ref_json" not in columns
            options = load_member_options(row["options"])
            assert options.model_ref is not None
            assert options.model_ref.model_name == "gpt-4"
            assert options.model_ref.model_index == 1
        finally:
            engine.dispose()

    @pytest.mark.level0
    def test_drop_column_idempotent_swallows_not_found_after_concurrent_drop(self):
        """_drop_column_idempotent catches "no such column" errors on all backends.

        Direct unit test for the helper that mirrors
        ``test_add_column_idempotent_swallows_duplicate_column`` for the DROP
        path: pre-create a table with the target column, drop the column
        (simulating the winner of a concurrent race), then call
        ``_drop_column_idempotent``. It must not raise and must not poison
        the surrounding transaction (issue #115 review round 14).
        """
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE idempotent_drop_test (id INTEGER PRIMARY KEY, marker TEXT)"
                )
                # Winner of the race already dropped the column.
                conn.exec_driver_sql("ALTER TABLE idempotent_drop_test DROP COLUMN marker")
                # Loser reaches the DROP after the winner committed; the helper
                # must swallow the "no such column" error.
                _drop_column_idempotent(conn, "idempotent_drop_test", "marker")
                # Surrounding transaction must still be committable (implicit
                # commit at block exit). A follow-up write proves the
                # transaction is alive.
                conn.exec_driver_sql("INSERT INTO idempotent_drop_test (id) VALUES (1)")

            with engine.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT id FROM idempotent_drop_test WHERE id = 1"
                )
                assert rows.fetchone()[0] == 1
        finally:
            engine.dispose()

    @pytest.mark.level0
    def test_ensure_team_member_options_column_skips_migration_when_model_ref_json_already_dropped(self):
        """The migration re-inspects right before the legacy-column SELECT.

        Two concurrent processes both pass the top-of-function
        ``model_ref_json in columns`` check (captured before any ALTER), then
        race the migration. The winner completes SELECT/UPDATE/DROP; the
        loser reaches the SELECT after the winner's DROP committed. Without
        the re-inspect the loser's SELECT crashes with "no such column:
        model_ref_json" (issue #115 review round 14).

        Simulate by dropping ``model_ref_json`` before invoking the
        migration helper: the re-inspect must short-circuit and the helper
        must return without raising. Compare to the bare-SELECT behaviour
        which would crash.
        """
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_member (
                        member_name TEXT NOT NULL,
                        team_name TEXT NOT NULL,
                        options TEXT,
                        model_ref_json TEXT,
                        PRIMARY KEY (member_name, team_name)
                    )
                    """
                )
                # Another process already finished the migration: dropped
                # model_ref_json and backfilled options.
                conn.exec_driver_sql("ALTER TABLE team_member DROP COLUMN model_ref_json")
                # Stale top-of-function inspect still sees model_ref_json
                # (simulated by the helper being called after the column is
                # already gone). The re-inspect must short-circuit.
                _ensure_team_member_options_column(conn)
                columns = {col["name"] for col in inspect(conn).get_columns("team_member")}

            assert "model_ref_json" not in columns
            assert "options" in columns
        finally:
            engine.dispose()

    @pytest.mark.level0
    def test_drop_column_idempotent_mysql_skips_savepoint_and_rechecks(self):
        """On MySQL _drop_column_idempotent does not wrap the ALTER in a
        SAVEPOINT — DDL implicitly commits *whether the DDL succeeds or
        fails*, so the savepoint is destroyed before ``begin_nested`` can
        roll back to it. The helper instead runs the ALTER bare and, when a
        not-found error is swallowed, follows it with an ``inspect``
        re-check that confirms the column is actually gone (the implicit
        commit makes the post-ALTER state the ground truth).

        Mirrors ``test_add_column_idempotent_mysql_skips_savepoint_and_rechecks``
        for the DROP path.
        """
        from unittest.mock import MagicMock, patch

        from sqlalchemy.exc import OperationalError

        from openjiuwen.agent_teams.tools.database import engine as engine_module

        fake_conn = MagicMock()
        fake_conn.dialect.name = "mysql"

        # The ALTER raises a not-found error (the column was dropped by a
        # concurrent process). The helper must swallow this on the MySQL path.
        fake_conn.exec_driver_sql.side_effect = OperationalError(
            "ALTER TABLE t DROP COLUMN c",
            {},
            Exception("Can't DROP 'c'; check that column/key exists"),
        )

        # begin_nested must NOT be called on the MySQL path.
        fake_conn.begin_nested.side_effect = AssertionError(
            "MySQL path must not call begin_nested"
        )

        # inspect(sync_conn).get_columns(table) reports the column is gone,
        # confirming a concurrent process dropped it; the re-check passes
        # and the helper returns without re-raising.
        fake_inspector = MagicMock()
        fake_inspector.get_columns.return_value = [{"name": "other"}]

        with patch.object(engine_module, "inspect", return_value=fake_inspector):
            _drop_column_idempotent(fake_conn, "t", "c")

        fake_conn.begin_nested.assert_not_called()
        fake_conn.exec_driver_sql.assert_called_once()
        fake_inspector.get_columns.assert_called_once_with("t")

    @pytest.mark.level0
    def test_drop_column_idempotent_mysql_reraises_when_column_still_present(self):
        """On MySQL, if the not-found error is swallowed but the ``inspect``
        re-check finds the column still present (an inconsistent state — the
        column should have been dropped by a concurrent process), the helper
        re-raises rather than silently leaving the column in place.
        """
        from unittest.mock import MagicMock, patch

        from sqlalchemy.exc import OperationalError

        from openjiuwen.agent_teams.tools.database import engine as engine_module

        fake_conn = MagicMock()
        fake_conn.dialect.name = "mysql"

        fake_conn.exec_driver_sql.side_effect = OperationalError(
            "ALTER TABLE t DROP COLUMN c",
            {},
            Exception("Can't DROP 'c'; check that column/key exists"),
        )

        # inspect reports the column IS still present — inconsistent with the
        # "Can't DROP" error. The helper must surface this.
        fake_inspector = MagicMock()
        fake_inspector.get_columns.return_value = [{"name": "c"}, {"name": "other"}]

        with patch.object(engine_module, "inspect", return_value=fake_inspector):
            with pytest.raises(OperationalError):
                _drop_column_idempotent(fake_conn, "t", "c")

        fake_conn.begin_nested.assert_not_called()
        fake_inspector.get_columns.assert_called_once_with("t")

    @pytest.mark.level0
    def test_drop_column_idempotent_savepoint_path_reraises_when_column_still_present(self):
        """On the savepoint path (SQLite / PG), if the not-found error is
        swallowed but the ``inspect`` re-check finds the column still present
        (an inconsistent state — the column should have been dropped by a
        concurrent process), the helper re-raises rather than silently
        leaving the column in place.

        Mirrors ``test_add_column_idempotent_savepoint_path_reraises_when_column_still_missing``
        for the DROP path. Drives the savepoint branch with a hand-rolled
        fake connection.
        """
        from unittest.mock import MagicMock, patch

        from sqlalchemy.exc import OperationalError

        from openjiuwen.agent_teams.tools.database import engine as engine_module

        fake_conn = MagicMock()
        fake_conn.dialect.name = "sqlite"

        fake_conn.exec_driver_sql.side_effect = OperationalError(
            "ALTER TABLE t DROP COLUMN c",
            {},
            Exception("no such column: c"),
        )

        class _FakeSavepoint:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False  # propagate to outer except (see _add_column test)

        fake_conn.begin_nested.return_value = _FakeSavepoint()

        # inspect reports the column IS still present — inconsistent with the
        # "no such column" error. The helper must surface this.
        fake_inspector = MagicMock()
        fake_inspector.get_columns.return_value = [{"name": "c"}, {"name": "other"}]

        with patch.object(engine_module, "inspect", return_value=fake_inspector):
            with pytest.raises(OperationalError):
                _drop_column_idempotent(fake_conn, "t", "c")

        fake_conn.begin_nested.assert_called_once()
        fake_inspector.get_columns.assert_called_once_with("t")

    @pytest.mark.level0
    def test_task_migration_adds_reviewer_and_folds_legacy_statuses(self):
        """A pre-F_59 task table gains the reviewer column and legacy execution
        statuses (claimed / started / plan_approved) fold into in_progress."""
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_task_legacy (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assignee TEXT,
                        updated_at BIGINT
                    )
                    """
                )
                rows = [
                    ("t_claimed", "claimed"),
                    ("t_started", "started"),
                    ("t_plan", "plan_approved"),
                    ("t_pending", "pending"),
                    ("t_done", "completed"),
                ]
                for task_id, status in rows:
                    conn.exec_driver_sql(
                        "INSERT INTO team_task_legacy (task_id, team_name, title, content, status) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (task_id, "team", "t", "c", status),
                    )

                _ensure_dynamic_table_indexes(conn, ["team_task_legacy"], {"team_task_legacy"})

                columns = {col["name"] for col in inspect(conn).get_columns("team_task_legacy")}
                statuses = {
                    row["task_id"]: row["status"]
                    for row in conn.exec_driver_sql(
                        "SELECT task_id, status FROM team_task_legacy"
                    ).mappings().all()
                }

            assert "reviewer" in columns
            assert statuses["t_claimed"] == "in_progress"
            assert statuses["t_started"] == "in_progress"
            assert statuses["t_plan"] == "in_progress"
            # Non-legacy statuses are untouched.
            assert statuses["t_pending"] == "pending"
            assert statuses["t_done"] == "completed"
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_task_migration_adds_review_round_columns(self):
        """A pre-F_62 task table gains review_round / max_review_rounds."""
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_task_prevote (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assignee TEXT,
                        reviewer TEXT,
                        updated_at BIGINT
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_task_prevote (task_id, team_name, title, content, status) "
                    "VALUES ('t1', 'team', 't', 'c', 'pending')"
                )

                _ensure_dynamic_table_indexes(conn, ["team_task_prevote"], {"team_task_prevote"})

                columns = {col["name"] for col in inspect(conn).get_columns("team_task_prevote")}
                row = conn.exec_driver_sql(
                    "SELECT review_round, max_review_rounds FROM team_task_prevote"
                ).mappings().one()

            assert "review_round" in columns
            assert "max_review_rounds" in columns
            assert row["review_round"] == 0
            assert row["max_review_rounds"] is None
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_task_migration_adds_note_column_idempotently(self):
        """A pre-F_118 task table gains ``note``; a table that has it is left alone."""
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_task_prenote (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assignee TEXT,
                        reviewer TEXT,
                        review_round INTEGER NOT NULL DEFAULT 0,
                        max_review_rounds INTEGER,
                        updated_at BIGINT
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_task_prenote (task_id, team_name, title, content, status) "
                    "VALUES ('t1', 'team', 't', 'c', 'pending')"
                )

                _ensure_dynamic_table_indexes(conn, ["team_task_prenote"], {"team_task_prenote"})
                _ensure_dynamic_table_indexes(conn, ["team_task_prenote"], {"team_task_prenote"})

                columns = {col["name"] for col in inspect(conn).get_columns("team_task_prenote")}
                row = conn.exec_driver_sql("SELECT note FROM team_task_prenote").mappings().one()

            assert "note" in columns
            assert row["note"] is None
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_task_migration_adds_summary_column_idempotently(self):
        """A pre-F_119 task table (with ``note``) gains ``summary``; reruns are no-ops."""
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_task_presummary (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assignee TEXT,
                        reviewer TEXT,
                        review_round INTEGER NOT NULL DEFAULT 0,
                        max_review_rounds INTEGER,
                        note TEXT,
                        updated_at BIGINT
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_task_presummary (task_id, team_name, title, content, status, note) "
                    "VALUES ('t1', 'team', 't', 'c', 'completed', 'kept')"
                )

                _ensure_dynamic_table_indexes(conn, ["team_task_presummary"], {"team_task_presummary"})
                _ensure_dynamic_table_indexes(conn, ["team_task_presummary"], {"team_task_presummary"})

                columns = {col["name"] for col in inspect(conn).get_columns("team_task_presummary")}
                row = conn.exec_driver_sql("SELECT summary, note FROM team_task_presummary").mappings().one()

            assert "summary" in columns
            assert row["summary"] is None
            assert row["note"] == "kept"
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_task_and_message_long_fields_compile_to_longtext_on_mysql(self):
        """Bare str Fields used to become VARCHAR(255) on MySQL; long bodies must not."""
        from sqlalchemy.dialects.mysql import dialect as mysql_dialect

        from openjiuwen.agent_teams.context import reset_session_id, set_session_id

        token = set_session_id("longtext_compile_session")
        try:
            task_table = _get_task_model().__table__
            message_table = _get_message_model().__table__
            vote_table = _get_review_vote_model().__table__
        finally:
            reset_session_id(token)

        dialect = mysql_dialect()
        for table, columns in (
            (task_table, ("content", "reviewer", "summary", "note", "change_notes")),
            (message_table, ("content", "meta")),
            (vote_table, ("feedback",)),
            (Team.__table__, ("desc", "prompt")),
            (TeamMember.__table__, ("desc", "agent_card", "prompt", "options")),
            (TeamSessionSettings.__table__, ("settings_json",)),
        ):
            for name in columns:
                rendered = str(table.c[name].type.compile(dialect=dialect)).upper()
                assert "LONGTEXT" in rendered, f"{table.name}.{name} -> {rendered}"

    @pytest.mark.level0
    def test_widen_text_columns_mysql_issues_modify_longtext(self):
        """VARCHAR-bounded columns get ALTER ... MODIFY ... LONGTEXT on MySQL."""
        from sqlalchemy import String

        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        columns = {
            "note": {"name": "note", "type": String(255)},
            "content": {"name": "content", "type": String(255)},
            # TEXT / unbounded — already wide; must not MODIFY.
            "summary": {"name": "summary", "type": String()},
        }
        _widen_text_columns(
            sync_conn,
            "team_task_widen01",
            columns,
            (
                ("content", False),
                ("summary", True),
                ("note", True),
            ),
        )
        sqls = [call.args[0] for call in sync_conn.exec_driver_sql.call_args_list]
        assert any(
            s == "ALTER TABLE `team_task_widen01` MODIFY `note` LONGTEXT NULL" for s in sqls
        ), sqls
        assert any(
            s == "ALTER TABLE `team_task_widen01` MODIFY `content` LONGTEXT NOT NULL"
            for s in sqls
        ), sqls
        assert not any("`summary`" in s for s in sqls)
        assert all("MODIFY" in s and "LONGTEXT" in s for s in sqls)

    @pytest.mark.level1
    def test_team_static_long_text_ensure_is_idempotent_on_sqlite(self):
        """Ensure widen is a no-op on SQLite and safe to call twice."""
        from openjiuwen.agent_teams.tools.database.engine import (
            _ensure_team_static_long_text_columns,
        )

        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_info (
                        team_name TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL,
                        leader_member_name TEXT NOT NULL,
                        "desc" TEXT,
                        prompt TEXT,
                        dispatch_mode TEXT NOT NULL DEFAULT 'autonomous',
                        enable_task_verification INTEGER NOT NULL DEFAULT 0,
                        created BIGINT NOT NULL,
                        updated_at BIGINT
                    )
                    """
                )
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_member (
                        member_name TEXT NOT NULL,
                        team_name TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        "desc" TEXT,
                        agent_card TEXT NOT NULL,
                        status TEXT NOT NULL,
                        execution_status TEXT,
                        mode TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'teammate',
                        prompt TEXT,
                        options TEXT,
                        updated_at BIGINT,
                        PRIMARY KEY (member_name, team_name)
                    )
                    """
                )
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_session_settings (
                        session_id TEXT PRIMARY KEY,
                        settings_json TEXT NOT NULL DEFAULT '{}',
                        version INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                _ensure_team_static_long_text_columns(conn)
                _ensure_team_static_long_text_columns(conn)
                long_desc = "x" * 300
                long_card = "y" * 300
                long_settings = "{" + ("a" * 300) + "}"
                conn.exec_driver_sql(
                    "INSERT INTO team_info "
                    "(team_name, display_name, leader_member_name, \"desc\", created) "
                    f"VALUES ('t1', 'Team', 'leader', '{long_desc}', 1)"
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_member "
                    "(member_name, team_name, display_name, agent_card, status, mode) "
                    f"VALUES ('m1', 't1', 'Member', '{long_card}', 'unstarted', 'build_mode')"
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_session_settings (session_id, settings_json, version) "
                    f"VALUES ('s1', '{long_settings}', 1)"
                )
                row = conn.exec_driver_sql(
                    "SELECT \"desc\" FROM team_info WHERE team_name='t1'"
                ).one()
                settings_row = conn.exec_driver_sql(
                    "SELECT settings_json FROM team_session_settings WHERE session_id='s1'"
                ).one()
                assert row[0] == long_desc
                assert settings_row[0] == long_settings
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_review_vote_long_text_ensure_is_idempotent_on_sqlite(self):
        """Review-vote feedback widen is a no-op on SQLite and safe to call twice."""
        table = "team_review_vote_widen01"
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    f"""
                    CREATE TABLE {table} (
                        id INTEGER PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        review_round INTEGER NOT NULL,
                        reviewer TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        feedback TEXT,
                        created_at BIGINT NOT NULL
                    )
                    """
                )
                long_feedback = "f" * 300
                conn.exec_driver_sql(
                    f"INSERT INTO {table} "
                    "(team_name, task_id, review_round, reviewer, decision, feedback, created_at) "
                    f"VALUES ('t1', 'task1', 0, 'r1', 'pass', '{long_feedback}', 1)"
                )
                _ensure_dynamic_table_indexes(conn, [table], {table})
                _ensure_dynamic_table_indexes(conn, [table], {table})
                row = conn.exec_driver_sql(
                    f"SELECT feedback FROM {table} WHERE task_id='task1'"
                ).one()
                assert row[0] == long_feedback
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_task_migration_adds_subtask_columns_idempotently(self):
        """A pre-F_128 task table gains ``parent_task_id`` / ``created_by``; old rows read as top-level."""
        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_task_presubtask (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assignee TEXT,
                        reviewer TEXT,
                        review_round INTEGER NOT NULL DEFAULT 0,
                        max_review_rounds INTEGER,
                        summary TEXT,
                        note TEXT,
                        updated_at BIGINT
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_task_presubtask (task_id, team_name, title, content, status) "
                    "VALUES ('t1', 'team', 't', 'c', 'pending')"
                )

                _ensure_dynamic_table_indexes(conn, ["team_task_presubtask"], {"team_task_presubtask"})
                _ensure_dynamic_table_indexes(conn, ["team_task_presubtask"], {"team_task_presubtask"})

                columns = {col["name"] for col in inspect(conn).get_columns("team_task_presubtask")}
                row = (
                    conn.exec_driver_sql(
                        "SELECT parent_task_id, created_by, resume_pending, revision, observed_revision, "
                        "parent_revision, change_notes FROM team_task_presubtask"
                    )
                    .mappings()
                    .one()
                )

            assert {"parent_task_id", "created_by", "resume_pending"} <= columns
            # F_129: task versioning columns, zero for old rows ("unedited, seen").
            assert {"revision", "observed_revision", "parent_revision", "change_notes"} <= columns
            versions = (row["revision"], row["observed_revision"], row["parent_revision"], row["change_notes"])
            assert versions == (0, 0, 0, None)
            assert row["parent_task_id"] is None
            assert row["created_by"] is None
            assert not row["resume_pending"]
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_team_info_migration_adds_capability_columns(self):
        """A pre-F_62 team_info table gains dispatch_mode / enable_task_verification."""
        from openjiuwen.agent_teams.tools.database.engine import _ensure_team_info_capability_columns

        engine = create_engine("sqlite:///:memory:")
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    """
                    CREATE TABLE team_info (
                        team_name TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL,
                        leader_member_name TEXT NOT NULL,
                        created BIGINT NOT NULL
                    )
                    """
                )
                conn.exec_driver_sql(
                    "INSERT INTO team_info (team_name, display_name, leader_member_name, created) "
                    "VALUES ('legacy', 'Legacy', 'leader', 1)"
                )

                _ensure_team_info_capability_columns(conn)

                columns = {col["name"] for col in inspect(conn).get_columns("team_info")}
                row = conn.exec_driver_sql(
                    "SELECT dispatch_mode, enable_task_verification FROM team_info"
                ).mappings().one()

            assert "dispatch_mode" in columns
            assert "enable_task_verification" in columns
            assert row["dispatch_mode"] == "autonomous"
            assert not row["enable_task_verification"]
        finally:
            engine.dispose()

    @pytest.mark.level1
    def test_message_migration_adds_meta_column(self):
        """A pre-F_63 message table gains the meta column; legacy rows read NULL.

        NULL meta is exactly "an ordinary message" to the delivery path, so a
        legacy row keeps rendering its own content — the pre-F_63 behavior.
        """
        from openjiuwen.agent_teams.tools.database.engine import _ensure_message_meta_column

        session_id = "premeta"
        table_name = f"team_message_{_sanitize_session_id_for_table(session_id)}"
        engine = create_engine("sqlite:///:memory:")
        token = set_session_id(session_id)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    f"""
                    CREATE TABLE {table_name} (
                        message_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        from_member_name TEXT NOT NULL,
                        to_member_name TEXT,
                        content TEXT NOT NULL,
                        timestamp BIGINT NOT NULL,
                        broadcast BOOLEAN NOT NULL,
                        protocol TEXT NOT NULL DEFAULT 'plain',
                        is_read BOOLEAN
                    )
                    """
                )
                conn.exec_driver_sql(
                    f"INSERT INTO {table_name} "
                    "(message_id, team_name, from_member_name, content, timestamp, broadcast) "
                    "VALUES ('m1', 'team', 'leader', 'hello', 1, 0)"
                )

                _ensure_message_meta_column(conn)

                columns = {col["name"] for col in inspect(conn).get_columns(table_name)}
                row = conn.exec_driver_sql(
                    f"SELECT content, meta FROM {table_name}"
                ).mappings().one()

            assert "meta" in columns
            assert row["meta"] is None
            assert row["content"] == "hello"
        finally:
            reset_session_id(token)
            engine.dispose()

    @pytest.mark.level0
    def test_quote_ident_uses_mysql_backticks(self):
        """MySQL dialect quotes identifiers with backticks, not double quotes."""
        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        assert _quote_ident(sync_conn, "team_task_mysql01") == "`team_task_mysql01`"

    @pytest.mark.level0
    def test_drop_index_if_present_uses_on_table_for_mariadb(self):
        """MariaDB shares MySQL's DROP INDEX ... ON table form (not IF EXISTS)."""
        try:
            from sqlalchemy.dialects import mariadb as mariadb_dialects
        except ImportError:
            pytest.skip("sqlalchemy.dialects.mariadb unavailable")

        table = "team_task_maria01"
        index_name = f"ix_{table}_team_name"
        sync_conn = MagicMock()
        sync_conn.dialect = mariadb_dialects.dialect()
        assert _drop_index_if_present(sync_conn, table, index_name, {index_name})
        sqls = [call.args[0] for call in sync_conn.exec_driver_sql.call_args_list]
        assert sqls == [f"DROP INDEX `{index_name}` ON `{table}`"]
        assert all("IF EXISTS" not in s for s in sqls)

    @pytest.mark.level0
    def test_drop_index_if_present_treats_mysql_1091_as_success(self):
        """A peer that already dropped the index (errno 1091) does not fail the bind."""
        table = "team_task_mysql01"
        index_name = f"ix_{table}_team_name"
        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        sync_conn.exec_driver_sql.side_effect = OperationalError(
            "DROP INDEX",
            {},
            Exception(1091, "Can't DROP 'ix'; check that column/key exists"),
        )

        assert _drop_index_if_present(sync_conn, table, index_name, {index_name})

        sql = sync_conn.exec_driver_sql.call_args.args[0]
        assert sql == f"DROP INDEX `{index_name}` ON `{table}`"
        assert "IF EXISTS" not in sql

    @pytest.mark.level0
    def test_drop_index_if_present_retains_mysql_1553_for_fk(self):
        """InnoDB errno 1553 keeps the index; bind succeeds and reports not dropped."""
        table = "team_task_mysql01"
        index_name = f"ix_{table}_team_name"
        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        sync_conn.exec_driver_sql.side_effect = OperationalError(
            "DROP INDEX",
            {},
            Exception(
                1553,
                "Cannot drop index 'ix_team_task_mysql01_team_name': "
                "needed in a foreign key constraint",
            ),
        )

        assert _drop_index_if_present(sync_conn, table, index_name, {index_name}) is False

        sql = sync_conn.exec_driver_sql.call_args.args[0]
        assert sql == f"DROP INDEX `{index_name}` ON `{table}`"

    @pytest.mark.level0
    def test_drop_index_if_present_retains_mysql_fk_text_without_errno(self):
        """Without errno, FK-needed DROP text retains the index (returns False)."""
        table = "team_task_mysql01"
        index_name = f"ix_{table}_team_name"
        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        sync_conn.exec_driver_sql.side_effect = OperationalError(
            "DROP INDEX",
            {},
            Exception(
                "Cannot drop index 'ix': needed in a foreign key constraint"
            ),
        )

        assert _drop_index_if_present(sync_conn, table, index_name, {index_name}) is False

    @pytest.mark.level0
    def test_create_index_if_absent_treats_mysql_1061_as_success(self):
        """A peer that already created the index (errno 1061) does not fail the bind."""
        table = "team_task_mysql01"
        index_name = f"ix_{table}_assignee_status"
        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        sync_conn.exec_driver_sql.side_effect = OperationalError(
            "CREATE INDEX",
            {},
            Exception(1061, "Duplicate key name 'ix_team_task_mysql01_assignee_status'"),
        )

        assert _create_index_if_absent(
            sync_conn, table, index_name, "assignee, status", set()
        )

        sql = sync_conn.exec_driver_sql.call_args.args[0]
        assert sql == f"CREATE INDEX `{index_name}` ON `{table}` (assignee, status)"
        assert "IF NOT EXISTS" not in sql

    @pytest.mark.level0
    @pytest.mark.parametrize("errno", [1050, 1146, 1062])
    def test_mysql_index_ddl_reraises_unrelated_errno(self, errno):
        """Table-exists, unknown-table, and duplicate-row errors stay fatal."""
        table = "team_task_mysql01"
        index_name = f"ix_{table}_team_name"
        messages = {
            1050: "Table 'team_task_mysql01' already exists",
            1146: "Table 'team_task_mysql01' doesn't exist",
            1062: "Duplicate entry '1' for key 'PRIMARY'",
        }

        drop_conn = MagicMock()
        drop_conn.dialect = mysql_dialects.dialect()
        drop_conn.exec_driver_sql.side_effect = OperationalError(
            "DROP INDEX", {}, Exception(errno, messages[errno])
        )
        with pytest.raises(OperationalError):
            _drop_index_if_present(drop_conn, table, index_name, {index_name})

        create_conn = MagicMock()
        create_conn.dialect = mysql_dialects.dialect()
        create_conn.exec_driver_sql.side_effect = OperationalError(
            "CREATE INDEX", {}, Exception(errno, messages[errno])
        )
        with pytest.raises(OperationalError):
            _create_index_if_absent(create_conn, table, index_name, "team_name", set())

    @pytest.mark.level0
    def test_mysql_index_text_fallback_when_errno_missing(self):
        """Without an errno, only the matching server phrase is treated as success."""
        table = "team_task_mysql01"
        index_name = f"ix_{table}_team_name"

        drop_ok = MagicMock()
        drop_ok.dialect = mysql_dialects.dialect()
        drop_ok.exec_driver_sql.side_effect = OperationalError(
            "DROP INDEX",
            {},
            Exception("Can't DROP 'ix'; check that it exists"),
        )
        assert _drop_index_if_present(drop_ok, table, index_name, {index_name})

        create_ok = MagicMock()
        create_ok.dialect = mysql_dialects.dialect()
        create_ok.exec_driver_sql.side_effect = OperationalError(
            "CREATE INDEX",
            {},
            Exception("Duplicate key name 'ix_team_task_mysql01_team_name'"),
        )
        assert _create_index_if_absent(create_ok, table, index_name, "team_name", set())

        drop_bad = MagicMock()
        drop_bad.dialect = mysql_dialects.dialect()
        drop_bad.exec_driver_sql.side_effect = OperationalError(
            "DROP INDEX", {}, Exception("disk I/O error")
        )
        with pytest.raises(OperationalError):
            _drop_index_if_present(drop_bad, table, index_name, {index_name})

        create_bad = MagicMock()
        create_bad.dialect = mysql_dialects.dialect()
        create_bad.exec_driver_sql.side_effect = OperationalError(
            "CREATE INDEX", {}, Exception("disk I/O error")
        )
        with pytest.raises(OperationalError):
            _create_index_if_absent(create_bad, table, index_name, "team_name", set())

    @pytest.mark.level0
    def test_create_index_if_absent_uses_if_not_exists_off_mysql(self):
        """SQLite / PostgreSQL keep statement-level IF NOT EXISTS."""
        table = "team_task_sqlite01"
        index_name = f"ix_{table}_assignee_status"
        sync_conn = MagicMock()
        sync_conn.dialect = sqlite_dialects.dialect()

        assert _create_index_if_absent(
            sync_conn, table, index_name, "assignee, status", set()
        )

        sql = sync_conn.exec_driver_sql.call_args.args[0]
        assert "IF NOT EXISTS" in sql
        assert f'"{index_name}"' in sql
        assert f'"{table}"' in sql

    @pytest.mark.level0
    def test_dynamic_index_migration_mysql_sql_uses_backticks_without_if_exists(self):
        """MySQL index DDL uses backticks + ``ON table``, never ``IF [NOT] EXISTS``."""
        table = "team_task_mysql01"
        team_name_index = f"ix_{table}_team_name"
        assignee_index = f"ix_{table}_assignee"
        updated_at_index = f"ix_{table}_updated_at"
        assignee_status_index = f"ix_{table}_assignee_status"

        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()
        update_result = MagicMock()
        update_result.rowcount = 0
        sync_conn.exec_driver_sql.return_value = update_result

        mock_inspector = MagicMock()
        mock_inspector.get_indexes.return_value = [
            {"name": team_name_index},
            {"name": assignee_index},
            {"name": updated_at_index},
        ]
        # Full current column set so only index + unconditional status UPDATE run.
        mock_inspector.get_columns.return_value = [
            {"name": name}
            for name in (
                "task_id",
                "team_name",
                "title",
                "content",
                "status",
                "assignee",
                "updated_at",
                "reviewer",
                "review_round",
                "max_review_rounds",
                "note",
                "summary",
                "parent_task_id",
                "created_by",
                "resume_pending",
                "revision",
                "observed_revision",
                "parent_revision",
                "change_notes",
            )
        ]

        with patch(
            "openjiuwen.agent_teams.tools.database.engine.inspect",
            return_value=mock_inspector,
        ):
            _ensure_dynamic_table_indexes(sync_conn, [table], {table})

        sqls = [call.args[0] for call in sync_conn.exec_driver_sql.call_args_list]
        assert sqls, "expected migration to issue SQL"

        drop_sqls = [s for s in sqls if s.startswith("DROP INDEX")]
        create_sqls = [s for s in sqls if s.startswith("CREATE INDEX")]
        update_sqls = [s for s in sqls if s.startswith("UPDATE")]

        assert drop_sqls
        for sql in drop_sqls:
            assert f"`{team_name_index}`" in sql or f"`{assignee_index}`" in sql or f"`{updated_at_index}`" in sql
            assert f" ON `{table}`" in sql
            assert "IF EXISTS" not in sql
            assert '"' not in sql

        assert any(assignee_status_index in s for s in create_sqls)
        for sql in create_sqls:
            assert f"`{assignee_status_index}`" in sql
            assert f" ON `{table}`" in sql
            assert "IF NOT EXISTS" not in sql
            assert '"' not in sql

        assert update_sqls
        assert all(f"UPDATE `{table}`" in s for s in update_sqls)
        assert all("IF EXISTS" not in s and "IF NOT EXISTS" not in s for s in sqls if "INDEX" in s)

    @pytest.mark.level0
    def test_dynamic_index_migration_mysql_message_indexes(self):
        """Message-table MySQL rebuild drops legacy indexes with ON table + backticks."""
        table = "team_message_mysql01"
        legacy = (
            f"ix_{table}_to_member_name",
            f"ix_{table}_timestamp",
            f"ix_{table}_broadcast",
            f"ix_{table}_is_read",
        )
        inbox_index = f"ix_{table}_inbox"
        bcast_index = f"ix_{table}_bcast_ts"

        sync_conn = MagicMock()
        sync_conn.dialect = mysql_dialects.dialect()

        mock_inspector = MagicMock()
        mock_inspector.get_indexes.return_value = [{"name": name} for name in legacy]

        with patch(
            "openjiuwen.agent_teams.tools.database.engine.inspect",
            return_value=mock_inspector,
        ):
            _ensure_dynamic_table_indexes(sync_conn, [table], {table})

        sqls = [call.args[0] for call in sync_conn.exec_driver_sql.call_args_list]
        for name in legacy:
            assert any(f"DROP INDEX `{name}` ON `{table}`" == s for s in sqls), sqls
        assert any(f"CREATE INDEX `{inbox_index}` ON `{table}`" in s for s in sqls), sqls
        assert any(f"CREATE INDEX `{bcast_index}` ON `{table}`" in s for s in sqls), sqls
        assert not any(re.search(r"IF\s+(NOT\s+)?EXISTS", s, re.I) for s in sqls)

    @pytest.mark.level0
    def test_existing_before_create_task_migration_runs_update_and_indexes(self):
        """Tables listed in ``existing_before_create`` finish status UPDATE + index rebuild."""
        engine = create_engine("sqlite:///:memory:")
        table = "team_task_exist01"
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    f"""
                    CREATE TABLE {table} (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assignee TEXT,
                        updated_at BIGINT
                    )
                    """
                )
                for col in ("team_name", "status", "assignee", "updated_at"):
                    conn.exec_driver_sql(f"CREATE INDEX ix_{table}_{col} ON {table} ({col})")
                conn.exec_driver_sql(
                    f"INSERT INTO {table} (task_id, team_name, title, content, status, assignee) "
                    "VALUES ('t1', 'team', 't', 'c', 'claimed', 'm1')"
                )

                # In existing_before_create → migration must run (not skip).
                _ensure_dynamic_table_indexes(conn, [table], {table})

                columns = {col["name"] for col in inspect(conn).get_columns(table)}
                status = conn.exec_driver_sql(
                    f"SELECT status FROM {table} WHERE task_id = 't1'"
                ).scalar_one()
                index_names = {idx["name"] for idx in inspect(conn).get_indexes(table)}

            assert status == "in_progress"
            assert "reviewer" in columns
            assert f"ix_{table}_assignee_status" in index_names
            assert f"ix_{table}_team_name" not in index_names
            assert f"ix_{table}_assignee" not in index_names
            assert f"ix_{table}_updated_at" not in index_names
        finally:
            engine.dispose()

    @pytest.mark.level0
    def test_not_in_existing_before_create_skips_migration(self):
        """Fresh tables (absent from ``existing_before_create``) are left untouched."""
        engine = create_engine("sqlite:///:memory:")
        table = "team_task_fresh01"
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    f"""
                    CREATE TABLE {table} (
                        task_id TEXT PRIMARY KEY,
                        team_name TEXT NOT NULL,
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL
                    )
                    """
                )
                conn.exec_driver_sql(
                    f"INSERT INTO {table} (task_id, team_name, title, content, status) "
                    "VALUES ('t1', 'team', 't', 'c', 'claimed')"
                )
                conn.exec_driver_sql(f"CREATE INDEX ix_{table}_team_name ON {table} (team_name)")

                _ensure_dynamic_table_indexes(conn, [table], set())

                status = conn.exec_driver_sql(
                    f"SELECT status FROM {table} WHERE task_id = 't1'"
                ).scalar_one()
                columns = {col["name"] for col in inspect(conn).get_columns(table)}
                index_names = {idx["name"] for idx in inspect(conn).get_indexes(table)}

            # Skipped: legacy status and missing columns stay as-is.
            assert status == "claimed"
            assert "reviewer" not in columns
            assert f"ix_{table}_team_name" in index_names
        finally:
            engine.dispose()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_database_initialize_creates_tables(self, db_config):
        """Test that initialize creates all necessary tables"""
        database = TeamDatabase(db_config)
        try:
            assert not database._initialized
            assert database.engine is None

            await database.initialize()

            assert database._initialized
            assert database.engine is not None
            assert database.session_local is not None
        finally:
            await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_database_initialize_idempotent(self, db_config):
        """Test that calling initialize multiple times only initializes once"""
        database = TeamDatabase(db_config)
        try:
            # Initialize
            await database.initialize()
            first_engine = database.engine
            first_session_local = database.session_local
            assert first_engine is not None
            assert first_session_local is not None

            # Call again - should return early and not reinitialize
            await database.initialize()

            # Verify engine and session_local were not recreated
            assert database.engine is first_engine
            assert database.session_local is first_session_local
        finally:
            await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_unsupported_database_type_raises(self):
        """Test that unsupported database types raise NotImplementedError"""
        config = DatabaseConfig(
            db_type="unsupported_db",
            connection_string=":memory:"
        )
        database = TeamDatabase(config)
        try:
            with pytest.raises(NotImplementedError) as exc_info:
                await database.initialize()
            assert "not yet implemented" in str(exc_info.value)
        finally:
            if database.engine:
                await database.close()

    @pytest.mark.asyncio
    async def test_postgresql_initialize_uses_asyncpg_engine(self, monkeypatch):
        """Test PostgreSQL initialization uses asyncpg DSN and pool settings."""
        captured: dict = {}

        class _FakeConn:
            async def run_sync(self, _fn, *args, **kwargs):
                return None

        class _FakeBeginCtx:
            async def __aenter__(self):
                return _FakeConn()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _FakeEngine:
            def begin(self):
                return _FakeBeginCtx()

            async def dispose(self):
                return None

        def _fake_create_async_engine(url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            return _FakeEngine()

        async def _fake_create_cur_session_tables(self):
            return None

        monkeypatch.setattr(
            "openjiuwen.agent_teams.tools.database.engine.create_async_engine",
            _fake_create_async_engine,
        )
        monkeypatch.setattr(
            TeamDatabase,
            "create_cur_session_tables",
            _fake_create_cur_session_tables,
        )

        config = DatabaseConfig(
            db_type=DatabaseType.POSTGRESQL,
            connection_string="postgresql://user:pass@localhost:5432/team_db",
        )
        database = TeamDatabase(config)
        try:
            await database.initialize()
            assert database._initialized is True
            assert captured["url"] == "postgresql+asyncpg://user:pass@localhost:5432/team_db"
            assert captured["kwargs"]["pool_size"] == 10
            assert captured["kwargs"]["max_overflow"] == 20
            assert captured["kwargs"]["pool_pre_ping"] is True
            assert captured["kwargs"]["pool_recycle"] == 1800
        finally:
            await database.close()


class TestTeamOperations:
    """Test team CRUD operations"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_team_success(self, db):
        """Test successful team creation"""
        success = await db.team.create_team(
            team_name="team1",
            display_name="Test Team",
            leader_member_name="leader1",
            desc="Test description",
            prompt="Test prompt"
        )
        assert success is True

        team = await db.team.get_team("team1")
        assert team is not None
        assert team.team_name == "team1"
        assert team.display_name == "Test Team"
        assert team.leader_member_name == "leader1"
        assert team.desc == "Test description"
        assert team.prompt == "Test prompt"
        assert isinstance(team.created, int)

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_team_minimal(self, db):
        """Test team creation with minimal parameters"""
        result = await db.team.create_team(
            team_name="team2",
            display_name="Minimal Team",
            leader_member_name="leader2"
        )
        assert result is True

        team = await db.team.get_team("team2")
        assert team is not None
        assert team.team_name == "team2"
        assert team.display_name == "Minimal Team"
        assert team.leader_member_name == "leader2"
        assert team.desc is None
        assert team.prompt is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_team_duplicate_fails(self, db):
        """Test that creating duplicate team fails"""
        await db.team.create_team(
            team_name="team3",
            display_name="Team 3",
            leader_member_name="leader3"
        )

        success = await db.team.create_team(
            team_name="team3",
            display_name="Duplicate Team",
            leader_member_name="leader3"
        )
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_get_team_not_found(self, db):
        """Test getting non-existent team returns None"""
        team = await db.team.get_team("nonexistent")
        assert team is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_delete_team_success(self, db):
        """Test successful team deletion"""
        await db.team.create_team(
            team_name="team4",
            display_name="Team 4",
            leader_member_name="leader4"
        )

        success = await db.team.delete_team("team4")
        assert success is True

        team = await db.team.get_team("team4")
        assert team is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_delete_team_not_found(self, db):
        """Test deleting non-existent team returns False"""
        success = await db.team.delete_team("nonexistent")
        assert success is False


class TestMemberOperations:
    """Test member CRUD operations"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_member_success(self, db):
        """Test successful member creation"""
        await db.team.create_team(
            team_name="team5",
            display_name="Team 5",
            leader_member_name="leader5"
        )

        agent_card = AgentCard(name="CodeReviewAgent").model_dump_json()
        success = await db.member.create_member(
            member_name="member1",
            team_name="team5",
            display_name="Member One",
            agent_card=agent_card,
            status="ready",
            desc="Code reviewer",
            execution_status="idle",
            prompt="Review code",
        )
        assert success is True

        member = await db.member.get_member("member1", "team5")
        assert member is not None
        assert member.member_name == "member1"
        assert member.team_name == "team5"
        assert member.display_name == "Member One"
        assert member.agent_card == agent_card
        assert member.status == "ready"
        assert member.desc == "Code reviewer"
        assert member.execution_status == "idle"
        assert member.prompt == "Review code"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_member_stores_model_ref_in_options(self, db):
        """Member model refs are stored in options."""
        await db.team.create_team(
            team_name="team_member_options",
            display_name="Team Member Options",
            leader_member_name="leader_options",
        )

        success = await db.member.create_member(
            member_name="member_options",
            team_name="team_member_options",
            display_name="Member Options",
            agent_card=AgentCard(name="OptionAgent").model_dump_json(),
            status="ready",
            options=build_member_options(
                model_ref={"model_name": "gpt-4", "model_index": 2},
                worktree_isolation="worktree",
            ),
        )

        assert success is True
        member = await db.member.get_member("member_options", "team_member_options")
        assert member is not None
        options = get_member_options(member)
        assert options.model_ref is not None
        assert options.model_ref.model_name == "gpt-4"
        assert options.model_ref.model_index == 2
        assert options.worktree is not None
        assert options.worktree.isolation == "worktree"
        assert options.worktree.path is None

        updated = await db.member.update_member_worktree(
            "member_options",
            "team_member_options",
            isolation="worktree",
            worktree_path="/tmp/member-options-worktree",
        )

        assert updated is True
        member = await db.member.get_member("member_options", "team_member_options")
        assert member is not None
        options = get_member_options(member)
        assert options.model_ref is not None
        assert options.model_ref.model_name == "gpt-4"
        assert options.worktree is not None
        assert options.worktree.isolation == "worktree"
        assert options.worktree.path == "/tmp/member-options-worktree"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_member_duplicate_fails(self, db):
        """Test that creating duplicate member fails"""
        await db.team.create_team(
            team_name="team_dup_member",
            display_name="Team Dup Member",
            leader_member_name="leader_dup"
        )
        agent_card = AgentCard(name="TestAgent").model_dump_json()
        await db.member.create_member(
            member_name="member_dup",
            team_name="team_dup_member",
            display_name="Member Dup",
            agent_card=agent_card,
            status="ready"
        )

        success = await db.member.create_member(
            member_name="member_dup",
            team_name="team_dup_member",
            display_name="Duplicate Member",
            agent_card=agent_card,
            status="busy"
        )
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_get_member_not_found(self, db):
        """Test getting non-existent member returns None"""
        member = await db.member.get_member("nonexistentmember", "team5")
        assert member is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_member_exists(self, db):
        """member_exists returns True only for a present member row."""
        await db.team.create_team(
            team_name="team_exists",
            display_name="Team Exists",
            leader_member_name="leader_e",
        )
        agent_card = AgentCard(name="ExistAgent").model_dump_json()
        await db.member.create_member(
            member_name="present",
            team_name="team_exists",
            display_name="Present",
            agent_card=agent_card,
            status="ready",
        )

        assert await db.member.member_exists("present", "team_exists") is True
        assert await db.member.member_exists("absent", "team_exists") is False
        assert await db.member.member_exists("present", "other_team") is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_member_status(self, db):
        """Test updating member status"""
        await db.team.create_team(
            team_name="team6",
            display_name="Team 6",
            leader_member_name="leader6"
        )
        agent_card = AgentCard(name="TestAgent").model_dump_json()
        await db.member.create_member(
            member_name="member3",
            team_name="team6",
            display_name="Member Three",
            agent_card=agent_card,
            status="ready"
        )

        success = await db.member.update_member_status("member3", "team6", "busy")
        assert success is True

        member = await db.member.get_member("member3", "team6")
        assert member.status == "busy"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_member_status_not_found(self, db):
        """Test updating status for non-existent member returns False"""
        success = await db.member.update_member_status("nonexistentmember", "team6", "busy")
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_member_execution_status(self, db):
        """Test updating member execution status"""
        await db.team.create_team(
            team_name="team7",
            display_name="Team 7",
            leader_member_name="leader7"
        )
        agent_card = AgentCard(name="TestAgent").model_dump_json()
        await db.member.create_member(
            member_name="member4",
            team_name="team7",
            display_name="Member Four",
            agent_card=agent_card,
            status="ready",
            execution_status="idle"
        )

        result = await db.member.update_member_execution_status("member4", "team7", "starting")
        assert result is MemberExecutionUpdateResult.UPDATED

        member = await db.member.get_member("member4", "team7")
        assert member.execution_status == "starting"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_member_execution_status_not_found(self, db):
        """Test updating execution status for non-existent member returns REJECTED"""
        result = await db.member.update_member_execution_status("nonexistentmember", "team7", "running")
        assert result is MemberExecutionUpdateResult.REJECTED

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_get_team_members(self, db):
        """Test getting all members of a team"""
        await db.team.create_team(
            team_name="team8",
            display_name="Team 8",
            leader_member_name="leader8"
        )
        agent_card = AgentCard(name="TestAgent").model_dump_json()
        await db.member.create_member(
            member_name="member5",
            team_name="team8",
            display_name="Member Five",
            agent_card=agent_card,
            status="ready"
        )
        await db.member.create_member(
            member_name="member6",
            team_name="team8",
            display_name="Member Six",
            agent_card=agent_card,
            status="busy"
        )

        members = await db.member.get_team_members("team8")
        assert len(members) == 2
        member_ids = [m.member_name for m in members]
        assert "member5" in member_ids
        assert "member6" in member_ids

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_get_team_members_empty(self, db):
        """Test getting members for empty team returns empty list"""
        await db.team.create_team(
            team_name="team9",
            display_name="Team 9",
            leader_member_name="leader9"
        )

        members = await db.member.get_team_members("team9")
        assert members == []


class TestTaskOperations:
    """Test task CRUD operations"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_task_success(self, db):
        """Test successful task creation"""
        await db.team.create_team(
            team_name="team10",
            display_name="Team 10",
            leader_member_name="leader10"
        )

        success = await db.task.create_task(
            task_id="task1",
            team_name="team10",
            title="Test Task",
            content="Complete test",
            status="pending"
        )
        assert success is True

        task = await db.task.get_task("task1")
        assert task is not None
        assert task.task_id == "task1"
        assert task.team_name == "team10"
        assert task.title == "Test Task"
        assert task.content == "Complete test"
        assert task.status == "pending"
        assert task.assignee is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_get_task_not_found(self, db):
        """Test getting non-existent task returns None"""
        task = await db.task.get_task("nonexistenttask")
        assert task is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_status(self, db):
        """Test updating task status"""
        await db.team.create_team(
            team_name="team11",
            display_name="Team 11",
            leader_member_name="leader11"
        )
        await db.task.create_task(
            task_id="task2",
            team_name="team11",
            title="Task 2",
            content="Content",
            status="in_progress"
        )

        success = await db.task.update_task_status("task2", "completed")
        assert success is True

        task = await db.task.get_task("task2")
        assert task.status == "completed"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_status_not_found(self, db):
        """Test updating status for non-existent task returns False"""
        success = await db.task.update_task_status("nonexistenttask", "completed")
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_title_only(self, db):
        """Test updating task title only"""
        await db.team.create_team(
            team_name="team_title_update",
            display_name="Team Title Update",
            leader_member_name="leader_title_update"
        )
        await db.task.create_task(
            task_id="task_title",
            team_name="team_title_update",
            title="Original Title",
            content="Original Content",
            status="pending"
        )

        updated = await db.task.update_task("task_title", title="Updated Title")
        assert updated is not None
        assert updated.title == "Updated Title"

        task = await db.task.get_task("task_title")
        assert task.title == "Updated Title"
        assert task.content == "Original Content"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_content_only(self, db):
        """Test updating task content only"""
        await db.team.create_team(
            team_name="team_content_update",
            display_name="Team Content Update",
            leader_member_name="leader_content_update"
        )
        await db.task.create_task(
            task_id="task_content",
            team_name="team_content_update",
            title="Original Title",
            content="Original Content",
            status="pending"
        )

        updated = await db.task.update_task("task_content", content="Updated Content")
        assert updated is not None

        task = await db.task.get_task("task_content")
        assert task.title == "Original Title"
        assert task.content == "Updated Content"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_both_title_and_content(self, db):
        """Test updating both task title and content"""
        await db.team.create_team(
            team_name="team_both_update",
            display_name="Team Both Update",
            leader_member_name="leader_both_update"
        )
        await db.task.create_task(
            task_id="task_both",
            team_name="team_both_update",
            title="Original Title",
            content="Original Content",
            status="pending"
        )

        updated = await db.task.update_task(
            "task_both",
            title="Updated Title",
            content="Updated Content"
        )
        assert updated is not None
        assert updated.title == "Updated Title"

        task = await db.task.get_task("task_both")
        assert task.title == "Updated Title"
        assert task.content == "Updated Content"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_not_found(self, db):
        """Test updating non-existent task returns None"""
        updated = await db.task.update_task("nonexistent_task", title="New Title")
        assert updated is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_update_task_same_values(self, db):
        """Test updating task with same values (no commit needed)"""
        await db.team.create_team(
            team_name="team_same_update",
            display_name="Team Same Update",
            leader_member_name="leader_same_update"
        )
        await db.task.create_task(
            task_id="task_same",
            team_name="team_same_update",
            title="Same Title",
            content="Same Content",
            status="pending"
        )

        # Update with same values - still returns the unchanged row
        updated = await db.task.update_task("task_same", title="Same Title", content="Same Content")
        assert updated is not None

        task = await db.task.get_task("task_same")
        assert task.title == "Same Title"
        assert task.content == "Same Content"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_in_progress_task_succeeds_in_review_locked(self, db):
        """An IN_PROGRESS task is editable (edit keeps it in progress; the
        assignee is told to re-read). An IN_REVIEW task stays locked."""
        await db.team.create_team(
            team_name="team_claimed_update",
            display_name="Team Claimed Update",
            leader_member_name="leader_claimed_update"
        )
        await db.task.create_task(
            task_id="task_claimed",
            team_name="team_claimed_update",
            title="Claimed Task",
            content="Original content",
            status="in_progress"
        )

        # Editing an in-progress task now succeeds.
        updated = await db.task.update_task("task_claimed", title="New Title")
        assert updated is not None
        assert updated.status == "in_progress"
        task = await db.task.get_task("task_claimed")
        assert task.title == "New Title"

        # An in-review task stays locked.
        await db.task.create_task(
            task_id="task_in_review",
            team_name="team_claimed_update",
            title="In Review Task",
            content="Original content",
            status="in_review"
        )
        locked = await db.task.update_task("task_in_review", title="Nope")
        assert locked is None
        unchanged = await db.task.get_task("task_in_review")
        assert unchanged.title == "In Review Task"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_claim_task(self, db):
        """Test claiming a task"""
        await db.team.create_team(
            team_name="team12",
            display_name="Team 12",
            leader_member_name="leader12"
        )
        await db.task.create_task(
            task_id="task3",
            team_name="team12",
            title="Task 3",
            content="Content",
            status="pending"
        )

        success = await db.task.claim_task("task3", "member7")
        assert success is True

        task = await db.task.get_task("task3")
        assert task.assignee == "member7"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_claim_task_not_found(self, db):
        """Test claiming non-existent task returns False"""
        success = await db.task.claim_task("nonexistenttask", "member7")
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_team_tasks(self, db):
        """Test getting all tasks of a team"""
        await db.team.create_team(
            team_name="team13",
            display_name="Team 13",
            leader_member_name="leader13"
        )
        await db.task.create_task(
            task_id="task4",
            team_name="team13",
            title="Task 4",
            content="Content 4",
            status="pending"
        )
        await db.task.create_task(
            task_id="task5",
            team_name="team13",
            title="Task 5",
            content="Content 5",
            status="completed"
        )

        tasks = await db.task.get_team_tasks("team13")
        assert len(tasks) == 2
        task_ids = [t.task_id for t in tasks]
        assert "task4" in task_ids
        assert "task5" in task_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_team_tasks_with_status_filter(self, db):
        """Test getting tasks filtered by status"""
        await db.team.create_team(
            team_name="team14",
            display_name="Team 14",
            leader_member_name="leader14"
        )
        await db.task.create_task(
            task_id="task6",
            team_name="team14",
            title="Task 6",
            content="Content 6",
            status="pending"
        )
        await db.task.create_task(
            task_id="task7",
            team_name="team14",
            title="Task 7",
            content="Content 7",
            status="completed"
        )
        await db.task.create_task(
            task_id="task8",
            team_name="team14",
            title="Task 8",
            content="Content 8",
            status="pending"
        )

        pending_tasks = await db.task.get_team_tasks("team14", status="pending")
        assert len(pending_tasks) == 2

        completed_tasks = await db.task.get_team_tasks("team14", status="completed")
        assert len(completed_tasks) == 1

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_task_duplicate_fails(self, db):
        """Test that creating duplicate task fails"""
        await db.team.create_team(
            team_name="team_err_2",
            display_name="Team Error 2",
            leader_member_name="leader_err_2"
        )
        await db.task.create_task(
            task_id="task_err_1",
            team_name="team_err_2",
            title="Task Error 1",
            content="Content",
            status="pending"
        )

        success = await db.task.create_task(
            task_id="task_err_1",
            team_name="team_err_2",
            title="Duplicate Task",
            content="Different content",
            status="blocked"
        )
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_concurrent_create_tasks_with_different_ids(self, db):
        """Test concurrently creating tasks with different task_ids all succeed."""
        await db.team.create_team(
            team_name="team_conc",
            display_name="Concurrent Team",
            leader_member_name="leader_conc"
        )

        task_ids = [f"conc_task_{i}" for i in range(5)]
        results = await asyncio.gather(*(
            db.task.create_task(
                task_id=tid,
                team_name="team_conc",
                title=f"Task {tid}",
                content=f"Content for {tid}",
                status="pending"
            )
            for tid in task_ids
        ))

        assert all(results), (
            f"Expected all concurrent creates to succeed, got {results}"
        )

        for tid in task_ids:
            task = await db.task.get_task(tid)
            assert task is not None
            assert task.task_id == tid

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_concurrent_create_tasks_with_file_db(self, tmp_path):
        """Test concurrently creating tasks with file-based SQLite.

        File-based SQLite uses multiple connections, exposing real
        concurrency issues that in-memory SQLite (single connection) hides.
        """
        db_path = tmp_path / "test_concurrent.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path)
        )
        token = set_session_id("session_id")
        db = TeamDatabase(config)
        await db.initialize()
        try:
            await db.team.create_team(
                team_name="team_file_conc",
            display_name="File Concurrent Team",
                leader_member_name="leader_file"
            )

            task_ids = [f"file_task_{i}" for i in range(5)]
            results = await asyncio.gather(*(
                db.task.create_task(
                    task_id=tid,
                    team_name="team_file_conc",
                    title=f"Task {tid}",
                    content=f"Content for {tid}",
                    status="pending"
                )
                for tid in task_ids
            ))

            assert all(results), (
                f"Expected all concurrent creates to succeed, got {results}"
            )

            for tid in task_ids:
                task = await db.task.get_task(tid)
                assert task is not None
                assert task.task_id == tid
        finally:
            reset_session_id(token)
            await db.close()


class TestTaskDependencyOperations:
    """Test task dependency operations"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_mutate_dependency_graph_rejects_edges_for_missing_team(self, db):
        """Adding edges for a non-existent team is rejected with
        ``_MutationFailure`` before any edge work: the team_info row
        lock that serialises the cycle check is also a hard precondition
        for adding edges, so no orphan dependency rows are inserted."""
        result = await db.task.mutate_dependency_graph(
            team_name="missing_team",
            add_edges=[("taskA", "taskB")],
        )
        assert result.ok is False
        assert "missing_team" in result.reason
        assert "not found" in result.reason.lower()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_mutate_dependency_graph_rejects_new_tasks_for_missing_team(self, db):
        """A new_tasks-only call against a missing team is rejected with
        ``_MutationFailure`` before any row is staged, rather than letting the
        commit-time FK reject (or, on SQLite without FK enforcement, silently
        leave orphan task rows). The team_info row check runs whenever there
        is work to do (new tasks or edges), so both paths fail fast and
        consistently."""
        from openjiuwen.agent_teams.schema.status import TaskStatus
        from openjiuwen.agent_teams.tools.database.task_dao import NewTaskSpec

        result = await db.task.mutate_dependency_graph(
            team_name="missing_team",
            new_tasks=[
                NewTaskSpec(
                    task_id="orphan-task",
                    title="t",
                    content="c",
                    initial_status=TaskStatus.PENDING.value,
                )
            ],
        )
        assert result.ok is False
        assert "missing_team" in result.reason
        assert "not found" in result.reason.lower()
        # The orphan task row must not have been staged.
        task = await db.task.get_task("orphan-task")
        assert task is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_mutate_dependency_graph_adds_single_edge(self, db):
        """Adding an edge through mutate_dependency_graph wires it into
        the dependency table; an edge to a COMPLETED target is born
        resolved so the source task's PENDING status survives refresh."""
        await db.team.create_team(
            team_name="team15",
            display_name="Team 15",
            leader_member_name="leader15"
        )
        await db.task.create_task(
            task_id="task9",
            team_name="team15",
            title="Task 9",
            content="Content 9",
            status="pending"
        )
        await db.task.create_task(
            task_id="task10",
            team_name="team15",
            title="Task 10",
            content="Content 10",
            status="completed"
        )

        result = await db.task.mutate_dependency_graph(
            team_name="team15",
            add_edges=[("task9", "task10")],
        )
        assert result.ok is True

        dependencies = await db.task.get_task_dependencies("task9")
        assert len(dependencies) == 1
        assert dependencies[0].depends_on_task_id == "task10"
        assert dependencies[0].resolved is True
        task9 = await db.task.get_task("task9")
        assert task9.status == "pending"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_task_dependencies_empty(self, db):
        """Test getting dependencies for task with no dependencies"""
        await db.team.create_team(
            team_name="team16",
            display_name="Team 16",
            leader_member_name="leader16"
        )
        await db.task.create_task(
            task_id="task11",
            team_name="team16",
            title="Task 11",
            content="Content 11",
            status="pending"
        )

        dependencies = await db.task.get_task_dependencies("task11")
        assert dependencies == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_task_dependencies_multiple(self, db):
        """Test getting multiple dependencies"""
        await db.team.create_team(
            team_name="team17",
            display_name="Team 17",
            leader_member_name="leader17"
        )
        await db.task.create_task(
            task_id="task12",
            team_name="team17",
            title="Task 12",
            content="Content 12",
            status="blocked"
        )
        await db.task.create_task(
            task_id="task13",
            team_name="team17",
            title="Task 13",
            content="Content 13",
            status="completed"
        )
        await db.task.create_task(
            task_id="task14",
            team_name="team17",
            title="Task 14",
            content="Content 14",
            status="completed"
        )

        await db.task.mutate_dependency_graph("team17", add_edges=[("task12", "task13")])
        await db.task.mutate_dependency_graph("team17", add_edges=[("task12", "task14")])

        dependencies = await db.task.get_task_dependencies("task12")
        assert len(dependencies) == 2
        dep_ids = [d.depends_on_task_id for d in dependencies]
        assert "task13" in dep_ids
        assert "task14" in dep_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_with_dependents_only(self, db):
        """Test creating a task that existing tasks depend on (high priority)"""
        await db.team.create_team(
            team_name="team_bidir1",
            display_name="Team Bidir1",
            leader_member_name="leader1"
        )

        # Create pending tasks that will depend on new task
        await db.task.create_task("task1", "team_bidir1", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "team_bidir1", "Task 2", "Content 2", "pending")

        # Create a high priority task that task1 and task2 will depend on
        result = await db.task.mutate_dependency_graph(
            "team_bidir1",
            new_tasks=[
                NewTaskSpec(task_id="priority_task", title="Priority Task", content="High priority content", initial_status="pending")
            ],
            add_edges=[("task1", "priority_task"), ("task2", "priority_task")],
        )
        assert result.ok is True

        # Verify: priority task was created
        priority_task = await db.task.get_task("priority_task")
        assert priority_task is not None
        assert priority_task.status == "pending"

        # Verify: dependents now depend on priority task
        deps1 = await db.task.get_task_dependencies("task1")
        assert len(deps1) == 1
        assert deps1[0].depends_on_task_id == "priority_task"

        deps2 = await db.task.get_task_dependencies("task2")
        assert len(deps2) == 1
        assert deps2[0].depends_on_task_id == "priority_task"

        # Verify: dependents were changed from pending to blocked
        task1_updated = await db.task.get_task("task1")
        task2_updated = await db.task.get_task("task2")
        assert task1_updated.status == "blocked"
        assert task2_updated.status == "blocked"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_with_dependencies_only(self, db):
        """Test creating a task that depends on existing tasks"""
        await db.team.create_team(
            team_name="team_bidir2",
            display_name="Team Bidir2",
            leader_member_name="leader2"
        )

        # Create completed tasks that new task will depend on
        await db.task.create_task("task1", "team_bidir2", "Task 1", "Content 1", "completed")
        await db.task.create_task("task2", "team_bidir2", "Task 2", "Content 2", "completed")

        # Create a new task that depends on task1 and task2
        result = await db.task.mutate_dependency_graph(
            "team_bidir2",
            new_tasks=[
                NewTaskSpec(task_id="new_task", title="New Task", content="New task content", initial_status="blocked")
            ],
            add_edges=[("new_task", "task1"), ("new_task", "task2")],
        )
        assert result.ok is True

        # Verify: new task was created. Both dependencies are already
        # COMPLETED, so the edges are born resolved and the post-mutation
        # refresh pass flips the seed BLOCKED status to PENDING — there
        # is nothing for the new task to wait on.
        new_task = await db.task.get_task("new_task")
        assert new_task is not None
        assert new_task.status == "pending"

        # Verify: new task depends on task1 and task2
        deps = await db.task.get_task_dependencies("new_task")
        assert len(deps) == 2
        dep_ids = [d.depends_on_task_id for d in deps]
        assert "task1" in dep_ids
        assert "task2" in dep_ids
        assert all(d.resolved for d in deps)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_insert_between(self, db):
        """Test inserting a task between other tasks in dependency chain"""
        await db.team.create_team(
            team_name="team_bidir3",
            display_name="Team Bidir3",
            leader_member_name="leader3"
        )

        # Setup: taskA -> taskB
        await db.task.create_task("taskA", "team_bidir3", "Task A", "Content A",
                             "completed")
        await db.task.create_task("taskB", "team_bidir3", "Task B", "Content B", "pending")
        await db.task.mutate_dependency_graph("team_bidir3", add_edges=[("taskB", "taskA")])

        # Insert taskM such that: taskA -> taskM -> taskB
        result = await db.task.mutate_dependency_graph(
            "team_bidir3",
            new_tasks=[
                NewTaskSpec(task_id="taskM", title="Task M (Middle)", content="Middle task content", initial_status="blocked")
            ],
            add_edges=[("taskM", "taskA"), ("taskB", "taskM")],
        )
        assert result.ok is True

        # Verify: taskM was created. taskA is COMPLETED so the edge
        # (taskM -> taskA) is born resolved; refresh flips taskM from
        # the seed BLOCKED to PENDING (nothing to wait on).
        task_m = await db.task.get_task("taskM")
        assert task_m is not None
        assert task_m.status == "pending"

        # Verify: taskM depends on taskA
        deps_m = await db.task.get_task_dependencies("taskM")
        assert len(deps_m) == 1
        assert deps_m[0].depends_on_task_id == "taskA"

        # Verify: taskB now depends on taskM
        deps_b = await db.task.get_task_dependencies("taskB")
        assert len(deps_b) == 2  # Both old dependency (taskA) and new (taskM)
        dep_ids = [d.depends_on_task_id for d in deps_b]
        assert "taskM" in dep_ids

        # Verify: taskB transitioned to BLOCKED because the (taskB -> taskM)
        # edge is unresolved (taskM is PENDING, not terminal).
        task_b = await db.task.get_task("taskB")
        assert task_b.status == "blocked"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_circular_dependency_detection(self, db):
        """Test circular dependency detection:
           Existing: taskA -> taskB
           Try to add: taskB depends on TaskC, and taskC depends on taskA
           Result would be: taskA -> taskB -> taskC -> taskA (cycle)
        """
        await db.team.create_team(
            team_name="team_cycle",
            display_name="Team Cycle",
            leader_member_name="leader4"
        )

        # Setup existing dependency: taskA -> taskB
        await db.task.create_task("taskA", "team_cycle", "Task A", "Content A", "pending")
        await db.task.create_task("taskB", "team_cycle", "Task B", "Content B", "completed")
        await db.task.mutate_dependency_graph("team_cycle", add_edges=[("taskA", "taskB")])

        # Try to add taskC that would create a cycle
        result = await db.task.mutate_dependency_graph(
            "team_cycle",
            new_tasks=[
                NewTaskSpec(task_id="taskC", title="Task C", content="Content C", initial_status="blocked")
            ],
            add_edges=[("taskC", "taskA"), ("taskB", "taskC")],
        )
        # Should fail due to circular dependency
        assert result.ok is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_bidirectional_no_dependencies(self, db):
        """Test creating a task with no dependencies or dependents"""
        await db.team.create_team(
            team_name="team_no_deps",
            display_name="Team NoDeps",
            leader_member_name="leader5"
        )

        result = await db.task.mutate_dependency_graph(
            "team_no_deps",
            new_tasks=[
                NewTaskSpec(task_id="task_no_deps", title="No Deps Task", content="Content", initial_status="pending")
            ],
            add_edges=[],
        )
        assert result.ok is True

        task = await db.task.get_task("task_no_deps")
        assert task is not None
        assert task.status == "pending"

        deps = await db.task.get_task_dependencies("task_no_deps")
        assert len(deps) == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_with_completed_dependent_fails(self, db):
        """Test that adding a dependency to a completed task fails"""
        await db.team.create_team(
            team_name="team_terminal1",
            display_name="Team Terminal1",
            leader_member_name="leader6"
        )

        # Create a completed task
        await db.task.create_task("task_completed", "team_terminal1", "Task Completed",
                             "Content", "completed")

        # Try to create a new task that the completed task would depend on
        # This should fail because completed is a terminal status
        result = await db.task.mutate_dependency_graph(
            "team_terminal1",
            new_tasks=[
                NewTaskSpec(task_id="new_priority", title="New Priority Task", content="Content", initial_status="pending")
            ],
            add_edges=[("task_completed", "new_priority")],
        )
        assert result.ok is False

        # Verify the new task was not created
        new_task = await db.task.get_task("new_priority")
        assert new_task is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_with_cancelled_dependent_fails(self, db):
        """Test that adding a dependency to a cancelled task fails"""
        await db.team.create_team(
            team_name="team_terminal2",
            display_name="Team Terminal2",
            leader_member_name="leader7"
        )

        # Create a cancelled task
        await db.task.create_task("task_cancelled", "team_terminal2", "Task Cancelled",
                             "Content", "cancelled")

        # Try to create a new task that the cancelled task would depend on
        result = await db.task.mutate_dependency_graph(
            "team_terminal2",
            new_tasks=[
                NewTaskSpec(task_id="new_priority2", title="New Priority Task 2", content="Content", initial_status="pending")
            ],
            add_edges=[("task_cancelled", "new_priority2")],
        )
        assert result.ok is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_with_claimed_dependent_fails(self, db):
        """An in-progress task rejects a new prerequisite dependency."""
        await db.team.create_team(
            team_name="team_terminal3",
            display_name="Team Terminal3",
            leader_member_name="leader8"
        )

        # Create an in-progress task
        await db.task.create_task("task_claimed", "team_terminal3", "Task Claimed",
                             "Content", "in_progress")

        # Wiring a new prerequisite into an executing task is rejected.
        result = await db.task.mutate_dependency_graph(
            "team_terminal3",
            new_tasks=[
                NewTaskSpec(task_id="new_priority3", title="New Priority Task 3", content="Content", initial_status="pending")
            ],
            add_edges=[("task_claimed", "new_priority3")],
        )
        assert result.ok is False

        # Verify: the in-progress task status is not changed
        claimed_task = await db.task.get_task("task_claimed")
        assert (claimed_task.status == "in_progress")

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_add_task_with_nonexistent_dependent_fails(self, db):
        """Test that adding a dependency to a non-existent task fails"""
        await db.team.create_team(
            team_name="team_terminal4",
            display_name="Team Terminal4",
            leader_member_name="leader9"
        )

        # Try to create a task that depends on a non-existent task
        result = await db.task.mutate_dependency_graph(
            "team_terminal4",
            new_tasks=[
                NewTaskSpec(task_id="new_task", title="New Task", content="Content", initial_status="pending")
            ],
            add_edges=[("new_task", "nonexistent_task")],
        )
        assert result.ok is False


class TestMessageOperations:
    """Test message CRUD operations"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_message_point_to_point(self, db):
        """Test creating point-to-point message"""
        await db.team.create_team(
            team_name="team18",
            display_name="Team 18",
            leader_member_name="leader18"
        )

        success = await db.message.create_message(
            message_id="msg1",
            team_name="team18",
            from_member_name="member8",
            to_member_name="member9",
            content="Hello",
            broadcast=False
        )
        assert success is True

        message = await db.message.get_message("msg1")
        assert message is not None
        assert message.message_id == "msg1"
        assert message.from_member_name == "member8"
        assert message.to_member_name == "member9"
        assert message.content == "Hello"
        assert message.broadcast == 0

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_create_templated_message_round_trips_meta_and_stays_unread(self, db):
        """A templated handoff stores meta, no body — and must still be delivered.

        Its ``content`` is empty by design (the document is rendered from meta
        at delivery, F_63), so the unread sweep that feeds a member's mailbox
        must not treat the row as nothing to deliver.
        """
        await db.team.create_team(
            team_name="team18b",
            display_name="Team 18b",
            leader_member_name="leader18b"
        )

        meta = {"template": "scheduler_task_start", "refs": {"task": "t-1"}}
        success = await db.message.create_message(
            message_id="msg-tpl",
            team_name="team18b",
            from_member_name="leader18b",
            to_member_name="dev-1",
            content="",
            broadcast=False,
            meta=meta,
        )
        assert success is True

        message = await db.message.get_message("msg-tpl")
        assert message.content == ""
        assert json.loads(message.meta) == meta

        unread = await db.message.get_messages(
            team_name="team18b",
            to_member_name="dev-1",
            unread_only=True,
        )
        assert [m.message_id for m in unread] == ["msg-tpl"]

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_message_broadcast(self, db):
        """Test creating broadcast message"""
        await db.team.create_team(
            team_name="team19",
            display_name="Team 19",
            leader_member_name="leader19"
        )

        success = await db.message.create_message(
            message_id="msg2",
            team_name="team19",
            from_member_name="member10",
            to_member_name=None,
            content="Broadcast message",
            broadcast=True
        )
        assert success is True

        message = await db.message.get_message("msg2")
        assert message is not None
        assert message.to_member_name is None
        assert message.broadcast == 1

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_message_not_found(self, db):
        """Test getting non-existent message returns None"""
        message = await db.message.get_message("nonexistentmsg")
        assert message is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_team_messages(self, db):
        """Test getting all messages of a team"""
        await db.team.create_team(
            team_name="team20",
            display_name="Team 20",
            leader_member_name="leader20"
        )
        await db.message.create_message(
            message_id="msg3",
            team_name="team20",
            from_member_name="member11",
            to_member_name="member12",
            content="Message 3",
            broadcast=False
        )
        await db.message.create_message(
            message_id="msg4",
            team_name="team20",
            from_member_name="member13",
            to_member_name=None,
            content="Message 4",
            broadcast=True
        )

        messages = await db.message.get_team_messages(team_name="team20")
        assert len(messages) == 2
        message_ids = [m.message_id for m in messages]
        assert "msg3" in message_ids
        assert "msg4" in message_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_messages_for_member(self, db):
        """Test getting messages for a specific member"""
        await db.team.create_team(
            team_name="team21",
            display_name="Team 21",
            leader_member_name="leader21"
        )
        await db.message.create_message(
            message_id="msg5",
            team_name="team21",
            from_member_name="member14",
            to_member_name="member15",
            content="For member15",
            broadcast=False
        )
        await db.message.create_message(
            message_id="msg6",
            team_name="team21",
            from_member_name="member16",
            to_member_name="member15",
            content="Also for member15",
            broadcast=False
        )
        await db.message.create_message(
            message_id="msg7",
            team_name="team21",
            from_member_name="member17",
            to_member_name="member18",
            content="For member18",
            broadcast=False
        )

        messages = await db.message.get_messages(team_name="team21", to_member_name="member15")
        assert len(messages) == 2
        message_ids = [m.message_id for m in messages]
        assert "msg5" in message_ids
        assert "msg6" in message_ids
        assert "msg7" not in message_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_mark_message_read(self, db):
        """Test marking message as read"""
        await db.team.create_team(
            team_name="team22",
            display_name="Team 22",
            leader_member_name="leader22"
        )
        agent_card = AgentCard(name="TestAgent").model_dump_json()
        await db.member.create_member(
            member_name="member20",
            team_name="team22",
            display_name="Member Six",
            agent_card=agent_card,
            status="busy"
        )
        await db.message.create_message(
            message_id="msg8",
            team_name="team22",
            from_member_name="member19",
            to_member_name="member20",
            content="Test message",
            broadcast=False
        )

        # Initially unread
        messages = await db.message.get_messages(team_name="team22", to_member_name="member20")
        assert len(messages) == 1
        assert messages[0].is_read is False

        success = await db.message.mark_message_read("msg8", "member20")
        assert success is True

        # Now should be read
        messages = await db.message.get_messages(team_name="team22", to_member_name="member20")
        assert len(messages) == 1
        assert messages[0].is_read is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_message_duplicate_fails(self, db):
        """Test that creating duplicate message fails"""
        await db.team.create_team(
            team_name="team_err_3",
            display_name="Team Error 3",
            leader_member_name="leader_err_3"
        )
        await db.message.create_message(
            message_id="msg_err_1",
            team_name="team_err_3",
            from_member_name="member_err_1",
            to_member_name="member_err_2",
            content="First message",
            broadcast=False
        )

        success = await db.message.create_message(
            message_id="msg_err_1",
            team_name="team_err_3",
            from_member_name="member_err_3",
            to_member_name="member_err_4",
            content="Duplicate message",
            broadcast=False
        )
        assert success is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_mark_message_read_not_found(self, db):
        """Test marking non-existent message as read returns False"""
        success = await db.message.mark_message_read("nonexistent_msg", "member1")
        assert success is False


class TestCascadeDelete:
    """Test cascade delete functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_delete_team_cascades_to_members(self, db):
        """Test that deleting team cascades to members"""
        await db.team.create_team(
            team_name="team23",
            display_name="Team 23",
            leader_member_name="leader23"
        )
        agent_card = AgentCard(name="TestAgent").model_dump_json()
        await db.member.create_member(
            member_name="member21",
            team_name="team23",
            display_name="Member 21",
            agent_card=agent_card,
            status="ready"
        )

        await db.team.delete_team("team23")

        member = await db.member.get_member("member21", "team23")
        assert member is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_delete_team_cascades_to_tasks(self, db):
        """Test that deleting team cascades to tasks"""
        await db.team.create_team(
            team_name="team24",
            display_name="Team 24",
            leader_member_name="leader24"
        )
        await db.task.create_task(
            task_id="task15",
            team_name="team24",
            title="Task 15",
            content="Content 15",
            status="pending"
        )

        await db.team.delete_team("team24")

        task = await db.task.get_task("task15")
        assert task is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_delete_team_cascades_to_messages(self, db):
        """Test that deleting team cascades to messages"""
        await db.team.create_team(
            team_name="team25",
            display_name="Team  25",
            leader_member_name="leader25"
        )
        await db.message.create_message(
            message_id="msg9",
            team_name="team25",
            from_member_name="member22",
            to_member_name="member23",
            content="Test message",
            broadcast=False
        )

        await db.team.delete_team("team25")

        message = await db.message.get_message("msg9")
        assert message is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_delete_team_cascades_to_dependencies(self, db):
        """Test that deleting team cascades to task dependencies"""
        await db.team.create_team(
            team_name="team26",
            display_name="Team 26",
            leader_member_name="leader26"
        )
        await db.task.create_task(
            task_id="task16",
            team_name="team26",
            title="Task 16",
            content="Content 16",
            status="blocked"
        )
        await db.task.create_task(
            task_id="task17",
            team_name="team26",
            title="Task 17",
            content="Content 17",
            status="completed"
        )
        await db.task.mutate_dependency_graph("team26", add_edges=[("task16", "task17")])

        await db.team.delete_team("team26")

        # Task and its dependencies should be gone
        task = await db.task.get_task("task16")
        assert task is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_delete_task_unblocks_downstream(self, db):
        """Deleting an upstream task refreshes dependent tasks so they are
        not stranded in BLOCKED forever (issue #115 review follow-up).

        The dependency edges are removed by the FK ondelete=CASCADE when the
        upstream row is deleted, but a downstream task that was BLOCKED solely
        by the deleted task is not automatically refreshed — without the
        explicit ``_refresh_status_in_session`` call it would stay BLOCKED
        even though it no longer has any unresolved dependency.
        """
        await db.team.create_team(
            team_name="team_del_task",
            display_name="Team Del Task",
            leader_member_name="leader_del_task",
        )
        await db.task.create_task(
            task_id="upstream_del",
            team_name="team_del_task",
            title="Upstream",
            content="Content",
            status="pending",
        )
        await db.task.create_task(
            task_id="downstream_del",
            team_name="team_del_task",
            title="Downstream",
            content="Content",
            status="pending",
        )
        # downstream depends on upstream -> downstream becomes BLOCKED.
        result = await db.task.mutate_dependency_graph(
            team_name="team_del_task",
            add_edges=[("downstream_del", "upstream_del")],
        )
        assert result.ok

        downstream = await db.task.get_task("downstream_del")
        assert downstream.status == "blocked"

        deleted = await db.task.delete_task("upstream_del")
        assert deleted is True

        # The downstream task should be unblocked now that its only
        # dependency was removed, and the upstream task should be gone.
        downstream = await db.task.get_task("downstream_del")
        assert downstream is not None
        assert downstream.status == "pending", (
            f"downstream should be PENDING after upstream delete, got {downstream.status}"
        )
        assert await db.task.get_task("upstream_del") is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_delete_task_missing_returns_false_no_refresh(self, db):
        """Deleting a non-existent task returns False without touching rows."""
        await db.team.create_team(
            team_name="team_del_missing",
            display_name="Team Del Missing",
            leader_member_name="leader_del_missing",
        )
        await db.task.create_task(
            task_id="survivor",
            team_name="team_del_missing",
            title="Survivor",
            content="Content",
            status="pending",
        )

        deleted = await db.task.delete_task("nonexistent_del")
        assert deleted is False

        survivor = await db.task.get_task("survivor")
        assert survivor is not None
        assert survivor.status == "pending"


class TestVerifyAndFixTaskConsistency:
    """Test verify_and_fix_task_consistency for data consistency recovery"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_verify_and_fix_empty_team(self, db):
        """Test fixing consistency when team has no tasks"""
        await db.team.create_team(
            team_name="team27",
            display_name="Team 27",
            leader_member_name="leader27"
        )

        fixed = await db.task.verify_and_fix_task_consistency("team27")
        assert fixed == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_verify_and_fix_no_blocked_tasks(self, db):
        """Test when all tasks are pending (nothing to fix)"""
        await db.team.create_team(
            team_name="team28",
            display_name="Team 28",
            leader_member_name="leader28"
        )
        await db.task.create_task(
            task_id="task18",
            team_name="team28",
            title="Task 18",
            content="Content 18",
            status="pending"
        )
        await db.task.create_task(
            task_id="task19",
            team_name="team28",
            title="Task 19",
            content="Content 19",
            status="pending"
        )

        fixed = await db.task.verify_and_fix_task_consistency("team28")
        assert fixed == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_verify_and_fix_blocked_nothing_to_fix(self, db):
        """Test when blocked task's dependency is not complete (nothing to fix)"""
        await db.team.create_team(
            team_name="team29",
            display_name="Team 29",
            leader_member_name="leader29"
        )
        await db.task.create_task(
            task_id="task20",
            team_name="team29",
            title="Task 20",
            content="Content 20",
            status="pending"
        )
        await db.task.create_task(
            task_id="task21",
            team_name="team29",
            title="Task 21",
            content="Content 21",
            status="blocked"
        )
        await db.task.mutate_dependency_graph("team29", add_edges=[("task21", "task20")])

        # task21 is BLOCKED because task20 is not complete, nothing to fix
        fixed = await db.task.verify_and_fix_task_consistency("team29")
        assert fixed == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_verify_and_fix_single_blocked_task(self, db):
        """Recovery sweep flips a BLOCKED task whose deps are all resolved.

        Drift is fabricated by inserting an already-resolved edge to a
        BLOCKED task without going through the unified mutation path —
        the kind of state a crash between completing a dep and refreshing
        downstream could leave behind.
        """
        from openjiuwen.agent_teams.tools.models import _get_task_dependency_model
        await db.team.create_team(
            team_name="team30",
            display_name="Team 30",
            leader_member_name="leader30"
        )
        await db.task.create_task(
            task_id="task22",
            team_name="team30",
            title="Task 22",
            content="Content 22",
            status="completed"
        )
        await db.task.create_task(
            task_id="task23",
            team_name="team30",
            title="Task 23",
            content="Content 23",
            status="blocked"
        )
        # Hand-write the drifted edge: resolved=True against a BLOCKED task.
        async with db.session_local() as session:
            task_dependency_model = _get_task_dependency_model()
            session.add(task_dependency_model(
                task_id="task23",
                depends_on_task_id="task22",
                team_name="team30",
                resolved=True,
            ))
            await session.commit()

        fixed = await db.task.verify_and_fix_task_consistency("team30")
        assert len(fixed) == 1
        assert fixed[0].task_id == "task23"
        assert fixed[0].status == "pending"

        task = await db.task.get_task("task23")
        assert task.status == "pending"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_verify_and_fix_multiple_blocked_tasks(self, db):
        """Recovery sweep handles multiple drifted BLOCKED tasks at once."""
        from openjiuwen.agent_teams.tools.models import _get_task_dependency_model
        await db.team.create_team(
            team_name="team31",
            display_name="Team 31",
            leader_member_name="leader31"
        )
        await db.task.create_task(
            task_id="task24",
            team_name="team31",
            title="Task 24",
            content="Content 24",
            status="completed"
        )
        await db.task.create_task(
            task_id="task25",
            team_name="team31",
            title="Task 25",
            content="Content 25",
            status="blocked"
        )
        await db.task.create_task(
            task_id="task26",
            team_name="team31",
            title="Task 26",
            content="Content 26",
            status="blocked"
        )
        async with db.session_local() as session:
            task_dependency_model = _get_task_dependency_model()
            for src in ("task25", "task26"):
                session.add(task_dependency_model(
                    task_id=src,
                    depends_on_task_id="task24",
                    team_name="team31",
                    resolved=True,
                ))
            await session.commit()

        fixed = await db.task.verify_and_fix_task_consistency("team31")
        assert len(fixed) == 2
        fixed_ids = [t.task_id for t in fixed]
        assert "task25" in fixed_ids
        assert "task26" in fixed_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_verify_and_fix_partial_dependencies(self, db):
        """Test that tasks only get fixed when ALL dependencies are completed"""
        await db.team.create_team(
            team_name="team32",
            display_name="Team 32",
            leader_member_name="leader32"
        )
        await db.task.create_task(
            task_id="task27",
            team_name="team32",
            title="Task 27",
            content="Content 27",
            status="completed"
        )
        await db.task.create_task(
            task_id="task28",
            team_name="team32",
            title="Task 28",
            content="Content 28",
            status="pending"
        )
        await db.task.create_task(
            task_id="task29",
            team_name="team32",
            title="Task 29",
            content="Content 29",
            status="blocked"
        )
        await db.task.mutate_dependency_graph("team32", add_edges=[("task29", "task27")])
        await db.task.mutate_dependency_graph("team32", add_edges=[("task29", "task28")])

        # Only resolve first dependency (task27 -> task29)
        async with db.session_local() as session:
            from sqlalchemy import update

            from openjiuwen.agent_teams.tools.models import _get_task_dependency_model
            task_dependency_model = _get_task_dependency_model()
            await session.execute(
                update(task_dependency_model).where(
                    task_dependency_model.task_id == "task29",
                    task_dependency_model.depends_on_task_id == "task27"
                ).values(resolved=True)
            )
            await session.commit()

        # task29 should still be BLOCKED (task28 not complete)
        fixed = await db.task.verify_and_fix_task_consistency("team32")
        assert fixed == []

        task = await db.task.get_task("task29")
        assert task.status == "blocked"

        # Now resolve second dependency
        async with db.session_local() as session:
            await session.execute(
                update(task_dependency_model).where(
                    task_dependency_model.task_id == "task29",
                    task_dependency_model.depends_on_task_id == "task28"
                ).values(resolved=True)
            )
            await session.commit()

        # Now task29 should be fixed
        fixed = await db.task.verify_and_fix_task_consistency("team32")
        assert len(fixed) == 1
        assert fixed[0].task_id == "task29"
        assert fixed[0].status == "pending"


class TestCancelAllTasks:
    """Test cancel_all_tasks functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_pending_tasks(self, db):
        """Test cancelling all pending tasks"""
        await db.team.create_team(
            team_name="team_cancel_all",
            display_name="Cancel All Team",
            leader_member_name="leader1"
        )

        # Create multiple pending tasks
        await db.task.create_task("task1", "team_cancel_all", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "team_cancel_all", "Task 2", "Content 2", "pending")
        await db.task.create_task("task3", "team_cancel_all", "Task 3", "Content 3", "pending")

        # Cancel all tasks
        cancelled_tasks = (await db.task.cancel_all_tasks("team_cancel_all"))["cancelled_tasks"]

        assert len(cancelled_tasks) == 3

        # Verify all tasks are cancelled
        task1 = await db.task.get_task("task1")
        task2 = await db.task.get_task("task2")
        task3 = await db.task.get_task("task3")
        assert task1.status == "cancelled"
        assert task2.status == "cancelled"
        assert task3.status == "cancelled"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_mixed_status_tasks(self, db):
        """Test cancelling tasks with mixed statuses"""
        await db.team.create_team(
            team_name="team_mixed_cancel",
            display_name="Mixed Cancel Team",
            leader_member_name="leader1"
        )

        # Create tasks with different statuses
        await db.task.create_task("task1", "team_mixed_cancel", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "team_mixed_cancel", "Task 2", "Content 2", "in_progress")
        await db.task.create_task("task3", "team_mixed_cancel", "Task 3", "Content 3", "blocked")
        await db.task.create_task("task4", "team_mixed_cancel", "Task 4", "Content 4", "cancelled")
        await db.task.create_task("task5", "team_mixed_cancel", "Task 5", "Content 5", "completed")

        # Cancel all tasks
        cancelled_tasks = (await db.task.cancel_all_tasks("team_mixed_cancel"))["cancelled_tasks"]

        assert len(cancelled_tasks) == 3  # Only pending, claimed, blocked tasks

        # Verify correct tasks were cancelled
        task1 = await db.task.get_task("task1")
        task2 = await db.task.get_task("task2")
        task3 = await db.task.get_task("task3")
        task4 = await db.task.get_task("task4")
        task5 = await db.task.get_task("task5")

        assert task1.status == "cancelled"
        assert task2.status == "cancelled"
        assert task3.status == "cancelled"
        assert task4.status == "cancelled"  # Already cancelled, stays cancelled
        assert task5.status == "completed"  # Stays completed

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_no_active_tasks(self, db):
        """Test cancelling when there are no active tasks"""
        await db.team.create_team(
            team_name="team_no_active",
            display_name="No Active Team",
            leader_member_name="leader1"
        )

        # Only have cancelled and completed tasks
        await db.task.create_task("task1", "team_no_active", "Task 1", "Content 1", "cancelled")
        await db.task.create_task("task2", "team_no_active", "Task 2", "Content 2", "completed")

        # Cancel all tasks
        cancelled_tasks = (await db.task.cancel_all_tasks("team_no_active"))["cancelled_tasks"]

        assert len(cancelled_tasks) == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_empty_team(self, db):
        """Test cancelling tasks for team with no tasks"""
        await db.team.create_team(
            team_name="team_empty",
            display_name="Empty Team",
            leader_member_name="leader1"
        )

        # Cancel all tasks
        cancelled_tasks = (await db.task.cancel_all_tasks("team_empty"))["cancelled_tasks"]

        assert len(cancelled_tasks) == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_tasks_atomic(self, db):
        """Test that cancel_all_tasks is atomic (single transaction)"""
        await db.team.create_team(
            team_name="team_atomic",
            display_name="Atomic Team",
            leader_member_name="leader1"
        )

        # Create many tasks
        for i in range(10):
            await db.task.create_task(f"task{i}", "team_atomic", f"Task {i}", f"Content {i}", "pending")

        # Cancel all in one call - should be atomic
        cancelled_tasks = (await db.task.cancel_all_tasks("team_atomic"))["cancelled_tasks"]

        assert len(cancelled_tasks) == 10

        # Verify all were cancelled
        for i in range(10):
            task = await db.task.get_task(f"task{i}")
            assert task.status == "cancelled"


class TestResetTask:
    """Test reset_task functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_claimed_task(self, db):
        """Test resetting a claimed task back to pending"""
        await db.team.create_team(
            team_name="team_reset",
            display_name="Reset Team",
            leader_member_name="leader1"
        )
        await db.task.create_task(
            task_id="task_reset",
            team_name="team_reset",
            title="Reset Task",
            content="Content",
            status="pending"
        )
        # Claim task to set assignee (this sets status to in_progress)
        await db.task.claim_task("task_reset", "member1")

        task_before = await db.task.get_task("task_reset")
        assert task_before.status == "in_progress"
        assert task_before.assignee == "member1"

        # Reset task
        result = await db.task.reset_task("task_reset")
        assert result is not None
        assert result.task_id == "task_reset"
        assert result.status == "pending"
        assert result.assignee is None

        # Verify in database
        task_after = await db.task.get_task("task_reset")
        assert task_after.status == "pending"
        assert task_after.assignee is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_nonexistent_task(self, db):
        """Test resetting non-existent task returns None"""
        result = await db.task.reset_task("nonexistent-task-id")
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_pending_task_fails(self, db):
        """Test resetting a pending task fails (invalid state transition)"""
        await db.team.create_team(
            team_name="team_reset_pending",
            display_name="Reset Pending Team",
            leader_member_name="leader1"
        )
        await db.task.create_task(
            task_id="task_pending",
            team_name="team_reset_pending",
            title="Pending Task",
            content="Content",
            status="pending"
        )

        result = await db.task.reset_task("task_pending")
        assert result is None

        task = await db.task.get_task("task_pending")
        assert task.status == "pending"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_completed_task_fails(self, db):
        """Test resetting a completed task fails (invalid state transition)"""
        await db.team.create_team(
            team_name="team_reset_completed",
            display_name="Reset Completed Team",
            leader_member_name="leader1"
        )
        await db.task.create_task(
            task_id="task_completed",
            team_name="team_reset_completed",
            title="Completed Task",
            content="Content",
            status="completed"
        )

        result = await db.task.reset_task("task_completed")
        assert result is None

        task = await db.task.get_task("task_completed")
        assert task.status == "completed"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_cancelled_task_fails(self, db):
        """Test resetting a cancelled task fails (invalid state transition)"""
        await db.team.create_team(
            team_name="team_reset_cancelled",
            display_name="Reset Cancelled Team",
            leader_member_name="leader1"
        )
        await db.task.create_task(
            task_id="task_cancelled",
            team_name="team_reset_cancelled",
            title="Cancelled Task",
            content="Content",
            status="cancelled"
        )

        result = await db.task.reset_task("task_cancelled")
        assert result is None

        task = await db.task.get_task("task_cancelled")
        assert task.status == "cancelled"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_blocked_task_fails(self, db):
        """Test resetting a blocked task fails (invalid state transition)"""
        await db.team.create_team(
            team_name="team_reset_blocked",
            display_name="Reset Blocked Team",
            leader_member_name="leader1"
        )
        await db.task.create_task(
            task_id="task_blocked",
            team_name="team_reset_blocked",
            title="Blocked Task",
            content="Content",
            status="blocked"
        )

        result = await db.task.reset_task("task_blocked")
        assert result is None

        task = await db.task.get_task("task_blocked")
        assert task.status == "blocked"


class TestGetTasksByAssignee:
    """Test get_tasks_by_assignee functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_empty(self, db):
        """Test getting tasks by assignee when none exist"""
        await db.team.create_team(
            team_name="team_assignee_empty",
            display_name="Assignee Empty Team",
            leader_member_name="leader1"
        )

        tasks = await db.task.get_tasks_by_assignee("team_assignee_empty", "member1")
        assert tasks == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_with_tasks(self, db):
        """Test getting tasks assigned to a specific member"""
        await db.team.create_team(
            team_name="team_assignee",
            display_name="Assignee Team",
            leader_member_name="leader1"
        )
        await db.task.create_task("task1", "team_assignee", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "team_assignee", "Task 2", "Content 2", "pending")
        await db.task.claim_task("task1", "member1")
        await db.task.claim_task("task2", "member1")

        tasks = await db.task.get_tasks_by_assignee("team_assignee", "member1")
        assert len(tasks) == 2
        task_ids = [t.task_id for t in tasks]
        assert "task1" in task_ids
        assert "task2" in task_ids
        assert all(t.assignee == "member1" for t in tasks)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_with_status_filter(self, db):
        """Test getting tasks by assignee with status filter"""
        await db.team.create_team(
            team_name="team_assignee_filter",
            display_name="Assignee Filter Team",
            leader_member_name="leader1"
        )
        await db.task.create_task("task1", "team_assignee_filter", "Task 1", "Content 1", "pending")
        await db.task.claim_task("task1", "member1")
        # Reset task1 to pending
        await db.task.reset_task("task1")

        await db.task.create_task("task2", "team_assignee_filter", "Task 2", "Content 2", "pending")
        await db.task.claim_task("task2", "member1")

        # Get in-progress tasks
        claimed_tasks = await db.task.get_tasks_by_assignee("team_assignee_filter", "member1", "in_progress")
        assert len(claimed_tasks) == 1
        assert claimed_tasks[0].task_id == "task2"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_different_members(self, db):
        """Test that tasks are correctly filtered by assignee"""
        await db.team.create_team(
            team_name="team_assignee_multi",
            display_name="Assignee Multi Team",
            leader_member_name="leader1"
        )
        await db.task.create_task("task1", "team_assignee_multi", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "team_assignee_multi", "Task 2", "Content 2", "pending")
        await db.task.claim_task("task1", "member1")
        await db.task.claim_task("task2", "member2")

        tasks_member1 = await db.task.get_tasks_by_assignee("team_assignee_multi", "member1")
        assert len(tasks_member1) == 1
        assert tasks_member1[0].task_id == "task1"

        tasks_member2 = await db.task.get_tasks_by_assignee("team_assignee_multi", "member2")
        assert len(tasks_member2) == 1
        assert tasks_member2[0].task_id == "task2"

        tasks_member3 = await db.task.get_tasks_by_assignee("team_assignee_multi", "member3")
        assert len(tasks_member3) == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_excludes_unclaimed(self, db):
        """Test that unclaimed tasks are not returned"""
        await db.team.create_team(
            team_name="team_assignee_unclaimed",
            display_name="Assignee Unclaimed Team",
            leader_member_name="leader1"
        )
        await db.task.create_task("task1", "team_assignee_unclaimed", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "team_assignee_unclaimed", "Task 2", "Content 2", "pending")
        await db.task.claim_task("task2", "member1")

        tasks = await db.task.get_tasks_by_assignee("team_assignee_unclaimed", "member1")
        assert len(tasks) == 1
        assert tasks[0].task_id == "task2"
        assert tasks[0].assignee == "member1"


class TestSessionTables:
    """Test session-specific table creation and deletion"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_new_database_only_gets_its_own_session_tables(self, db_config):
        """A fresh database must not inherit the tables of unrelated sessions.

        The dynamic model factories register one table set per session id into
        the process-global ``SQLModel.metadata``, and nothing ever removes
        them. Schema creation therefore has to be scoped to the static tables
        plus the bound session: creating everything in the registry would give
        each database the tables of every session the process had ever seen,
        and would make ``initialize()`` slower with every session created.
        """
        seen_suffixes = []
        for index in range(3):
            session_id = f"leak_probe_session_{index}"
            token = set_session_id(session_id)
            database = TeamDatabase(db_config)
            try:
                await database.initialize()
                async with database.engine.begin() as conn:
                    names = set(await conn.run_sync(lambda c: inspect(c).get_table_names()))
            finally:
                await database.close()
                reset_session_id(token)

            suffix = _sanitize_session_id_for_table(session_id)
            seen_suffixes.append(suffix)
            assert f"team_task_{suffix}" in names, f"own session tables missing: {sorted(names)}"
            assert {"team_info", "team_member"} <= names, f"static tables missing: {sorted(names)}"

            foreign = {n for n in names if any(f"_{s}" in n for s in seen_suffixes[:-1])}
            assert not foreign, f"database carries tables of earlier sessions: {sorted(foreign)}"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_cur_session_tables_success(self, db):
        """Test that create_cur_session_tables creates dynamic tables"""
        await db.team.create_team(
            "team_session",
            "Session Team",
            "leader1"
        )
        await db.task.create_task(
            "task1",
            "team_session",
            "Task 1",
            "Content 1",
            "pending"
        )

        task = await db.task.get_task("task1")
        assert task is not None
        assert task.task_id == "task1"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_drop_cur_session_tables_success(self, db_config):
        """Test that drop_cur_session_tables removes dynamic tables"""
        token = set_session_id("test_drop_session")
        database = TeamDatabase(db_config)
        try:
            await database.initialize()

            await database.team.create_team(
                "team_drop",
                "Drop Team",
                "leader1"
            )
            await database.task.create_task(
                "task1",
                "team_drop",
                "Task 1",
                "Content 1",
                "pending"
            )

            task = await database.task.get_task("task1")
            assert task is not None

            await database.drop_cur_session_tables()

            try:
                await database.task.get_task("task1")
                assert False
            except Exception as e:
                assert "no such table" in str(e).lower()

        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_drop_cur_session_tables_allows_same_session_recreate(self, tmp_path):
        """Dropping current session tables should reuse dynamic models on recreate."""
        db_path = tmp_path / "drop_cur_recreate.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        session_id = "cur_session_recreate"
        suffix = _sanitize_session_id_for_table(session_id)
        dynamic_table_names = {
            f"team_task_{suffix}",
            f"team_task_dependency_{suffix}",
            f"team_message_{suffix}",
            f"message_read_status_{suffix}",
        }

        token = set_session_id(session_id)
        try:
            await database.initialize()
            await database.create_cur_session_tables()
            first_models = (
                _get_task_model(),
                _get_task_dependency_model(),
                _get_message_model(),
                _get_message_read_status_model(),
            )

            await database.drop_cur_session_tables()

            async with database.engine.begin() as conn:
                table_names = set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))
            assert dynamic_table_names.isdisjoint(table_names)

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                await database.create_cur_session_tables()
            duplicate_class_warnings = [
                warning
                for warning in caught
                if issubclass(warning.category, SAWarning)
                and "already contains a class with the same class name" in str(warning.message)
            ]
            assert duplicate_class_warnings == []
            assert first_models == (
                _get_task_model(),
                _get_task_dependency_model(),
                _get_message_model(),
                _get_message_read_status_model(),
            )

            async with database.engine.begin() as conn:
                table_names = set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))
            assert dynamic_table_names.issubset(table_names)
        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_and_drop_symmetry(self, db_config):
        """Test that create and drop are symmetric operations"""
        token = set_session_id("test_symmetry_session")
        database = TeamDatabase(db_config)
        try:
            await database.initialize()
            await database.drop_cur_session_tables()
            await database.create_cur_session_tables()

            await database.team.create_team(
                "team_sym",
                "Sym Team",
                "leader1"
            )
            await database.task.create_task(
                "task1",
                "team_sym",
                "Task 1",
                "Content 1",
                "pending"
            )

            task = await database.task.get_task("task1")
            assert task is not None

        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_multiple_sessions_isolated(self, db_config):
        """Test that different sessions have isolated tables"""
        token = set_session_id("session_1")
        database = TeamDatabase(db_config)
        await database.initialize()

        await database.team.create_team(
            "team1",
            "Team 1",
            "leader1"
        )
        await database.task.create_task(
            "task1",
            "team1",
            "Task 1",
            "Content 1",
            "pending"
        )

        task1 = await database.task.get_task("task1")
        assert task1 is not None
        assert task1.task_id == "task1"

        reset_session_id(token)
        token = set_session_id("session_2")
        database2 = TeamDatabase(db_config)
        await database2.initialize()

        await database2.team.create_team(
            "team2",
            "Team 2",
            "leader2"
        )
        await database2.task.create_task(
            "task2",
            "team2",
            "Task 2",
            "Content 2",
            "pending"
        )

        task2 = await database2.task.get_task("task2")
        assert task2 is not None
        assert task2.task_id == "task2"

        task1_in_session2 = await database2.task.get_task("task1")
        assert task1_in_session2 is None

        reset_session_id(token)
        await database2.close()
        await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_create_tables_idempotent(self, db):
        """Test that create_cur_session_tables is idempotent"""
        await db.create_cur_session_tables()
        await db.create_cur_session_tables()

        await db.team.create_team(
            "team_idem",
            "Idem Team",
            "leader1"
        )
        await db.task.create_task(
            "task1",
            "team_idem",
            "Task 1",
            "Content 1",
            "pending"
        )

        task = await db.task.get_task("task1")
        assert task is not None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_drop_tables_idempotent(self, db_config):
        """Test that drop_cur_session_tables is idempotent"""
        token = set_session_id("test_drop_idempotent")
        database = TeamDatabase(db_config)
        try:
            await database.initialize()
            await database.drop_cur_session_tables()
            await database.drop_cur_session_tables()

            await database.create_cur_session_tables()

            await database.team.create_team(
                "team_idemp_drop",
                "Idem Drop Team",
                "leader1"
            )
            await database.task.create_task(
                "task1",
                "team_idemp_drop",
                "Task 1",
                "Content 1",
                "pending"
            )

            task = await database.task.get_task("task1")
            assert task is not None

        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_drop_then_create_same_session(self, db_config):
        """Test that dropping and recreating tables in same session works"""
        token = set_session_id("test_recreate")
        database = TeamDatabase(db_config)
        try:
            await database.initialize()

            await database.team.create_team(
                "team_recreate",
                "Recreate Team",
                "leader1"
            )
            await database.task.create_task(
                "task1",
                "team_recreate",
                "Task 1",
                "Content 1",
                "pending"
            )

            task1 = await database.task.get_task("task1")
            assert task1 is not None

            await database.drop_cur_session_tables()

            try:
                await database.task.get_task("task1")
                assert False
            except Exception as e:
                assert "no such table" in str(e)

            await database.create_cur_session_tables()

            await database.team.create_team(
                "team_recreate2",
                "Recreate Team 2",
                "leader1"
            )
            await database.task.create_task(
                "task2",
                "team_recreate2",
                "Task 2",
                "Content 2",
                "pending"
            )

            task2 = await database.task.get_task("task2")
            assert task2 is not None
            assert task2.task_id == "task2"

        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_drop_without_session_id(self, db_config):
        """Test that drop without session_id in context is safe"""
        token = set_session_id("")
        database = TeamDatabase(db_config)
        try:
            await database.initialize()
            await database.drop_cur_session_tables()
        finally:
            await database.close()
            reset_session_id(token)


class TestDropSessionTablesById:
    """Test drop_session_tables_by_id which works without active session context."""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_drop_session_tables_by_id_success(self, tmp_path):
        """Test that drop_session_tables_by_id removes tables for specific session_id."""
        db_path = tmp_path / "drop_by_id.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        target_session_id = "target_session_drop"
        token = set_session_id(target_session_id)
        try:
            await database.initialize()
            await database.team.create_team(
                "team_drop_by_id",
                "Drop By ID Team",
                "leader1",
            )
            await database.task.create_task(
                "task1",
                "team_drop_by_id",
                "Task 1",
                "Content 1",
                "pending",
            )

            task = await database.task.get_task("task1")
            assert task is not None
            assert task.task_id == "task1"

            # Drop tables using session_id directly (no context needed)
            reset_session_id(token)
            dropped = await database.drop_session_tables_by_id(target_session_id)

            suffix = _sanitize_session_id_for_table(target_session_id)
            assert f"team_task_{suffix}" in dropped
            assert f"team_task_dependency_{suffix}" in dropped
            assert f"team_message_{suffix}" in dropped
            assert f"message_read_status_{suffix}" in dropped

            # Verify tables are gone
            async with database.engine.begin() as conn:
                table_names = sorted(
                    await conn.run_sync(
                        lambda sync_conn: inspect(sync_conn).get_table_names()
                    )
                )
            assert f"team_task_{suffix}" not in table_names

        finally:
            await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_drop_session_tables_by_id_allows_same_session_recreate(self, tmp_path):
        """Dropping by id must reuse dynamic models so the same session can be recreated."""
        db_path = tmp_path / "drop_recreate.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        session_id = "same_session_recreate"
        suffix = _sanitize_session_id_for_table(session_id)
        dynamic_table_names = {
            f"team_task_{suffix}",
            f"team_task_dependency_{suffix}",
            f"team_message_{suffix}",
            f"message_read_status_{suffix}",
        }

        token = set_session_id(session_id)
        try:
            await database.initialize()
            await database.create_cur_session_tables()
            first_models = (
                _get_task_model(),
                _get_task_dependency_model(),
                _get_message_model(),
                _get_message_read_status_model(),
            )
        finally:
            reset_session_id(token)

        try:
            dropped = await database.drop_session_tables_by_id(session_id)
            assert dynamic_table_names.issubset(set(dropped))

            token = set_session_id(session_id)
            try:
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    await database.create_cur_session_tables()
                duplicate_class_warnings = [
                    warning
                    for warning in caught
                    if issubclass(warning.category, SAWarning)
                    and "already contains a class with the same class name" in str(warning.message)
                ]
                assert duplicate_class_warnings == []
                assert first_models == (
                    _get_task_model(),
                    _get_task_dependency_model(),
                    _get_message_model(),
                    _get_message_read_status_model(),
                )
            finally:
                reset_session_id(token)

            async with database.engine.begin() as conn:
                table_names = set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))
            assert dynamic_table_names.issubset(table_names)
        finally:
            await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_drop_session_tables_by_id_without_context(self, tmp_path):
        """Test that drop_session_tables_by_id works without setting session context."""
        db_path = tmp_path / "drop_no_context.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        session_id_a = "session_a_no_ctx"
        session_id_b = "session_b_no_ctx"

        # First, create tables for session_a using context
        token = set_session_id(session_id_a)
        try:
            await database.initialize()
            await database.team.create_team(
                "team_no_ctx",
                "No Context Team",
                "leader1",
            )
            await database.task.create_task(
                "task_a",
                "team_no_ctx",
                "Task A",
                "Content A",
                "pending",
            )
        finally:
            reset_session_id(token)

        # Create tables for session_b using context
        token = set_session_id(session_id_b)
        try:
            await database.create_cur_session_tables()
            await database.task.create_task(
                "task_b",
                "team_no_ctx",
                "Task B",
                "Content B",
                "pending",
            )
        finally:
            reset_session_id(token)

        # Now drop session_a tables WITHOUT setting any context
        dropped_a = await database.drop_session_tables_by_id(session_id_a)
        suffix_a = _sanitize_session_id_for_table(session_id_a)
        assert f"team_task_{suffix_a}" in dropped_a

        # Verify session_a tables are gone, session_b tables still exist
        async with database.engine.begin() as conn:
            table_names = sorted(
                await conn.run_sync(
                    lambda sync_conn: inspect(sync_conn).get_table_names()
                )
            )
        suffix_b = _sanitize_session_id_for_table(session_id_b)
        assert f"team_task_{suffix_a}" not in table_names
        assert f"team_task_{suffix_b}" in table_names

        await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_drop_session_tables_by_id_multiple_sessions(self, tmp_path):
        """Test that only specified session's tables are dropped, others preserved."""
        db_path = tmp_path / "drop_multi_sessions.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        sessions = ["session_x", "session_y", "session_z"]

        try:
            await database.initialize()
            # Create tables for each session
            for sid in sessions:
                token = set_session_id(sid)
                try:
                    await database.create_cur_session_tables()
                    await database.team.create_team(
                        f"team_{sid}",
                        f"Team {sid}",
                        "leader1",
                    )
                    await database.task.create_task(
                        f"task_{sid}",
                        f"team_{sid}",
                        f"Task {sid}",
                        f"Content {sid}",
                        "pending",
                    )
                finally:
                    reset_session_id(token)

            # Drop only session_y tables
            dropped = await database.drop_session_tables_by_id("session_y")
            suffix_y = _sanitize_session_id_for_table("session_y")
            assert f"team_task_{suffix_y}" in dropped

            # Verify session_y tables gone, others preserved
            async with database.engine.begin() as conn:
                table_names = sorted(
                    await conn.run_sync(
                        lambda sync_conn: inspect(sync_conn).get_table_names()
                    )
                )
            suffix_x = _sanitize_session_id_for_table("session_x")
            suffix_z = _sanitize_session_id_for_table("session_z")

            assert f"team_task_{suffix_x}" in table_names
            assert f"team_task_{suffix_y}" not in table_names
            assert f"team_task_{suffix_z}" in table_names

        finally:
            await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_drop_session_tables_by_id_empty_session_id(self, db_config):
        """Test that empty session_id returns empty list without error."""
        database = TeamDatabase(db_config)
        try:
            await database.initialize()
            dropped = await database.drop_session_tables_by_id("")
            assert dropped == []
        finally:
            await database.close()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_drop_session_tables_by_id_nonexistent_tables(self, tmp_path):
        """Test that dropping non-existent session tables returns empty list (idempotent)."""
        db_path = tmp_path / "drop_nonexistent.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        # Set an empty session_id to initialize without creating dynamic tables
        token = set_session_id("")
        try:
            await database.initialize()
            # Drop tables for a session that never existed
            dropped = await database.drop_session_tables_by_id("never_created_session")
            assert dropped == []
        finally:
            await database.close()
            reset_session_id(token)


class TestRuntimeCleanup:
    """Test storage-level runtime cleanup helpers."""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cleanup_all_runtime_state_clears_dynamic_tables_and_static_rows(self, tmp_path):
        """Cleanup should remove all session tables and clear team/member rows."""
        db_path = tmp_path / "runtime_cleanup.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        token = set_session_id("cleanup_session_a")
        try:
            await database.initialize()
            await database.team.create_team(
                "cleanup_team",
                "Cleanup Team",
                "leader1",
            )
            agent_card = AgentCard(name="CleanupAgent").model_dump_json()
            await database.member.create_member(
                member_name="member1",
                team_name="cleanup_team",
                display_name="Member One",
                agent_card=agent_card,
                status="ready",
            )
            await database.task.create_task(
                "task_a",
                "cleanup_team",
                "Task A",
                "Content A",
                "pending",
            )

            reset_session_id(token)
            token = set_session_id("cleanup_session_b")
            await database.create_cur_session_tables()
            await database.task.create_task(
                "task_b",
                "cleanup_team",
                "Task B",
                "Content B",
                "pending",
            )

            await database.session_settings.initialize("cleanup_session_a", {"enabled": True})
            deleted_tables, cleared_tables = await database.cleanup_all_runtime_state()
            assert await database.session_settings.get("cleanup_session_a") is None

            suffix_a = _sanitize_session_id_for_table("cleanup_session_a")
            suffix_b = _sanitize_session_id_for_table("cleanup_session_b")
            assert f"team_task_{suffix_a}" in deleted_tables
            assert f"team_task_{suffix_b}" in deleted_tables
            assert f"team_task_dependency_{suffix_a}" in deleted_tables
            assert f"team_task_dependency_{suffix_b}" in deleted_tables
            assert f"team_message_{suffix_a}" in deleted_tables
            assert f"team_message_{suffix_b}" in deleted_tables
            assert f"message_read_status_{suffix_a}" in deleted_tables
            assert f"message_read_status_{suffix_b}" in deleted_tables
            assert cleared_tables == ["team_session_settings", "team_info", "team_member"]

            async with database.engine.begin() as conn:
                table_names = await conn.run_sync(
                    lambda sync_conn: inspect(sync_conn).get_table_names()
                )
                team_count = (
                    await conn.exec_driver_sql("SELECT COUNT(*) FROM team_info")
                ).scalar_one()
                member_count = (
                    await conn.exec_driver_sql("SELECT COUNT(*) FROM team_member")
                ).scalar_one()

            assert sorted(table_names) == ["team_info", "team_member", "team_session_settings"]
            assert team_count == 0
            assert member_count == 0
        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_force_delete_team_session_cleans_only_current_session(self, tmp_path):
        """Force delete should keep non-current session tables intact."""
        db_path = tmp_path / "force_cleanup.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        database = TeamDatabase(config)
        token = set_session_id("force_cleanup_a")
        try:
            await database.initialize()
            await database.team.create_team(
                "cleanup_team",
                "Cleanup Team",
                "leader1",
            )
            await database.task.create_task(
                "task_a",
                "cleanup_team",
                "Task A",
                "Content A",
                "pending",
            )

            reset_session_id(token)
            token = set_session_id("force_cleanup_b")
            await database.create_cur_session_tables()
            await database.task.create_task(
                "task_b",
                "cleanup_team",
                "Task B",
                "Content B",
                "pending",
            )

            assert await database.force_delete_team_session("cleanup_team") is True

            async with database.engine.begin() as conn:
                table_names = sorted(
                    await conn.run_sync(
                        lambda sync_conn: inspect(sync_conn).get_table_names()
                    )
                )
                team_count = (
                    await conn.exec_driver_sql("SELECT COUNT(*) FROM team_info")
                ).scalar_one()
                member_count = (
                    await conn.exec_driver_sql("SELECT COUNT(*) FROM team_member")
                ).scalar_one()

            suffix_a = _sanitize_session_id_for_table("force_cleanup_a")
            suffix_b = _sanitize_session_id_for_table("force_cleanup_b")
            assert "team_info" in table_names
            assert "team_member" in table_names
            assert f"team_task_{suffix_b}" not in table_names
            assert f"team_task_dependency_{suffix_b}" not in table_names
            assert f"team_message_{suffix_b}" not in table_names
            assert f"message_read_status_{suffix_b}" not in table_names
            assert f"team_task_{suffix_a}" in table_names
            assert f"team_task_dependency_{suffix_a}" in table_names
            assert f"team_message_{suffix_a}" in table_names
            assert f"message_read_status_{suffix_a}" in table_names
            assert team_count == 0
            assert member_count == 0
        finally:
            await database.close()
            reset_session_id(token)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_force_delete_team_session_removes_current_session_worktrees(self, tmp_path):
        """Force delete should remove the current session's managed worktree root."""
        db_path = tmp_path / "force_cleanup_worktree.db"
        config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=str(db_path),
        )
        configure_openjiuwen_home(tmp_path / "openjiuwen-home")
        database = TeamDatabase(config)
        token = set_session_id("force_cleanup_worktree")
        worktree_root = team_session_worktrees_dir("cleanup_team", "force_cleanup_worktree")
        worktree_path = worktree_root / "agent-cleanup-team-dev-abcdef1234"
        worktree_path.mkdir(parents=True)
        (worktree_path / "file.txt").write_text("content", encoding="utf-8")
        try:
            await database.initialize()
            await database.team.create_team(
                "cleanup_team",
                "Cleanup Team",
                "leader1",
            )

            assert await database.force_delete_team_session("cleanup_team") is True

            assert not worktree_root.exists()
        finally:
            await database.close()
            reset_session_id(token)
            reset_openjiuwen_home()


# ---------------------------------------------------------------------------
# Dependency-graph primitive coverage (mutate_dependency_graph,
# _terminate_task_in_session, status refresh).
#
# New tests use plain pytest function style; older sections retain their
# class-based layout to keep diff churn focused.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mutate_dependency_graph_atomic_with_cycle(db):
    """A batch that closes a cycle is rejected and rolled back as one unit.

    No edge from the batch survives — the dependency table looks identical
    to the pre-call state.
    """
    await db.team.create_team(team_name="team_atomic_cycle", display_name="T", leader_member_name="leader")
    for tid in ("A", "B", "C"):
        await db.task.create_task(tid, "team_atomic_cycle", tid, "content", "pending")
    pre_result = await db.task.mutate_dependency_graph(
        team_name="team_atomic_cycle",
        add_edges=[("A", "B")],
    )
    assert pre_result.ok is True

    # Batch: B -> C, C -> A (the second edge closes A -> B -> C -> A).
    result = await db.task.mutate_dependency_graph(
        team_name="team_atomic_cycle",
        add_edges=[("B", "C"), ("C", "A")],
    )
    assert result.ok is False
    assert "Circular dependency" in result.reason

    deps_b = await db.task.get_task_dependencies("B")
    deps_c = await db.task.get_task_dependencies("C")
    assert deps_b == []
    assert deps_c == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mutate_dependency_graph_refreshes_downstream(db):
    """Adding a single edge flips the source from PENDING to BLOCKED."""
    await db.team.create_team(team_name="team_refresh", display_name="T", leader_member_name="leader")
    await db.task.create_task("upstream", "team_refresh", "U", "c", "pending")
    await db.task.create_task("downstream", "team_refresh", "D", "c", "pending")

    result = await db.task.mutate_dependency_graph(
        team_name="team_refresh",
        add_edges=[("downstream", "upstream")],
    )
    assert result.ok is True
    refreshed_ids = {t.task_id for t in result.refreshed_tasks}
    assert "downstream" in refreshed_ids

    downstream = await db.task.get_task("downstream")
    assert downstream.status == "blocked"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_task_resolves_outgoing_edges_and_unblocks_downstream(db):
    """Cancelling A flips B (which depended on A) from BLOCKED to PENDING.

    Regression guard for the prior bug: cancel_task left dependent tasks
    stuck in BLOCKED forever because the outgoing edge was never resolved.
    """
    await db.team.create_team(team_name="team_cancel_unblock", display_name="T", leader_member_name="leader")
    await db.task.create_task("A", "team_cancel_unblock", "A", "c", "pending")
    await db.task.create_task("B", "team_cancel_unblock", "B", "c", "pending")
    await db.task.mutate_dependency_graph(team_name="team_cancel_unblock", add_edges=[("B", "A")])
    assert (await db.task.get_task("B")).status == "blocked"

    result = await db.task.cancel_task("A")
    assert result is not None
    unblocked_ids = {t.task_id for t in result["unblocked_tasks"]}
    assert "B" in unblocked_ids

    a = await db.task.get_task("A")
    b = await db.task.get_task("B")
    assert a.status == "cancelled"
    assert b.status == "pending"

    deps_b = await db.task.get_task_dependencies("B")
    assert all(d.resolved for d in deps_b)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_all_tasks_does_not_resurrect_terminal_tasks(db):
    """Bulk cancel along a chain (A -> B -> C) leaves every task CANCELLED.

    Even though resolving A's outgoing edge would normally unblock B, B
    itself is also being cancelled in the same call. The refresh
    primitive is gated on PENDING/BLOCKED, so CANCELLED tasks are never
    rolled back to PENDING.
    """
    await db.team.create_team(team_name="team_cancel_chain", display_name="T", leader_member_name="leader")
    for tid in ("A", "B", "C"):
        await db.task.create_task(tid, "team_cancel_chain", tid, "c", "pending")
    await db.task.mutate_dependency_graph(
        team_name="team_cancel_chain",
        add_edges=[("B", "A"), ("C", "B")],
    )

    result = await db.task.cancel_all_tasks("team_cancel_chain")
    cancelled_ids = {t.task_id for t in result["cancelled_tasks"]}
    assert cancelled_ids == {"A", "B", "C"}

    for tid in ("A", "B", "C"):
        task = await db.task.get_task(tid)
        assert task.status == "cancelled"

    unblocked_ids = {t.task_id for t in result["unblocked_tasks"]}
    assert unblocked_ids.isdisjoint(cancelled_ids)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_mutate_dependency_graph_rejects_terminal_target(db):
    """Adding an edge whose source is already IN_PROGRESS is rejected.

    The IN_PROGRESS task is mid-execution; silently re-blocking it would
    surprise the assignee. Same protection applies to terminal statuses.
    """
    await db.team.create_team(team_name="team_reject_terminal", display_name="T", leader_member_name="leader")
    await db.task.create_task("upstream", "team_reject_terminal", "U", "c", "pending")
    await db.task.create_task("claimed_task", "team_reject_terminal", "C", "c", "pending")
    await db.member.create_member(
        member_name="m1",
        team_name="team_reject_terminal",
        display_name="m1",
        agent_card="{}",
        status="ready",
    )
    await db.task.claim_task("claimed_task", "m1")

    result = await db.task.mutate_dependency_graph(
        team_name="team_reject_terminal",
        add_edges=[("claimed_task", "upstream")],
    )
    assert result.ok is False
    assert "in_progress" in result.reason


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_edge_to_upstream_completed_after_validation_is_born_resolved(db):
    """An edge whose upstream completes between the validation read and the
    edge insert is born ``resolved=True``.

    Regression for the concurrent add-edge / complete-upstream race: the
    plain SELECT in ``_load_endpoints_and_validate`` may read the upstream
    as still executing; the upstream then commits a terminal transition
    whose dependency scan sees no edge yet (so it resolves nothing for the
    downstream); the edge insert then wrote ``resolved=False`` from the
    stale read, leaving the downstream permanently ``BLOCKED`` — the
    completion event that should have unblocked it had already fired.

    ``_apply_new_edges`` now re-reads the upstream status under
    ``SELECT ... FOR UPDATE`` so ``resolved`` reflects the upstream's
    *current* terminal status at insert time. This test fakes the
    interleaving by flipping the upstream to terminal inside the same
    transaction, between the validation read and the edge insert — the
    property under test is "the insert uses a fresh upstream status, not
    the stale validation snapshot".
    """
    from sqlalchemy import update as sql_update

    from openjiuwen.agent_teams.tools.database.task_dao import (
        _apply_new_edges,
        _check_cycle_and_compute_new_edges,
        _load_endpoints_and_validate,
    )
    from openjiuwen.agent_teams.tools.models import _get_task_model

    await db.team.create_team(team_name="team_race", display_name="Race", leader_member_name="leader")
    await db.task.create_task("A", "team_race", "A", "c", "in_progress")
    await db.task.create_task("B", "team_race", "B", "c", "pending")

    async with db.sessions.write() as session:
        # Validation read: upstream A is still IN_PROGRESS.
        endpoint_tasks = await _load_endpoints_and_validate(session, [("B", "A")])
        assert endpoint_tasks["A"].status == "in_progress"

        # The upstream completes between the validation read and the edge
        # insert — the concurrent terminal transition whose dep scan sees
        # no edge yet, so it resolves nothing for B. ``synchronize_session``
        # is disabled so the validation-time ORM object in
        # ``endpoint_tasks`` stays stale (as it would in the real race,
        # where the commit happens in a *different* session that this
        # session's identity map never learns about); the DB now holds
        # ``completed``.
        team_task_model = _get_task_model()
        await session.execute(
            sql_update(team_task_model)
            .where(team_task_model.task_id == "A")
            .values(status="completed"),
            execution_options={"synchronize_session": False},
        )

        new_edge_set = await _check_cycle_and_compute_new_edges(session, "team_race", [("B", "A")])
        await _apply_new_edges(session, "team_race", new_edge_set, endpoint_tasks)
        await session.commit()

    deps_b = await db.task.get_task_dependencies("B")
    assert len(deps_b) == 1
    assert deps_b[0].resolved is True, (
        "edge to an upstream that completed between validation and insert "
        "must be born resolved, not stale-blocked"
    )

    b = await db.task.get_task("B")
    assert b.status == "pending", "B must not be left BLOCKED by a stale upstream read"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_edge_to_downstream_claimed_after_validation_is_rejected(db):
    """An edge whose downstream is claimed between the validation read and
    the edge insert is rejected, not silently inserted.

    Regression for the concurrent add-edge / claim-downstream race (issue
    #115 review round 16): ``_load_endpoints_and_validate`` reads the
    downstream as ``PENDING`` and passes validation; a member then claims
    it (``PENDING → IN_PROGRESS``) before ``_apply_new_edges`` acquires its
    row lock. Inserting the edge anyway would leave the executing task with
    an unsatisfied dependency — ``_refresh_status_in_session`` skips
    non-``PENDING``/``BLOCKED`` rows, so the just-inserted unresolved edge
    never flips the now-``IN_PROGRESS`` downstream to ``BLOCKED``, and the
    task runs without its prerequisite met.

    ``_apply_new_edges`` now re-reads the downstream status under the same
    ``SELECT ... FOR UPDATE`` that guards the upstream and raises
    ``_MutationFailure`` when it has entered
    ``TASK_DEPENDENCY_REJECT_STATUSES``. This test fakes the interleaving
    by flipping the downstream to ``IN_PROGRESS`` in a *separate committed
    transaction* between the validation read and the edge insert — the
    property under test is "the insert rejects when the downstream has
    been claimed, instead of silently leaving an executing task with an
    unsatisfied dependency". ``expire_on_commit=False`` (``engine.py``)
    keeps the validation-time ORM snapshot readable after the validation
    session commits.
    """
    from sqlalchemy import update as sql_update

    from openjiuwen.agent_teams.tools.database.task_dao import (
        _MutationFailure,
        _apply_new_edges,
        _check_cycle_and_compute_new_edges,
        _load_endpoints_and_validate,
    )
    from openjiuwen.agent_teams.tools.models import _get_task_model

    await db.team.create_team(
        team_name="team_downstream_race", display_name="Race", leader_member_name="leader"
    )
    await db.task.create_task("A", "team_downstream_race", "A", "c", "in_progress")
    await db.task.create_task("B", "team_downstream_race", "B", "c", "pending")

    # Step 1 — validation read (session 1): downstream B is PENDING, passes
    # the TASK_DEPENDENCY_REJECT_STATUSES check.
    async with db.sessions.write() as session:
        endpoint_tasks = await _load_endpoints_and_validate(session, [("B", "A")])
        assert endpoint_tasks["B"].status == "pending"

    # Step 2 — the concurrent claim (session 2, committed): a member calls
    # claim_task(B) which CAS-flips B PENDING → IN_PROGRESS. This is the
    # race window between _load_endpoints_and_validate and
    # _apply_new_edges. The commit lands before the edge-insert session
    # opens, so the FOR UPDATE read in step 3 sees the live IN_PROGRESS.
    async with db.sessions.write() as claim_session:
        team_task_model = _get_task_model()
        await claim_session.execute(
            sql_update(team_task_model)
            .where(team_task_model.task_id == "B")
            .values(status="in_progress"),
            execution_options={"synchronize_session": False},
        )
        await claim_session.commit()

    # Step 3 — edge insert (session 3): _apply_new_edges locks both
    # endpoints, re-reads B as IN_PROGRESS under the FOR UPDATE, and
    # rejects the mutation instead of birthing an unresolved edge into an
    # executing task.
    async with db.sessions.write() as session:
        new_edge_set = await _check_cycle_and_compute_new_edges(
            session, "team_downstream_race", [("B", "A")]
        )
        with pytest.raises(_MutationFailure, match="changed concurrently"):
            await _apply_new_edges(session, "team_downstream_race", new_edge_set, endpoint_tasks)

    # No edge was inserted — the mutation was rejected before the insert.
    deps_b = await db.task.get_task_dependencies("B")
    assert deps_b == [], (
        "edge to a downstream that was claimed between validation and insert "
        "must not be persisted"
    )

    # B's concurrent claim stands (committed by session 2, untouched by the
    # rolled-back session 3).
    b = await db.task.get_task("B")
    assert b.status == "in_progress", "B's concurrent claim must stand"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_has_unread_messages_honors_include_broadcast(db) -> None:
    """has_unread_messages gates broadcasts behind the include_broadcast flag."""
    await db.team.create_team(team_name="t1", display_name="T1", leader_member_name="leader")
    await db.member.create_member(
        member_name="leader",
        team_name="t1",
        display_name="leader",
        agent_card=AgentCard().model_dump_json(),
        status="ready",
    )
    await db.member.create_member(
        member_name="dev",
        team_name="t1",
        display_name="dev",
        agent_card=AgentCard().model_dump_json(),
        status="ready",
    )

    # No messages → nothing unread.
    assert await db.message.has_unread_messages("t1") is False

    # Unread broadcast: counted by default, excluded on request.
    await db.message.create_message(
        message_id="b1",
        team_name="t1",
        from_member_name="leader",
        content="hi",
        broadcast=True,
    )
    assert await db.message.has_unread_messages("t1") is True
    assert await db.message.has_unread_messages("t1", include_broadcast=False) is False

    # Unread direct message: counted under both settings.
    await db.message.create_message(
        message_id="d1",
        team_name="t1",
        from_member_name="leader",
        content="ping",
        to_member_name="dev",
    )
    assert await db.message.has_unread_messages("t1", include_broadcast=False) is True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_has_unread_messages_ignores_recipients_without_a_member_row(db) -> None:
    """A direct row to a non-member (temp reviewer) can never be read, so it must not block completion."""
    await db.team.create_team(team_name="t1", display_name="T1", leader_member_name="leader")
    for name, status in (("leader", "ready"), ("retired", "shut_down")):
        await db.member.create_member(
            member_name=name,
            team_name="t1",
            display_name=name,
            agent_card=AgentCard().model_dump_json(),
            status=status,
        )
    await db.message.create_message(
        message_id="to-reviewer",
        team_name="t1",
        from_member_name="leader",
        content="",
        to_member_name="verifier_1",
    )
    await db.message.create_message(
        message_id="to-retired",
        team_name="t1",
        from_member_name="leader",
        content="bye",
        to_member_name="retired",
    )

    # Nobody can mark the reviewer's row read, and it no longer counts.
    assert await db.message.mark_message_read("to-reviewer", "verifier_1") is False
    assert await db.message.has_unread_messages("t1") is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_member_status_invalid_transition_returns_false(db):
    """The guarded CAS update rejects an illegal member-status transition."""
    await db.team.create_team(team_name="team_inv", display_name="T", leader_member_name="l")
    await db.member.create_member(
        member_name="m1",
        team_name="team_inv",
        display_name="M1",
        agent_card=AgentCard(name="A").model_dump_json(),
        status="ready",
    )
    # ready -> unstarted is not a legal MemberStatus transition.
    assert await db.member.update_member_status("m1", "team_inv", "unstarted") is False
    member = await db.member.get_member("m1", "team_inv")
    assert member.status == "ready"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_member_execution_status_invalid_transition_rejected(db):
    """The guarded CAS update rejects an illegal execution-status transition."""
    await db.team.create_team(team_name="team_inv2", display_name="T", leader_member_name="l")
    await db.member.create_member(
        member_name="m1",
        team_name="team_inv2",
        display_name="M1",
        agent_card=AgentCard(name="A").model_dump_json(),
        status="ready",
        execution_status="idle",
    )
    # idle -> running skips the mandatory starting step; not a legal transition.
    result = await db.member.update_member_execution_status("m1", "team_inv2", "running")
    assert result is MemberExecutionUpdateResult.REJECTED
    member = await db.member.get_member("m1", "team_inv2")
    assert member.execution_status == "idle"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_member_execution_status_late_duplicate_starting_skipped(db):
    """A late duplicate round-start STARTING is SKIPPED with the row untouched.

    The racing writer already moved the member past IDLE, so the CAS guard
    drops the duplicate STARTING — but the member is legitimately active, so
    the caller learns nothing was written rather than seeing a failure.
    """
    await db.team.create_team(team_name="team_skip", display_name="T", leader_member_name="l")
    await db.member.create_member(
        member_name="m1",
        team_name="team_skip",
        display_name="M1",
        agent_card=AgentCard(name="A").model_dump_json(),
        status="ready",
        execution_status="idle",
    )
    result = await db.member.update_member_execution_status("m1", "team_skip", "starting")
    assert result is MemberExecutionUpdateResult.UPDATED
    result = await db.member.update_member_execution_status("m1", "team_skip", "running")
    assert result is MemberExecutionUpdateResult.UPDATED

    result = await db.member.update_member_execution_status("m1", "team_skip", "starting")
    assert result is MemberExecutionUpdateResult.SKIPPED
    member = await db.member.get_member("m1", "team_skip")
    assert member.execution_status == "running"

    await db.member.create_member(
        member_name="m2",
        team_name="team_skip",
        display_name="M2",
        agent_card=AgentCard(name="A").model_dump_json(),
        status="ready",
        execution_status="idle",
    )
    result = await db.member.update_member_execution_status("m2", "team_skip", "starting")
    assert result is MemberExecutionUpdateResult.UPDATED
    result = await db.member.update_member_execution_status("m2", "team_skip", "starting")
    assert result is MemberExecutionUpdateResult.SKIPPED
    member = await db.member.get_member("m2", "team_skip")
    assert member.execution_status == "starting"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_message_table_uses_composite_indexes(db):
    """A fresh session message table carries the A1/A2 composite index scheme."""
    from sqlalchemy import text

    async with db.read_session_local() as session:
        rows = (
            await session.execute(
                text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'team_message_%'")
            )
        ).scalars().all()
    names = set(rows)
    assert any(n.endswith("_inbox") for n in names), names
    assert any(n.endswith("_bcast_ts") for n in names), names
    # A1/A2 dropped these single-column indexes.
    for suffix in ("_team_name", "_to_member_name", "_timestamp", "_broadcast", "_is_read"):
        assert not any(n.endswith(suffix) for n in names), f"unexpected index *{suffix}: {names}"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_dynamic_index_migration_rewrites_legacy_message_table(db):
    """The index migration drops legacy single-column indexes for the composites."""
    from openjiuwen.agent_teams.tools.database.engine import _ensure_dynamic_table_indexes

    table = "team_message_legacy00"
    legacy_cols = ("team_name", "to_member_name", "timestamp", "broadcast", "is_read")
    async with db.engine.begin() as conn:
        await conn.exec_driver_sql(
            f"CREATE TABLE {table} (message_id TEXT PRIMARY KEY, team_name TEXT, "
            f"to_member_name TEXT, timestamp INTEGER, broadcast INTEGER, is_read INTEGER)"
        )
        for col in legacy_cols:
            await conn.exec_driver_sql(f"CREATE INDEX ix_{table}_{col} ON {table} ({col})")

        await conn.run_sync(_ensure_dynamic_table_indexes, ["team_message_legacy00"], {"team_message_legacy00"})

        names = set(
            (
                await conn.exec_driver_sql(
                    f"SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='{table}'"
                )
            ).scalars().all()
        )
    assert f"ix_{table}_inbox" in names
    assert f"ix_{table}_bcast_ts" in names
    for col in legacy_cols:
        assert f"ix_{table}_{col}" not in names


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_table_uses_assignee_status_composite_index(db):
    """A fresh session task table carries the D4 index scheme."""
    from sqlalchemy import text

    async with db.read_session_local() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name LIKE 'team_task_%' AND tbl_name NOT LIKE 'team_task_dependency_%'"
                )
            )
        ).scalars().all()
    names = set(rows)
    assert any(n.endswith("_assignee_status") for n in names), names
    assert any(n.endswith("_status") and not n.endswith("_assignee_status") for n in names), names
    # Dropped: team_name (A1), standalone assignee (folded), dead updated_at.
    for suffix in ("_team_name", "_updated_at"):
        assert not any(n.endswith(suffix) for n in names), f"unexpected index *{suffix}: {names}"
    assert not any(n.endswith("_assignee") and not n.endswith("_assignee_status") for n in names), names


@pytest.mark.asyncio
@pytest.mark.level0
async def test_dynamic_index_migration_rewrites_legacy_task_table(db):
    """The index migration folds task assignee into a composite and drops updated_at."""
    from openjiuwen.agent_teams.tools.database.engine import _ensure_dynamic_table_indexes

    table = "team_task_legacy00"
    async with db.engine.begin() as conn:
        await conn.exec_driver_sql(
            f"CREATE TABLE {table} (task_id TEXT PRIMARY KEY, team_name TEXT, "
            f"status TEXT, assignee TEXT, updated_at INTEGER)"
        )
        for col in ("team_name", "status", "assignee", "updated_at"):
            await conn.exec_driver_sql(f"CREATE INDEX ix_{table}_{col} ON {table} ({col})")

        await conn.run_sync(_ensure_dynamic_table_indexes, ["team_task_legacy00"], {"team_task_legacy00"})

        names = set(
            (
                await conn.exec_driver_sql(
                    f"SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='{table}'"
                )
            ).scalars().all()
        )
    assert f"ix_{table}_assignee_status" in names
    assert f"ix_{table}_status" in names
    for col in ("team_name", "assignee", "updated_at"):
        assert f"ix_{table}_{col}" not in names


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reset_paused_member_execution_status_updates_only_targeted_active_rows(db: TeamDatabase) -> None:
    """One pause cleanup leaves active and untargeted members unchanged."""
    team_name = "pause_cleanup"
    await db.team.create_team(
        team_name=team_name,
        display_name="Pause Cleanup",
        leader_member_name="leader",
    )
    agent_card = AgentCard(name="TestAgent").model_dump_json()
    cases = (
        ("paused_running", "paused", "running"),
        ("paused_idle", "paused", "idle"),
        ("busy_running", "busy", "running"),
        ("paused_excluded", "paused", "running"),
        ("paused_null", "paused", None),
    )
    for member_name, status, execution_status in cases:
        await db.member.create_member(
            member_name=member_name,
            team_name=team_name,
            display_name=member_name,
            agent_card=agent_card,
            status=status,
            execution_status=execution_status,
        )

    assert await db.member.reset_paused_member_execution_status(team_name, ()) == 0
    updated = await db.member.reset_paused_member_execution_status(
        team_name,
        ("paused_running", "paused_idle", "busy_running", "paused_null"),
    )

    assert updated == 2
    members = {member.member_name: member for member in await db.member.get_team_members(team_name)}
    assert members["paused_running"].execution_status == "idle"
    assert members["paused_idle"].execution_status == "idle"
    assert members["busy_running"].execution_status == "running"
    assert members["paused_excluded"].execution_status == "running"
    assert members["paused_null"].execution_status == "idle"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cold_recovery_sql_resets_execution_and_claims_only_observed_members(db: TeamDatabase) -> None:
    """Cold recovery resets stale rounds and rejects changed or departed teammates."""
    from openjiuwen.agent_teams.schema.status import MemberStatus

    team_name = "cold_recovery"
    await db.team.create_team(
        team_name=team_name,
        display_name="Cold Recovery",
        leader_member_name="leader",
    )
    agent_card = AgentCard(name="TestAgent").model_dump_json()
    cases = (
        ("leader", "ready", "running"),
        ("ready_member", "ready", "running"),
        ("busy_member", "busy", "running"),
        ("departed", "shutdown_requested", "running"),
        ("untargeted", "ready", "running"),
    )
    for member_name, status, execution_status in cases:
        await db.member.create_member(
            member_name=member_name,
            team_name=team_name,
            display_name=member_name,
            agent_card=agent_card,
            status=status,
            execution_status=execution_status,
        )

    assert await db.member.reset_cold_recovery_execution_status(team_name, ("leader",)) == 1
    assert await db.member.claim_member_restart("ready_member", team_name, MemberStatus.READY)
    assert not await db.member.claim_member_restart("busy_member", team_name, MemberStatus.READY)
    assert await db.member.claim_member_restart("busy_member", team_name, MemberStatus.BUSY)
    assert not await db.member.claim_member_restart("departed", team_name, MemberStatus.SHUTDOWN_REQUESTED)

    members = {member.member_name: member for member in await db.member.get_team_members(team_name)}
    assert members["leader"].execution_status == "idle"
    assert members["ready_member"].status == "restarting"
    assert members["ready_member"].execution_status == "idle"
    assert members["busy_member"].status == "restarting"
    assert members["busy_member"].execution_status == "idle"
    assert members["departed"].status == "shutdown_requested"
    assert members["departed"].execution_status == "running"
    assert members["untargeted"].execution_status == "running"
