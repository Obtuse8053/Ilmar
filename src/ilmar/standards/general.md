# Standards

Ilmar applies these to the code and the documentation of every repository it builds, its
own included. Where the repository's own instructions differ, follow those.

## Design and decisions

- Before you change the design, read the parts of the architecture document and the decision
  records that concern it. If a decision no longer fits, say so. Do not work around it.
- A design decision is one that is costly to undo or that a later reader would question: a new
  part or dependency, a file format, an interface, where data lives, a security boundary.
  Ordinary code is not one. Neither is a choice that the task or a document already explains.
- Record each decision you make in the same change: one short file named
  `NNNN-short-title.md`, with the next number, in the directory the repository uses for them,
  or else in `docs/decisions/`. Use the headings Context, Options, Decision, Consequences and
  Revisit when. List it in that directory's `README.md`.
- Never rewrite an accepted record. Write a new one, and add one line to the old one that
  names it.
- When a change makes the architecture document or a README untrue, correct it in the same
  change. Describe how things are, not how they came about.

## Code

- Make the smallest change that does the task. Add no option, layer or framework for later.
- A function does one thing and stays short: split it well before 50 statements. A module has
  one purpose. Keep to the directions in which the parts may use each other.
- Keep the code that decides apart from files, network, clock and randomness, so that it can
  be tested without them.
- Handle an error or pass it on with what was being done. Never hide one. A message tells
  the user what is wrong and what to do.
- Fix what a check finds. If a rule really does not fit, make the narrowest exception, with
  the reason next to it, and name it in your summary.
- Avoid a new direct dependency. If the task needs one, give the reason and its licence in
  your summary.
- A comment says why, not what. Put no secret in code, tests, logs or messages.

## Tests

- New behaviour has tests, its failures included. A fix has a test that failed before it.
- Tests give the same result every time, without network and in any order. They check what
  the code does, not how it is built.

## Sources

- Write original code and text. Do not copy third-party material, also not from memory. Name
  every outside source you relied on.
