# Preparing Ilmar for a new repository

`ilmar project` works out, builds and tries what a repository needs, and asks a
person for one approval (ADR-0049). It uses no model and no credential, and it
costs nothing. Toolchains it knows today: Rust.

You need a clone of the repository, a working Ilmar configuration to copy the
adapters, prices and credential source from, and rootless Podman with the agent
image. The first preparation downloads about 1 GB and takes a few minutes.

## 1. Prepare

```sh
git clone https://github.com/OWNER/NAME ~/clones/NAME
ilmar project prepare ~/clones/NAME --repository OWNER/NAME \
  --like ~/.config/ilmar/ilmar.toml --out ~/setup/NAME \
  --daily-usd 4 --monthly-usd 10
```

- `--package NAME[@VERSION]` caches a package the project will need but does not
  have in its lock file yet. The sandbox has no network, so a package that is not
  cached cannot be used.
- `--protect PATH` also holds back changes to that path for you.

Nothing is in use after this. Exit code 1 means that the trial failed and the
proposal cannot be approved; 3 means that something was refused, and says what.

## 2. Read the summary

Look at three parts in particular: the checks, "Named in its instructions, but NOT
run by Ilmar", and "Gaps". `ilmar project show ~/setup/NAME` prints it again, and
`proposal.json` in that directory holds every detail, including the build files.

## 3. Approve or discard

```sh
ilmar project approve ~/setup/NAME --as YOUR-NAME \
  --to ~/.config/ilmar/NAME.toml --fingerprint sha256:…
ilmar project discard ~/setup/NAME
```

The fingerprint stands for the exact proposal you read. If anything changed since,
the approval is refused.

`discard` also undoes an approval, until Ilmar has worked with the configuration.

What an approval covers: the configuration names its recipe (`recipe` and `toolchain` in
`[verification]`, ADR-0056 §3), not a copy of the checks. Approving it approves the recipe's
checks, their arguments and the paths that influence them, and the later versions of Ilmar
too: a later version may add or change a check without a new approval. The image, the memory,
the limits and the protected paths you added stay in the configuration and are what you approved.

To change an older configuration that still copies its checks, replace its
`[[verification.commands]]` tables and its `extra_check_influencing_paths` with these two keys:

```toml
[verification]
recipe = "rust"
toolchain = "1.100.1"  # the toolchain the recipe names (Rust today); Ilmar refuses any other value
```

Ilmar refuses a configuration that has both `recipe` and `commands`, or only one of `recipe` and
`toolchain`.

## 4. The standards it works by

With every task, Ilmar's agent gets the standards in `src/ilmar/standards/`: a general part
for design decisions, code, tests and sources, and a part for the language. They are the
ones Ilmar follows itself (ADR-0055). The repository's own instructions, such as
`AGENTS.md`, win where they differ.

The check `standards` holds Ilmar's own limits for the language, read from a folder that the
repository cannot change. The repository's own lint settings keep their own check and may be
stricter. An exception in the code needs its reason next to it.

A rule that is new for a repository may break code that was already there. Ilmar then runs
`standards` once more on the base revision of the change, in a sandbox of its own. If the base
fails the same way, the change is not rejected for it. It is published for human review, and
the review reason starts with `older-code:`. The evidence `standards (base)` shows the base run.
Ilmar does not compare the two runs, so the change may also have added new breaks of the rule:
look for that when you review it. The way out is a task that brings the older code within the
rule. From then on, a change that breaks it is rejected again. A change that fails any other
required check is always rejected.

Expect a short file in `docs/decisions/` when a change makes a design decision. You accept
the decision by merging it.

## 5. What stays yours

Give Ilmar's credential access to the repository, start each run
(`ilmar run --once --config …`), and review and merge its pull requests. A
prepared project is always in manual mode. The monthly limit is counted for each
configuration: the provider's own limit is the only one that covers all of them.

Prepare again when the project gets a new dependency or Ilmar gets a new agent
image: `--out` a new directory, with another `--instance`.
