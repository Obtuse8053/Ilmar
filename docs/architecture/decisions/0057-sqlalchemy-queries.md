# ADR-0057: Database queries are written with SQLAlchemy

- Status: Accepted (2027-01-02, maintainer approval on PR #391)
- Date: 2027-01-02
- Sources: none external; three experiments, below · Findings: none
- Issues: none
- Builds on ADR-0003 (an adapter may have a dependency, as an extra), ADR-0005, ADR-0020 and
  ADR-0055.

## Context and problem

The SQLite store writes its queries as text. Fifteen of them are put together from pieces, such as a
list of columns, and each needs a comment that turns off the check for SQL injection. They are safe
today, but the check can no longer tell a safe one from a mistake. The maintainer wants queries
written with SQLAlchemy, here and in every Python repository that Ilmar builds.

Three experiments on 2027-01-02, with those fifteen queries and SQLAlchemy 2.0.59:

| Way | One query | A recovery test that reads a lot |
| --- | --- | --- |
| Text, as today | 0.02 ms | 13 s |
| SQLAlchemy translates the statement at each use | 0.3 ms | 37 s |
| SQLAlchemy's own engine and connection | 0.2 ms | 37 s |
| SQLAlchemy translates each statement once | 0.02 ms | 16 s |

The engine has a second problem. When it first connects, it rolls back what is open on the
connection. An engine made in the middle of a transaction therefore undid it.

## Considered options

1. **Keep the text, with a reason next to each comment.** No dependency, but the check stays off.
2. **SQLAlchemy's engine and connection.** The usual way, but slower, and it takes over the
   transactions and the errors that the journal and the fencing rely on (ADR-0020).
3. **SQLAlchemy for the statements, `sqlite3` to run them.** **Chosen.**

## Decision

### 1. In the SQLite store

- A module next to the store names its tables and columns. Every `SELECT`, `INSERT`, `UPDATE`
  and `DELETE` is an expression on them. Each is translated to SQL once and then reused.
- `sqlite3` still opens the database and runs everything. Transactions, locks, errors and the
  database format do not change.
- The migrations, their triggers and every `PRAGMA` stay SQL text. Databases in use were made by
  exactly that text, and SQLAlchemy has no triggers.
- This is done in steps, and each step keeps the store's tests as they are.

### 2. The dependency

- SQLAlchemy 2.0 (MIT) is the extra `ilmar[sqlite]`. The core still has no dependency (ADR-0003).
- It brings `typing_extensions` (PSF-2.0) and, on most systems, `greenlet` (MIT and PSF-2.0). The
  licence check accepts all three.
- A machine that runs Ilmar needs it for the Python that Ilmar runs with, **before** the first
  version that uses it is installed. So do the images in which Ilmar's own code is changed and
  checked, and the locked packages of the manual live workflows.

### 3. In every Python repository

The instructions for Python (ADR-0055) say that database queries are written with SQLAlchemy and not
as SQL text, and that migrations and triggers may be SQL. A repository's own instructions still win.

## Consequences

- Good: no value or name can slip into a query as text, and the check for it is on everywhere.
- Good: a wrong column name fails when the store is loaded, not when the query first runs.
- Bad: the first dependency of a part that every installation uses. It has to be updated and watched.
- Bad: starting Ilmar takes about 0.2 seconds longer.
- Bad: the columns are written twice, in the migrations and in the tables.

## Revisit when

- Another database than SQLite is needed: then look at the engine again.
- SQLAlchemy 2.0 is no longer maintained.
