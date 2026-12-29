# Merging Ilmar's routine changes (ADR-0053 §1)

Every hour, `merge-rule.yml` judges each open pull request. Its report is in the run's
summary. **It merges nothing until you turn merging on.**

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

- A pull request that is behind `main` waits. Nothing updates it by itself.
- GitHub starts no other workflow for a merge made by this one, so CI does not run
  again on `main`. The merged code is the code that CI checked.
