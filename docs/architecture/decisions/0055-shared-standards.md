# ADR-0055: Ilmar applies its own standards to every repository it builds

- Status: Accepted (2026-12-31, maintainer approval on PR #263)
- Date: 2026-12-31
- Sources: none external · Findings: F-007, F-008
- Issues: #262
- Builds on ADR-0001, ADR-0018, ADR-0031, ADR-0049 and ADR-0053. No accepted text is edited.

## Context and problem

Ilmar's repository has an architecture document, a record for every design decision, rules
for code and tests, and checks that hold them. Its agent finds all of it there.

In every other repository the agent gets five general rules and the task. The rest is
whatever that repository says about itself. If it says nothing about design decisions, they
end up in pull requests and conversations, and the reasons are lost. The maintainer wants
the same standards everywhere, for code and for documentation.

## Considered options

1. **Write them into each repository by hand.** This is how it works today. Each copy
   differs, goes out of date, and a new repository starts without one.
2. **Copy Ilmar's `AGENTS.md` into each repository.** Most of it is about Ilmar: Python,
   ports and adapters, milestones, its research process. It would also go out of date.
3. **One set of standards inside Ilmar, applied from there.** **Chosen.** One text to
   improve, and every repository has it with the next release.

## Decision

### 1. What carries over

| Standard | In every repository | Held by |
| --- | --- | --- |
| Architecture document | One, kept true by the change that alters the design | review |
| Decision records | One short record per design decision, in Ilmar's format | Ilmar's check |
| Consult first | Read the architecture and the related decisions before changing the design | instruction |
| Small, single-purpose code | A limit on function size and complexity | the recipe's checks |
| No silenced findings | A new exception to a check is named for review | Ilmar's check |
| Tests | New behaviour has tests, and a fix has a test that failed before | instruction, review |
| Clear parts | Each part has one purpose; the architecture says which may use which | review |
| Dependencies | A new direct one is justified, with its licence, in the change | Ilmar's check |
| Original work | No copied third-party code or text | instruction, review |
| Honest report | Only what was run or checked is claimed | instruction |

**Not carried over,** because it is about Ilmar itself: Python and its standard library
only, ports and adapters, the research register, `docs/STATUS.md`, milestones, and the
rules for contributors.

A design decision is one that would be costly to undo or that a later reader would question:
a new part or dependency, a file format, an interface, where data lives, a security
boundary. Ordinary code is not.

### 2. One text, inside Ilmar

The standards are a file in Ilmar's release: a general part, and a short part for each
language, which belongs to its recipe (ADR-0049). Together they stay under 4,000 characters
(F-007). The agent gets them with every task, before the task itself.

Ilmar's own repository gets the same text. `AGENTS.md` keeps only what is special to
Ilmar and links to the file for the rest, so the two cannot drift apart.

When rules disagree, the order is: what Ilmar holds back or refuses, then the repository's own
instructions, then these standards. A repository can therefore choose a different style, but
cannot weaken a check. The standards never come from the target repository (ADR-0031 §1).

### 3. Decision records

- They live in `docs/decisions/`, or in the directory the approved configuration names if
  the repository already has one. An index lists them.
- The format is Ilmar's: context, options, decision, consequences and when to revisit.
- The agent adds a record in the same change that makes the decision. **A person accepts it
  by merging.** A record on the main branch is accepted; it needs no status for that.
- An accepted record is not rewritten. A new one replaces it, and the old one gets one line
  that names the new one.

Ilmar's own records keep their status line and their approval as they are.

### 4. Starting files

`ilmar project prepare` also writes a proposal for the files a repository lacks: an
architecture document with its headings, the decision index with the template, and a few
lines for `AGENTS.md`. It shows what is missing. It never overwrites a file and never
writes to the repository: a person adds them. For a repository that is already prepared,
`ilmar project standards PATH` does only this step.

The first decisions of an existing project are written down by a normal task.

### 5. What Ilmar checks

These checks read the candidate's files. They run no code of the repository and work for
every language.

- **Fails:** a record that is not in the index or lacks a section, a link in it that leads
  nowhere, or a changed accepted record (except the line that names its replacement).
- **Names it for review:** a new direct dependency or part without a new record, and a new
  exception to a check, such as `#[allow(…)]` or `# noqa`.

They apply only to what a candidate adds or changes, so an existing repository does not fail
for its past. They start when a person approves a configuration that has them.

The Rust recipe adds limits on function length and complexity through Clippy. Their
values come from Ilmar, not from the repository. Older functions above them are listed
once, as Ilmar did for its own code, and the list may only get shorter.

### 6. Order of work

1. The text and the agent's instructions, for every repository and Ilmar itself.
2. The starting files.
3. The checks on decision records, dependencies and exceptions.
4. The limits in the Rust recipe.

Each is a change of its own. The first already brings most of the effect.

## Consequences

- Good: a repository that Ilmar builds explains itself, also to a person who did not
  follow the work.
- Good: one place to improve the standards, and Ilmar lives by the same text.
- Bad: every request carries up to about 1,000 more tokens. Most are read from the cache.
- Bad: what only an instruction asks for can be missed. Review stays necessary.
- Bad: small tasks may bring records nobody needs. Section 1 says when one is needed;
  if it happens often, that text must become clearer.
- Bad: checks 3 and 4 need a new approval for each prepared repository.

## Revisit when

- agents keep missing a standard that only an instruction holds;
- records are written for trivial choices, or important decisions still lack one;
- a repository needs standards that contradict these.
