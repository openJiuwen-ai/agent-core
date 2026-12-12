---
id: B_20261211_1651_meeting-mysql-longtext
title: Widen meeting text columns on MySQL and MariaDB
type: B
author: Chu Phan Hien
author_email: hienchuphan@gmail.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/tools/models.py
- tests/unit_tests/agent_teams/test_database.py
- tests/unit_tests/agent_teams/test_meeting_publication_ids.py
designs: []
design_note: Targeted storage fix covered by the existing agent teams schema spec.
---

# Widen meeting text columns on MySQL and MariaDB

## Failure and impact

Serialized addressed member names can exceed `VARCHAR(255)`. Queued content,
speech text, group mention lists, and multicast routing metadata can exceed
the 65,535-byte `TEXT` limit. Strict server modes reject oversized values.
Truncated payloads can fail JSON decoding or source-content comparisons.

## Fix

New meeting and speech request tables use the existing `LONGTEXT` variant
for these five columns on MySQL and MariaDB. The pre-merge fix applies at
table creation.

[Current schema contract](../../specs/agent_teams/S_12_schema-data-models.md#meeting-text-storage) · [PR #2574](https://github.com/openJiuwen-ai/agent-core/pull/2574)

## Regression coverage

The database tests check generated column types on MySQL, MariaDB, and SQLite.
Queue tests read back large group mention and multicast recipient lists from
SQLite storage.
