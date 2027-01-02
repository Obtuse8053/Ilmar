# Ilmar on its own repository

How the maintainer points an instance of Ilmar at `Obtuse8053/Ilmar`. The decision and its
reasons are in ADR-0054. Every step here is the maintainer's.

## What the configuration needs

Ilmar refuses its own repository, by name or by ID and in every mode, without all of this:

```toml
[autonomy]
mode = "manual"                # later "autonomous"; never "supervised"
repository_id = 1441625109

[verification]
self_repository = true         # changes to Ilmar's own safety controls wait for you

[adapters.task_provider.options]
repository = "Obtuse8053/Ilmar"
task_authors = ["<login>"]     # only issues written by these accounts are tasks

[adapters.agent_runner.options]
model_route = "gateway"        # the model key stays outside the agent's sandbox

[adapters.container_runtime.options]
gateway_egress_network = "ilmar-egress"
```

The gateway needs its other options too: see [supervisor.md](supervisor.md). A fork of
Ilmar is never a target of the loop, and a trial or rehearsal never runs here.

`ilmar config validate FILE` says which condition is missing.

## Whose issues are tasks

Anyone can open an issue in a public repository, and its author can change the text after
you labelled it. With `task_authors`, Ilmar lists and claims only issues written by the
accounts on the list. It reads the author again before the agent runs and before the first
push, and cancels a task by anyone else (`task-author-unlisted`). To give Ilmar someone
else's idea, write your own issue and link to theirs.

The list says who wrote the issue. It does not say who edited it: accounts with write
access to the repository can edit any issue, so keep them few.

## The order

1. Stop the instance that works on the copy.
2. Create a GitHub token for this repository only, with write access to contents, issues
   and pull requests, and nothing else. Never paste it into a chat or an issue.
3. Set up a new instance: its own `instance_id`, state directory and store. Keep
   `ILMAR_MERGE` off.
4. Run five tasks with `ilmar run --once`. Merge or close each pull request yourself.
5. If all five were merged without corrections, record the gates for this repository with
   Gate 3's evidence, then start the loop, merging ([merging.md](merging.md)) and installing
   ([install.md](install.md)).

To go back: `ilmar suspend`, set `ILMAR_MERGE` to `off`, and stop the service.
