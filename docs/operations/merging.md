# Merging Ilmar's routine changes (ADR-0053 §1)

Each time CI finishes, and once an hour in case that was missed, `merge-rule.yml` judges
each open pull request. Its report is in the run's summary. **It merges nothing until you turn merging on.**

## Before you turn it on

- **Ilmar's GitHub access** must not allow changing workflows or repository variables.
  Otherwise Ilmar could change the rule or turn it on. For a fine-grained token, leave
  out "Workflows", "Variables" and "Administration".
- **Its account:** set the repository variable `ILMAR_LOGIN` to the account that opens
  Ilmar's pull requests. Without it, the repository's owner is assumed.
- **The ruleset for `main`** must let a pull request merge without an approval.

## Turn it on and off

Set the repository variable `ILMAR_MERGE` to `on` (Settings, Secrets and variables,
Actions, Variables). Any other value, or no variable, turns it off:

```sh
gh variable set ILMAR_MERGE --body on --repo <owner/name>
gh variable delete ILMAR_MERGE --repo <owner/name>
```

**The kill switch stops Ilmar, not this workflow.** A pull request that Ilmar already
opened can still merge. To stop that too, turn merging off.

## Good to know

- When a pull request of Ilmar only waits because it is behind `main`, the workflow merges
  `main` into it, starts CI again, and starts itself again when CI has finished, one
  change per run. If you turn merging off meanwhile, that change does not merge.
- A change with a conflict, or one that needs a workflow file from `main`, cannot be
  updated this way: it waits for you.
- A change to a listed path (ADR-0053 §2 and its amendments), such as the budget, the
  sandbox or `AGENTS.md`, waits for you. Look at it closely: once merged, it is installed
  like any other change.
- A change that adds `# noqa` or `# type: ignore`, or silences a check another way, waits
  for you.
- After a merge, the workflow closes the task that the pull request finished.
- GitHub starts no other workflow for a merge made by this one, so CI does not run
  again on `main`. The merged code is the code that CI checked.
