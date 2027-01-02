# ADR-0057: Every Python project uses SQLAlchemy and Alembic for its database, Ilmar too

- Status: Accepted (2027-01-02, maintainer approval on PR #391)
- Date: 2027-01-02
- Sources: none external; the experiments below · Findings: none
- Issues: none
- Builds on ADR-0003 (an adapter may have a dependency, as an extra), ADR-0005, ADR-0020, ADR-0024
  and ADR-0055.

## Context and problem

The SQLite store writes its queries as text. Fifteen of them are put together from pieces, such as a
list of columns, and each needs a comment that turns off the check for SQL injection. They are safe
today, but the check can no longer tell a safe one from a mistake. Its migrations are SQL scripts that
the store counts and runs itself.

The maintainer wants one architecture for all projects: queries with SQLAlchemy and migrations with
Alembic, in Ilmar and in every Python repository that Ilmar builds.

Experiments on 2027-01-02, with Ilmar's own store:

- **Everything was moved to SQLAlchemy's engine and Alembic.** The twelve steps of the schema became
  twelve Alembic revisions with exactly the same SQL.
- **A copy of a database in use** kept all 28 triggers and every row. A new database got the same 28.
- **Failures in the middle** of an upgrade, and killing the process there, left the database as it was.
- **The release before this change** still opened a database that Alembic had marked.
- **Alembic loses triggers.** SQLite cannot change most things about a column, so Alembic copies the
  table and drops the old one. Its triggers go with it, without a warning. Alembic also does not see
  that a trigger is missing or has changed. 13 of Ilmar's 15 tables have triggers.
- **Time:** a query takes about 0.12 ms instead of 0.02 ms. Starting Ilmar takes as long as before. The
  whole test suite needs about twice the computing time (513 instead of 245 seconds).
- **The whole test suite** ran on it. Three tests that run Ilmar without any installed package need the
  new ones; the tests that build old databases or look inside the store were adapted.

## Considered options

1. **Keep SQL text.** No dependency, but the check stays off, and Ilmar differs from what it builds.
2. **SQLAlchemy for the statements only,** with `sqlite3` to run them and Ilmar's own migrations. The
   fastest, but an exception that exists in no other project.
3. **SQLAlchemy's engine and Alembic, everywhere.** **Chosen.**

## Decision

### 1. In every Python repository

The instructions for Python (ADR-0055) say:

> Write database queries with SQLAlchemy, not as SQL text, and change the database's structure with
> Alembic. Alembic does not notice triggers: write them into the migration by hand, create them again
> when a table is rebuilt, and test that they are all there after the upgrade.

### 2. In Ilmar

- A module next to the store names its tables and columns. Every `SELECT`, `INSERT`, `UPDATE` and
  `DELETE` is an expression on them, run by SQLAlchemy's connection.
- The store keeps one connection under its lock. A transaction that writes still begins with
  `BEGIN IMMEDIATE`, and every commit is still on disk before it returns (ADR-0020).
- Callers still get `sqlite3`'s errors, so nothing outside the store knows SQLAlchemy.
- Each step of the schema is an Alembic revision, `0001` to `0012`, with the SQL it has today. Databases
  in use were made by exactly that.
- Upgrades still run only under the instance lock, in one transaction with the claim and the event
  baseline (ADR-0024 §8). Opening a database still never upgrades it.
- A database from before this change is marked with the revision it has, at its next claim.
- `PRAGMA user_version` stays and always equals the revision. Older releases and the installer know a
  database by it. If the two differ, Ilmar refuses the database.
- A test compares every trigger after an upgrade with those of a new database.

This is done in steps that each leave Ilmar working.

### 3. The dependencies

- SQLAlchemy 2.0 and Alembic are the extra `ilmar[sqlite]`. The core still has no dependency (ADR-0003).
- They bring `typing_extensions`, Mako, MarkupSafe and, on most systems, `greenlet`. The licence check
  accepts all of them.
- **A Python project locks its packages,** as Rust does with `Cargo.lock`: one file in the repository with
  the exact version and the checksum of every package, also the indirect ones. GitHub's checks, the images
  and the server all install from it. In Ilmar that replaces the version ranges that its checks use today.
- **Each release brings its packages.** The installer puts the locked packages in the release's own folder,
  after checking them against the lock file. Nothing is installed for the whole machine, and going back to
  an older release also brings back its packages.
- Ilmar stays source code that the installer unpacks (ADR-0053 §3). It does not become an image: it starts
  containers itself, and doing that from inside a container needs more rights.
- **Order:** the lock file, the installer and both images come first. The first change that imports one of
  these packages comes after them.

## Consequences

- Good: one way to work with a database, in every project.
- Good: what is tested is what runs, down to the version of each package.
- Good: no value or name can slip into a query as text, and the check for it is on everywhere.
- Bad: the first dependencies of a part that every installation uses. They have to be updated and
  watched.
- Bad: queries are slower. Ilmar runs few of them, but its tests run very many and take longer.
- Bad: the columns are written twice, in the migrations and in the tables.

## Revisit when

- The tests of the store take too long, or SQLAlchemy or Alembic is no longer maintained.
