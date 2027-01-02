# Installing new versions of Ilmar (ADR-0053 §3)

`deploy/ilmar_install.py` installs the new `main` and puts the previous version back if
the new one does not start. A timer runs it every 15 minutes. **Nothing is installed
automatically until you enable that timer.**

## Set it up

You do this once, as the user Ilmar runs as. Copy the script, so that a new version of
Ilmar never replaces its own installer:

```sh
install -m 0644 -t ~/.local/bin deploy/ilmar_install.py
install -m 0644 -t ~/.config/systemd/user \
  deploy/systemd/ilmar-install.service deploy/systemd/ilmar-install.timer
systemctl --user daemon-reload
```

The script needs [uv](https://docs.astral.sh/uv/) as `~/.local/bin/uv`. With it, each
version brings the packages that its `uv.lock` names, in the version's own folder
(ADR-0057). A package with another checksum is refused, and nothing is installed.

Edit the repository and the configuration path in `ilmar-install.service` if yours
differ. For a private repository, Git must be able to read it without asking.

With Ilmar stopped, install the first version and link it:

```sh
python3 -I ~/.local/bin/ilmar_install.py --by-hand \
  --repository https://github.com/Obtuse8053/Ilmar --config ~/.config/ilmar/ilmar.toml
ln -sfn ~/.local/share/ilmar/current/ilmar ~/.local/bin/ilmar
```

Start Ilmar (`supervisor.md`). Then, to turn automatic installs on:

```sh
systemctl --user enable --now ilmar-install.timer
```

## What it does by itself

It replaces the version of a **running** Ilmar only. If you stopped Ilmar, or the kill
switch, a suspension or a rollback did, nothing is installed until you start it again.

- **It waits** until Ilmar has run for 3 hours, so installs stay within the restart
  limits in `supervisor.md`. Changes merged meanwhile are installed together.
- **It lets Ilmar finish** its current work, up to 3 hours, before it stops it.
- **It checks** the new version: `ilmar --version`, the configuration, reading the
  database, and staying up for 2 minutes.

It does not look at CI. It relies on `main` holding only changes that passed.

## When it needs you

`journalctl --user -u ilmar-install` says why. The unit then shows as failed.

- **A version was rolled back.** Ilmar is on the previous version, stopped and suspended.
  Run `ilmar resume` and start it. That version is not tried again; the next one on
  `main` is.
- **The database format changes.** Stop Ilmar, copy the database (`[adapters.execution_store]`
  `path`, with its `-wal` file if there is one), and run the `--by-hand` command above.
  Then start Ilmar. The older version cannot read the database after that, so going
  back means restoring the copy.
- **Ilmar did not stop, or stopped with an error of its own.** Nothing was installed.
  Look at Ilmar first (`journalctl --user -u ilmar`), then start it.

To try a rolled-back version again, use `--by-hand` too.

Changes to the units or to this script are not installed. Copy them again yourself.
