# ADR-0049: Ilmar prepares itself for a new repository, and a person approves one exact proposal

- Status: Proposed
- Date: 2026-12-26
- Sources: none external · Findings: none (a design decision, not a research finding)
- Implements: #211.
- Builds on ADR-0007, ADR-0010, ADR-0011, ADR-0018, ADR-0019, ADR-0030,
  ADR-0031 and ADR-0044. No accepted text is edited.

## Context and problem

Pointing Ilmar at a repository in a new language takes hand work: an image with
the toolchain for the independent checks, the same tools in the agent's image,
the checks, the protected paths, the limits, and some proof that all of it works
in a sandbox without a network. That is hours of work for each project, it is
easy to get wrong without noticing (a check that can never fail looks exactly
like one that passes), and none of it is reviewed.

Ilmar can do this work, but a repository is untrusted input. ADR-0031 §1 says
that nothing in a target repository configures the factory. ADR-0018 says that
the verification policy belongs to the operator. The preparation must not become
a way around either.

## Considered options

1. **An agent works out the setup.** It handles any language. But a model reading
   an untrusted repository would write the rules its own later work is judged by,
   it costs money, and a person would have to review free-form build files.
   Rejected for now.
2. **The repository declares its setup** (a file Ilmar reads). This is exactly
   what ADR-0031 §1 forbids: a candidate could change its own judge. Rejected.
3. **Reviewed recipes, selected but not written by the repository, tried in the
   real sandbox, then one approval of an exact proposal.** **Chosen.** It covers
   only the toolchains Ilmar has a recipe for; every other one is refused by name.

## Decision

### 1. What a repository can influence

The files of the checkout are data. They can only:

- **select** a built-in recipe, by a build file at the root or by a command of
  that tool in a shell block of the instructions (`AGENTS.md` and the like);
- **name registry packages** to cache, by a name and exact version from the lock
  file, each checked against a strict pattern, from the public registry only;
- **be shown** to the person, without control characters.

The checks, their arguments, the path rules, the limits, the network policy and
every line of a Containerfile come from the recipe or from the operator. A
command the instructions name and the recipe does not run is listed as "NOT run".
Links are not followed. A line with shell syntax is not treated as a command.

A recipe is reviewed code in the running release: a base image pinned by digest,
the checks, the files that influence them, a small correct sample and, for each
check, a sample with exactly one fault. The first is Rust. A language is added by
a pull request that adds a recipe.

### 2. Preparation (`ilmar project prepare`)

It reads a local clone, so it needs no forge and no credential. It uses no model.
Adapters, prices, limits and the credential source come from the operator's
existing configuration (`--like`); the spending limits are given anew.

Two images are built with rootless Podman: one for the checks, and the operator's
agent image plus the same tools. This is the only step with a network. The build
context holds only files Ilmar wrote, and packages are downloaded, not built or
run. `podman` gets the bounded environment it always gets.

Then a trial runs in the normal verification sandbox, without a network:

- the correct sample passes every check;
- each faulty sample is refused by its own check and by no other;
- the agent's image passes the same checks and still has the pinned agent version;
- every protected path is held back;
- the repository's current state, if it has code, is run on a copy. A failure here
  is shown but does not fail the trial: it is a fact about the repository.

### 3. One approval of one exact proposal

The result is one file, `proposal.json`. It holds everything: the configuration
text, the image digests, the build files, what was read, the trial and the gaps.
Its fingerprint is the SHA-256 of all its fields. The configuration exists only
inside it, so there is nothing to run before the approval.

`ilmar project approve --fingerprint … --as NAME --to FILE` writes the
configuration as a new private file. It refuses when any field differs from what
the fingerprint covers, when an image is not the one that was tried, when the
trial failed, or when the target exists. Images are named by digest.

The approval is a person's statement, like `--as` elsewhere; it is not proof of
identity. Whoever controls the operator's account controls Ilmar (ADR-0012).

### 4. What it never grants

The configuration is always in **manual mode** and has no supervisor. The
template's mode, repository ID and rehearsal settings are not carried over, so a
prepared project cannot run unattended; that still needs the gates of ADR-0030.
Governance files, the licence and CI configuration are always held back.

Still a person's: access to the repository and its credential, the spending
limits, the approval, starting a run, and merging.

### 5. Undoing

`ilmar project discard` removes the images, the proposal and an approved but
unused configuration, and then the same preparation can run again. It refuses
once Ilmar has worked with the configuration, or when the file was edited. It
removes only images named the way it names its own, and a base image only if the
preparation fetched it. A preparation that fails removes what it made; one that
was killed can be discarded.

The coordinator calls none of this, so it is not in the journal (ADR-0020).

## Consequences

- Good: one command and one approval per project, and the approval is bound to
  evidence that the checks can fail.
- Good: the repository cannot weaken its own judge, before or after approval.
- Bad: one toolchain per project, and only those with a recipe.
- Bad: packages are cached at preparation time. A project that adds a dependency
  later needs a new preparation; until then its checks fail, which is the safe
  direction.
- Bad: distribution packages in the agent image are whatever the mirror has that
  day. The approved image is fixed by digest, but building it again may differ.
- Bad: the images take about 1.5 GB beyond the agent's image.

## Revisit when

- a project needs two toolchains, private packages or a service such as a database;
- recipes become the bottleneck, so that an agent could propose one as a normal,
  reviewed pull request;
- Ilmar's own repository becomes a target (ADR-0030, ADR-0031).
