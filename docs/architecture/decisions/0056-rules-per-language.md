# ADR-0056: The rules of each language live in Ilmar and reach every repository with its release

- Status: Accepted (2027-01-02, maintainer approval on PR #331)
- Date: 2027-01-01
- Sources: none external; two experiments, below · Findings: none
- Issues: #262
- Builds on ADR-0010, ADR-0018, ADR-0049, ADR-0053 and ADR-0055.
- Replaces one sentence of ADR-0055 §5: "They start when a person approves a configuration that
  has them." The rest of ADR-0055 holds.

## Context and problem

ADR-0055 says that Ilmar applies its own standards to every repository it builds. Half of that
works. The instructions for the agent are part of the release, so an improved text reaches every
repository. The checks are not: preparing a repository copies them into its configuration, and that
copy never changes. A rule that is added to Ilmar later is not checked there.

The rules for Ilmar's own code are in its `pyproject.toml`, where no other repository can use them.
Nothing reminds anyone that a new rule there should hold elsewhere too.

Two experiments on 2027-01-01 show what the tools allow:

- Ruff, with Ilmar's rules moved to a second file that `pyproject.toml` names with `extend`, resolves
  to exactly the same settings.
- Clippy 1.100.1 takes its limits from the folder in `CLIPPY_CONF_DIR`, also when the repository has a
  weaker `clippy.toml` of its own. A folder that does not exist is an error, not a pass.

## Considered options

1. **Keep the copies and prepare each repository again after a new rule.** Somebody has to remember
   each repository, every time.
2. **Put the rule files into each repository.** They go out of date, and the code that is judged
   would hold its own rules.
3. **One set of rules for all languages.** Not possible: a linter knows one language, and even the
   same idea is measured differently. Ruff counts paths through a function, Clippy how hard it is to
   follow.
4. **One folder for each language in Ilmar, used from the running release.** **Chosen.**

## Decision

### 1. One folder for each language

```text
src/ilmar/standards/
  general.md             instructions for every repository
  rules.toml             what each rule becomes in each language
  python/                instructions.md, ruff.toml
  rust/                  instructions.md, clippy.toml
```

A language is added with the first repository that needs it, together with its recipe (ADR-0049).
Until then Ilmar refuses that repository, as today. Python has its rules now, because Ilmar is
written in it; its recipe comes with the first other Python repository.

### 2. Ilmar uses the same folder

Ilmar's `pyproject.toml` takes the rules from `standards/python/ruff.toml`. It keeps only what is about
Ilmar itself: its paths, its module names and the exceptions for its tests. A new Python rule is
therefore written once.

### 3. A configuration names the recipe, not its checks

`[verification]` says `recipe = "rust"`. The checks, their arguments and the paths that influence them
come from the running release. The image, the limits and the operator's own additions stay in the
configuration. To approve a configuration is to approve its recipe, later versions included.

A person still decides every rule, once for all repositories instead of once for each: the
`standards/` folder is already on the list of ADR-0053 §2, and the recipes join it. They move to a file
of their own for that.

The toolchain stays what was approved. When a recipe moves to another toolchain, Ilmar does not
start with an image of the old one and says that the repository must be prepared again.

### 4. Ilmar's rules are a check of their own

Each recipe gets one more check, `standards`. It reads Ilmar's rule files from a folder that is mounted
read-only, so no file in the repository can weaken it. The repository's own lint settings keep their
own check and may be stricter.

An exception in the code stays possible, with its reason next to it. Ilmar names a new one for
review (ADR-0055 §5).

### 5. Every rule is settled for every language

`rules.toml` lists each rule with its purpose and, for each language, one of three: the check that holds
it, the instruction that asks for it, or why it does not apply. Limits have a value for each language.

A test fails when a rule or limit in a language's folder is missing from the list, or when a rule
in the list says nothing about a language that has a folder. A new rule, and a new language, cannot be
added halfway. Each check also has a sample that breaks it (ADR-0049 §1).

### 6. Code that is older than a rule

When `standards` fails on a candidate, it runs on the base revision too.

- **It passes there:** the candidate broke the rule and is rejected.
- **It fails there too:** the repository does not meet the rule yet. The candidate is not rejected
  for it. Its pull request waits for review and says which rule the older code breaks.

The way out is a normal task that brings the older code within the rule, or marks each place
with the reason. From then on the check holds in full, and the marks may only become fewer, as in
Ilmar's own code. Ilmar keeps no list of its own.

### 7. Order of work

1. The folders, `rules.toml` and its test, and Ilmar's own `pyproject.toml`.
2. The recipes in a file of their own and on the list, and `recipe` in the configuration.
3. The `standards` check with the limits for Rust, and the run on the base revision.

Each is a change of its own. An existing configuration keeps working with its copied checks until
it is changed once to name the recipe.

## Consequences

- Good: a new rule reaches every repository with the next release, and nobody has to remember them.
- Good: one place for the rules of a language, and Ilmar lives by it.
- Good: a repository cannot weaken the rules, and older code does not stop its work.
- Bad: one wrong rule now affects every repository at once. It waits for a person, and the previous
  release can be put back.
- Bad: a candidate that waits to be published when the rules change must be looked at by a person,
  because its evidence is about the earlier rules (ADR-0022). An install waits for running work, so this
  should be rare.
- Bad: while the older code breaks a rule, a new violation is not rejected, only named for review.
- Bad: a failed `standards` check costs one more run, of the base revision.

## Revisit when

- a repository needs a rule to be off that all others want on;
- a repository has code in two languages;
- clean-up tasks for older code stay open for long, so that the rules do not really hold.
