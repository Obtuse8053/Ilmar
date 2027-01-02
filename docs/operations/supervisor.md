# Running Ilmar under systemd (ADR-0033)

> `ilmar run --loop` (#91) runs only with `[autonomy] mode = "supervised"`,
> `[autonomy] repository_id`, and an active gate record written by a person
> with `ilmar gate record` (ADR-0040). No such record may exist before Gate 1
> (#93) passes, so the loop stays refused (exit 3) until then. Credentials
> for the unit come with their own PR; until then, do not enable it.

## Install

Ilmar never installs or edits the units. As the operator, install both:

```sh
install -m 0644 -t ~/.config/systemd/user \
  deploy/systemd/ilmar.service deploy/systemd/ilmar-podman.service
systemctl --user daemon-reload
```

`ilmar-podman.service` needs no further step: `ilmar.service` starts it before
each of its own starts. It opens rootless Podman's session, which
`ilmar.service` cannot do itself after a reboot, because its
`NoNewPrivileges=yes` stops the setuid helper Podman needs for that (#202). It
runs one fixed command and holds no credential. If it fails, Ilmar still starts
and reports that Podman is unusable.

To install new versions automatically, see `install.md`.

For Ilmar to run without you logged in, your user's services must keep running:
`loginctl enable-linger`.

## Credentials (systemd encrypted credentials)

The unit reads **no plaintext secrets file**: no `EnvironmentFile=`, no
`Environment=` with a secret, and no plaintext `LoadCredential=`. A test
(`tests/unit/test_starts.py`) keeps it that way. Loop mode (#91) needs a way
to receive the forge token and the model credential. The maintainer approved
this design; step 4 is implemented (`[secrets] source`):

**systemd encrypted credentials, scoped to the operator's user** (systemd 256
or later).

1. The operator encrypts each secret once, typing it at a prompt so it never
   reaches a shell history or a plaintext file:

   ```sh
   install -d -m 0700 ~/.config/ilmar/credentials
   systemd-ask-password -n "GitHub token: " |
     systemd-creds encrypt --user --name=ILMAR_GITHUB_TOKEN - \
       ~/.config/ilmar/credentials/ILMAR_GITHUB_TOKEN.cred
   ```

   The file at rest is ciphertext. It is bound to this user and machine, and
   to the host key or the TPM2 when there is one, so a copy is useless
   elsewhere.
2. The unit names it:
   `LoadCredentialEncrypted=ILMAR_GITHUB_TOKEN:%h/.config/ilmar/credentials/ILMAR_GITHUB_TOKEN.cred`.
3. At each start, systemd decrypts it into the service's private
   `$CREDENTIALS_DIRECTORY`, which lives in memory, is readable only by the
   service, and disappears when the service stops.
4. Ilmar reads it from there, by name, instead of from the environment. Set

   ```toml
   [secrets]
   source = "systemd-credentials"
   ```

   Each credential is named exactly like the variable the configuration
   already names (`token_env = "ILMAR_GITHUB_TOKEN"` reads the credential
   `ILMAR_GITHUB_TOKEN`), so step 1's `--name=` and step 2's
   `LoadCredentialEncrypted=<name>:` use that name. Ilmar never copies a value
   into its own environment, which every child process would inherit.
   **It fails closed**, and nothing starts, when:
   - `$CREDENTIALS_DIRECTORY` is unset, relative, not a directory, not yours,
     or writable by others;
   - a credential is missing, a symlink, not a regular file, not yours,
     readable by group or others, larger than 16 KiB, not UTF-8, empty, or
     longer than one line (one trailing newline is allowed).

   There is **no fallback** to the environment. `ilmar config validate
   --check-environment` checks each file the same way. That only works
   inside the unit, where `$CREDENTIALS_DIRECTORY` exists, and it never
   prints a value. Today the model credential is read the same way. Once
   the gateway is wired (Mode 2), it reaches only the gateway sidecar,
   through the file-free hand-over of #120.

**Alternatives considered.**

| Option | At rest | Headless restarts | Verdict |
| --- | --- | --- | --- |
| `EnvironmentFile=` or plaintext `LoadCredential=` | plaintext on disk | yes | rejected (#117 review) |
| Encrypted user credentials (above) | ciphertext, bound to user and machine | yes | **proposed** |
| Kernel keyring, entered after each boot | memory only | until reboot | possible stricter mode: a reboot needs the operator |
| Desktop Secret Service (D-Bus keyring) | encrypted | needs an unlocked login session | not headless |
| System credential (TPM2) with a system unit | ciphertext | yes | needs root and a system unit |

**Limits of the proposal.** Anyone who can run code as the operator's user
can decrypt a user-scoped credential, just as they could read the process's
memory. Encryption protects copies, backups and disk access, not a
compromised account. Hosts with systemd older than 256 cannot use user-scoped
encryption.

**Requirements.** Use systemd 256 or later for user-scoped encryption
(`systemd-creds --user`). Older hosts (this repository's CI host and the
development container run 255) cannot encrypt user-scoped credentials. On
those hosts, keep `source = "environment"` and run Ilmar by hand, which is
how Mode 1 runs anyway.

## The gateway's own network

By default the model gateway reaches the provider through Podman's default
network, which other containers of the same user can share. Give it a network of
its own, once:

```sh
podman network create --disable-dns --opt isolate=strict ilmar-egress
```

and name it in the configuration:

```toml
[adapters.container_runtime]
options = { …, gateway_egress_network = "ilmar-egress" }
```

Containers on other networks then cannot connect to the gateway. `isolate=strict`
is what does this: a separate network without it can still be reached. If the
network is missing, the attempt fails; it never falls back to the default one.
It works with netavark 1.16.1 (Podman 5.7); an older version, such as Ubuntu
24.04's, does not know `strict`, and then no container starts on that network.

This does not limit where the gateway itself can connect: rootless Podman has no
rule for that. The gateway's code connects only to the configured upstream, over
TLS (ADR-0037).

## The Gate 2 rehearsal (ADR-0046)

Gate 2 needs evidence of unattended running, which Ilmar otherwise refuses. A
rehearsal allows it for a while, on the disposable repository only, within limits
a person states. It is a trial (ADR-0041), never a gate record.

It costs money: the agent makes real requests, up to the limits you give.

1. **Gate 1 must be recorded** and unrevoked, for the same repository ID and agent
   version.
2. **Comment on #96** as the maintainer, naming the repository ID, the expiry and
   every limit.
3. **Configure it.** Keep `[autonomy] mode = "supervised"`, set up the gateway
   (`ilmar.example.toml`, ADR-0044), and add:

   ```toml
   [supervisor]
   enabled = true
   rehearsal = true
   ```

   With `rehearsal = true`, only `ilmar run --loop --trial` does any work: the
   permanent loop and `ilmar run --once` exit 3.
4. **Authorize it.** Every option is required; there are no defaults.

   ```sh
   ilmar gate rehearsal --config <file> --as <you> \
     --repository-id <id> --repository <owner/name> --agent-version <x.y.z> \
     --expires-in 48h --max-executions 10 --max-spend-usd 5 --max-restarts 6 \
     --workspace-cap-usd 10 --supervisor systemd --disposable \
     --authorization https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-<n>
   ```

   `--max-restarts` counts every start of the loop while the rehearsal is in
   force, **the first one included**, and also starts that were refused. A retry
   after a crash counts as an execution today (#169), so leave some to spare.
5. **Add `--trial`** to the unit's `ExecStart`, and start the unit yourself.
6. **Afterwards**, remove `--trial` and both settings, and disable the unit.

It ends by itself: at its expiry, or when its starts, executions or spending are
used up, the loop exits 3, which the unit never restarts. To end it sooner, use
`ilmar gate end-trial`; to stop at once, use the kill switch. Revoking the Gate 1
record ends it too.

The kill switch always leaves a `kill-switch` suspension. To go on afterwards,
remove the file, run `ilmar resume`, and start the unit yourself.

## How restarts are bounded

Restarts are bounded twice, and the two bounds are independent of each other.

**Supervision is off by default** (ADR-0043 §3). Under systemd, `ilmar run
--loop` exits 3 (never restarted) unless `[supervisor] enabled = true`. That
setting loads only in `autonomous` mode (below), which needs its own gate record,
or for a Gate 2 rehearsal (above).

**1. systemd's own limits.** These are set in the unit:
- `Restart=on-failure`, with a delay that grows from `RestartSec=2min` to
  `RestartMaxDelaySec=2h` over `RestartSteps=6` (systemd 254 or later);
- at most `StartLimitBurst=10` starts per day (`StartLimitIntervalSec=1d`);
- exit 2 (blocked), exit 3 (configuration) and exit 78 (suspended) are
  never restarted (`RestartPreventExitStatus=2 3 78`), and a clean stop
  (exit 0) is never restarted either.

Each of systemd's delays is at least the start log's required gap for the
same restart (below), so every restart systemd makes is one Ilmar accepts. A
test simulates the schedule against the log.
- **systemd's growing delay does not shrink after a long healthy run**, so it
  can only be slower than the log, whose chain resets after a cooldown.
- **The exact formula of systemd's growth was not verified** against its
  source. Check it on your host before Gate 2:
  `systemctl --user show -p RestartUSecNext ilmar`. If systemd is ever
  faster, the log suspends: that is safe, but it needs you.
- **With systemd older than 254**, delete `RestartSteps` and
  `RestartMaxDelaySec`, and set `RestartSec=1h`. A shorter fixed delay
  (ADR-0033's 12 minutes) is suspended at the sixth start of a chain.

**2. Ilmar's own start log.** It works even if the unit is changed or
replaced.
- **What it records:** the first thing `ilmar run --loop` does, before
  reading the store or claiming ownership, is to append a record to
  `<state_dir>/coordinator/starts.log` and fsync it.
- **The defaults** (`[supervisor]`, ADR-0043; each may only be made stricter):
  - at least 60 seconds between starts (`min_interval_seconds`);
  - within a chain of restarts, each less than 6 hours after the one before
    (`cooldown_seconds`), a gap that doubles from 60 seconds up to one hour
    (`backoff_max_seconds`);
  - at most 6 starts per hour (`per_hour`);
  - at most 20 starts per UTC day (`per_day`).
- **On a breach:** Ilmar writes a `restart-loop` suspension and exits 78.
- **Clock rule:** a record dated in the future counts as recent, so a clock
  that went backwards can only make the limits stricter.
- **A broken log:** if the log is unreadable, unwritable or malformed, Ilmar
  exits 78 and starts nothing. This includes a record cut off by a crash.
  Inspect the file, remove the broken line and start again.
- **How long records are kept:** at least 72 hours, so a rehearsal's starts are
  all still counted at its end.
- **Manual runs:** `ilmar run --once` writes no record.

## Resuming after a restart loop

`ilmar resume --as <you>` lifts a `restart-loop` suspension only when a start
now would not breach the limits, backoff included. If it would, wait for the
window or the backoff to pass.
Resuming writes no start record. Fix the cause first: the service log
(`journalctl --user -u ilmar`) shows why each start failed.

## The autonomous gate record (ADR-0050)

A person writes, reviews and revokes the record. Without it, `ilmar run --loop`
in `autonomous` mode exits 3.

- **Recording:** `ilmar gate record --mode autonomous`, with the same options as
  for Gate 1 and `--evidence` naming the merged Gate 2 evidence. It is refused
  without an active Gate 1 record for the same repository ID and agent version,
  and without either a Gate 2 rehearsal that ran in this repository or five
  attended executions whose pull requests a person merged or closed.
- **Reviewing:** `ilmar gate review --config FILE --as NAME` shows the work since
  the last review and extends the record to 90 days from now. `ilmar gate show`
  says until when it holds.
- **While a loop is running,** it holds the instance: stop the service first, then
  record, review or revoke, and start it again. To stop work at once, use
  `ilmar suspend` or the kill switch.

For Ilmar's own repository, see [own-repository.md](own-repository.md).

## Autonomous mode (ADR-0050)

What the configuration needs on top of everything `supervised` needs:

```toml
[autonomy]
mode = "autonomous"

[supervisor]
enabled = true

[secrets]
source = "systemd-credentials"

[adapters.agent_runner.options]
model_route = "gateway"

[adapters.container_runtime.options]
gateway_egress_network = "ilmar-egress"   # a network only the gateway uses
```

The unit runs `ilmar run --loop`, without `--trial`.

- **It stops with exit 3, and is not restarted,** when either gate record is
  revoked, missing, for another repository or agent, when Gate 1 was recorded
  again after Gate 2, or when the 90 days are over. From two weeks before the end
  it writes one `notice:` line a day to the log.
- **It waits, and is not suspended,** while three of its pull requests are open.
  Merge or close one, and the next pass takes a new task.
- **It waits, and is not suspended, when the daily allowance is used up.** It
  goes on by itself after midnight UTC. The monthly allowance still suspends it.
- **`ilmar budget` shows three amounts for the day and the month.** "Spent" is
  what attempts have cost in final terms. "Reserved" is what running attempts
  hold: a try reserves its amount when it starts, and its real cost replaces the
  reservation when it ends. "Free" is the allowance minus spent and reserved, and
  never below 0.
- **Every suspension stays until a person resumes it** with `ilmar resume`, also
  after an outage has passed.

## Corrections (ADR-0048)

A correction is a second try at a change whose checks failed. When an open change
request has failed checks on its latest commit, the next pass starts an agent run on
the same task, adding a commit to the same change request. The agent is given the
output of the failed checks. Corrections go before new tasks.

It is off by default. To turn it on, set in `[limits]`:

```toml
max_corrections = 1   # 0 (off, the default), 1 or 2
```

This is the number of corrections a task may get after its first success.

- **Taking `ilmar:ready` off the ticket stops it.** No further correction starts for
  that ticket.
- **The GitHub token needs `Actions: read only`** to read the logs of failed checks.
  Without it, the agent gets only the names of the failed checks, not their output.
