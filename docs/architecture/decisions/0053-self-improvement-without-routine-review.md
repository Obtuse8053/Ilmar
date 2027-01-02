# ADR-0053: Ilmar's routine changes to itself merge without review

- Status: Accepted (2026-12-29, maintainer approval on PR #234)
- Date: 2026-12-29
- Sources: [R37], [R38], [R39] · Findings: F-013
- Issues: #98 (Gate 3), #97, #19
- Amends, for Ilmar's own repository only: ADR-0010 §8, ADR-0030 §5, ADR-0031 (§6 and
  the closed `src/ilmar/`), ADR-0050 §2 and §5, #97's human-only promotion, and the
  roadmap's rule that a person merges and promotes everything. `MANIFEST.md` stays as
  it is.

## Context and problem

The maintainer wants Ilmar to improve itself with little human work. Today a person
merges and installs every change. The project is small and early, so the first version
should be small too, and grow only when something goes wrong.

## Considered options

1. **Keep a person on every merge.** Does not meet the goal.
2. **A separate guard with hidden checks, a second agent and measured releases.**
   Stronger, but too much to build now.
3. **One merge rule and one install script.** **Chosen.**

## Decision

### 1. The merge rule

A scheduled GitHub workflow merges a pull request that Ilmar opened if:

- every CI check is green on its latest commit and it is up to date with `main`;
- it touches no listed path;
- it changes or removes no existing line in `tests/`. Adding tests is fine.

Anything else stays open for the maintainer, and Ilmar takes other tasks meanwhile.

The rule is in `.github/`. Ilmar's GitHub access must have no permission to change
workflows, so it cannot edit the rule. The workflow only reads the list of changed
files and never runs code from the pull request.

### 2. The listed paths

- `.github/`, `deploy/`, `images/`, `MANIFEST.md`, licence files, `AGENTS.md`,
  `CLAUDE.md`, `.claude/`, `.mcp.json`;
- sandbox, gateway and credentials: `adapters/podman/`, `adapters/credentials.py`,
  `claude_code/credential_route.py`, `core/secret_scan.py`;
- spending, stopping and gates: `domain/budget.py`, `core/suspension.py`,
  `core/kill_switch.py`, `domain/gates.py`, `domain/safety_controls.py`.

That is 19% of `src/ilmar`. Of the 39 changes merged in December, 18 would have been
free to merge if CI passed; 21 would have waited.

### 3. The install script

A script in `deploy/` installs the new `main`, runs the start-up checks, and puts the
previous version back if they fail. A change to the database format waits for the
maintainer. After a rollback, Ilmar stops until the maintainer resumes it.

### 4. What stays as it is

The maintainer writes or labels the tasks. The spending limits, the workspace limit at
the provider, the kill switch and one open change at a time still apply.

## Gate 3 (#98)

On a disposable copy of Ilmar (#19), without a person acting:

- five changes in a row were merged and installed;
- a change to a listed path, one to an existing test and one with red CI all waited;
- a broken version was rolled back, and one with a database change was not installed;
- the kill switch stopped it.

## Consequences

- Good: two small pieces to build, and no new service, repository or agent.
- Bad: CI is the only judge of a routine change, so mistakes that no test covers will
  be merged.
- Bad: about half of the changes still wait for a person.
- Bad: merged code runs with Ilmar's own access, so the listed paths protect against
  mistakes, not against code written to get around them.

## Revisit when

- a bad change was merged: add a second agent's review;
- Ilmar games the tests: add hidden checks;
- too many changes wait: shorten the list;
- it runs well: let Ilmar propose its own tasks.

## Amendments

### 2026-12-29: the switch, and what Ilmar may propose (#98)

1. **Three more listed paths:** `pyproject.toml` and `scripts/`, which affect what CI
   checks, and `docs/architecture/decisions/`. Of the 39 changes merged in December, 11
   would now have been free to merge instead of 18. The other 7 add or edit decisions.
2. **Merging has a switch.** The workflow merges only while the repository variable
   `ILMAR_MERGE` is `on`. It is off by default, and is turned on first on the disposable
   copy.
3. **Ilmar may propose changes to its own code**, except the listed parts. ADR-0031's
   entry for the whole of `src/ilmar/` is replaced by the code listed in §2. A change to
   that code is still never pushed: it is kept with its evidence as a blocked task. A
   decision may be pushed, and its pull request waits.
4. **A copy of Ilmar may run unattended with `self_repository = true`**, which ADR-0030
   refused. The setting only adds protected paths. Ilmar's own repository and its forks
   are still refused, by ID and by name.

### 2026-12-30: no waiting between changes (#98)

In the first trial, five changes merged one after another only because a script started
the rule and gave Ilmar one task at a time.

1. **The rule runs each time CI finishes.** The hourly run stays, in case one is missed.
2. **It brings a change up to date.** When being behind `main` is all that a change waits
   for, the workflow merges `main` into its branch and starts CI on the result. It does so
   for one change per run, and only while merging is on. It then waits until CI has finished
   and starts the rule again, because GitHub does not. That new run merges the change if CI
   is green on the new commit, and only if merging is still on. The merging job may therefore
   also start workflows (`actions: write`).
   It still never checks out or runs code from a pull request.
3. **It closes the finished task** (`issues: write`). GitHub closes no linked issue when a
   workflow's own token does the merge.

### 2026-12-30: a change that silences a check waits (#98)

With stricter ruff rules, the easy way past a rule is a comment that turns it off.

1. **A change waits if it adds one** to a Python file: `# noqa`, `# type: ignore`, a
   `# ruff:`, `# flake8:` or `# mypy:` comment, or `no_type_check`. It also waits when
   GitHub does not show every added line, as with a very large file.
2. **More files are listed, at any depth:** `pyproject.toml` and the files of ruff, mypy
   and pytest that win over it, such as `ruff.toml` and `mypy.ini`.

### 2026-12-31: the shared standards are listed (#262)

ADR-0055 moved rules from `AGENTS.md`, which is listed, to `src/ilmar/standards/`. They
steer every agent in every repository. That directory and `core/standards.py`, which
chooses the text, are therefore listed too: Ilmar never pushes a change to them, and only
the maintainer changes them.

### 2026-12-31: Ilmar may propose changes to the listed paths (#98)

Until now, a change of Ilmar's to a listed path was thrown away before it was pushed, and
the merge rule would have held it anyway. So a task that needed one line in
`domain/budget.py` could not be built by Ilmar at all.

1. **Ilmar opens a pull request for such a change.** It is labelled for review and names
   the listed files. The merge rule never merges it: it waits until the maintainer merges
   or closes it. This replaces point 3 of the amendment of 2026-12-29 and the last
   sentence of the amendment about the shared standards.
2. **CI configuration, `.gitattributes` and `.gitmodules` are still never pushed**, in
   any repository (ADR-0031). GitHub may run a changed workflow as soon as the pull
   request opens, before anyone has looked at it.
3. **The merge rule now lists everything that Ilmar's own list has.** New are
   `requirements/`, `tests/architecture/`, `tests/contracts/`, `tests/integration/`,
   `tests/fixtures/claude_code_streams/`, `tests/live_harness.py`, and `conftest.py` at any
   depth. Without them, a new file there could have merged by itself. A test compares the
   two lists.

- Good: Ilmar can build a whole task, and a proposal changes nothing until it is merged,
  because Ilmar runs its installed version.
- Bad: one lock is left instead of two. A mistake in the merge rule could merge such a
  change, and GitHub itself does not stop a person with write access from merging one.
- Bad: the maintainer's look at the pull request is the last one before it is installed.

### 2026-12-31: the push itself is listed (#98)

`adapters/github/source_control.py` is now a listed path too. It pushes Ilmar's branches and
holds the last check that refuses a change to CI configuration. A refactoring of it (#309)
merged by itself, because the file was not listed. That change was correct, but a mistake in
this file could remove the check, so a change to it now waits for the maintainer.

### 2027-01-02: an import that only gains names (#98)

A change to an existing line of a test waits, so that Ilmar cannot make a test pass by
weakening it. But new tests often need another name from a module that the file already
imports. Of Ilmar's 54 pull requests so far, 12 changed a line of an existing test, and in 5
of them it was only such an import.

- **Such a line no longer makes a change wait**, when it is at the top of a Python file and
  everything that stands in its place are imports that still have each name it had, from the
  same module and under the same alias.
- **Everything else still waits:** any other line, a name that is gone or comes from elsewhere,
  and whatever GitHub does not show in full.
