# SPDX-License-Identifier: Apache-2.0
"""Every table of the SQLite store, for its queries (ADR-0057).

The migrations in ``ilmar.adapters.sqlite`` create the tables, with their checks and triggers.
This file only describes the result; ``tests/unit/test_sqlite_tables.py`` compares the two.
"""

from __future__ import annotations

from sqlalchemy import Column, Integer, MetaData, Table, Text

METADATA = MetaData()

EXECUTIONS = Table(
    "executions",
    METADATA,
    Column("id", Text, primary_key=True),
    Column("task_provider", Text, nullable=False),
    Column("task_key", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("is_terminal", Integer, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("version", Integer, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("branch", Text),
    Column("change_request_url", Text),
    Column("last_error", Text),
    Column("base_revision", Text),
    Column("candidate_revision", Text),
    Column("retry_not_before", Text),
)
TRANSITIONS = Table(
    "transitions",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("execution_id", Text, nullable=False),
    Column("from_state", Text),
    Column("to_state", Text, nullable=False),
    Column("at", Text, nullable=False),
    Column("reason", Text, nullable=False),
)
EVIDENCE = Table(
    "evidence",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("execution_id", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("recorded_at", Text, nullable=False),
    Column("digest", Text, nullable=False),
    Column("record", Text, nullable=False),
)
OWNER = Table(
    "owner",
    METADATA,
    Column("id", Integer, primary_key=True),
    Column("instance_id", Text, nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("claimed_at", Text, nullable=False),
)
OWNER_HISTORY = Table(
    "owner_history",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("instance_id", Text, nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("claimed_at", Text, nullable=False),
)
RESOURCES = Table(
    "resources",
    METADATA,
    Column("key", Text, primary_key=True),
    Column("execution_id", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("owner_token", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("identity", Text),
    Column("note", Text, nullable=False),
    Column("rowid", Integer, system=True),  # SQLite's own: the order of insertion
)
LEDGER_EVENTS = Table(
    "ledger_events",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("subject", Text, nullable=False),
    Column("key", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("at", Text, nullable=False),
    Column("note", Text, nullable=False),
)
EVENTS = Table(
    "events",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("execution_id", Text),
    Column("type", Text, nullable=False),
    Column("line", Text, nullable=False),
)
OPERATIONS = Table(
    "operations",
    METADATA,
    Column("key", Text, primary_key=True),
    Column("execution_id", Text),
    Column("attempt", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("epoch", Integer, nullable=False),
    Column("version", Integer, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("intent", Text, nullable=False),
    Column("result", Text, nullable=False),
    Column("note", Text, nullable=False),
    Column("rowid", Integer, system=True),  # SQLite's own: the order of insertion
)
BUDGET_LEDGER = Table(
    "budget_ledger",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("execution_id", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("amount_micros", Integer, nullable=False),
    Column("at", Text, nullable=False),
    Column("day", Text, nullable=False),
    Column("month", Text, nullable=False),
)
SUSPENSION = Table(
    "suspension",
    METADATA,
    Column("id", Integer, primary_key=True),
    Column("reason", Text, nullable=False),
    Column("since", Text, nullable=False),
    Column("detail", Text, nullable=False),
)
TRIAL_AUTHORIZATION = Table(
    "trial_authorization",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("terms", Text, nullable=False),
    Column("authorized_at", Text, nullable=False),
    Column("authorized_by", Text, nullable=False),
    Column("revoked_at", Text),
    Column("revoked_by", Text),
)
GATE_RECORD = Table(
    "gate_record",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("mode", Text, nullable=False),
    Column("evidence", Text, nullable=False),
    Column("recorded_at", Text, nullable=False),
    Column("recorded_by", Text, nullable=False),
    Column("revoked_at", Text),
    Column("revoked_by", Text),
)
GATE_REVIEW = Table(
    "gate_review",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("gate_seq", Integer, nullable=False),
    Column("reviewed_at", Text, nullable=False),
    Column("reviewed_by", Text, nullable=False),
)
SPENDING_LEDGER = Table(
    "spending_ledger",
    METADATA,
    Column("seq", Integer, primary_key=True),
    Column("execution_id", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("amount_micros", Integer, nullable=False),
    Column("at", Text, nullable=False),
)
