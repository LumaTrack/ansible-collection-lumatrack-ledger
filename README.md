# lumatrack.ledger

An Ansible callback plugin that records every playbook run, including the ones
that failed, as a priced run event in LumaTrack.

Enable it once in `ansible.cfg` and you never touch a playbook. There's no
task to add and no role to import.

## Install

```bash
ansible-galaxy collection install lumatrack.ledger
```

Standard library only. Nothing gets installed into your control node's Python.

## Set it up

```ini
# ansible.cfg
[defaults]
callbacks_enabled = lumatrack.ledger.lumatrack

[callback_lumatrack]
automation_map = site.yml=os-patching,backup.yml=nightly-backup
```

```bash
export LUMATRACK_KEY=lmt_your_ingest_key
```

The key is the only thing you have to set. Reporting goes to
`https://lumatrack.io` unless you point it somewhere else, which you only need
if you run LumaTrack on your own domain:

```bash
export LUMATRACK_URL=https://ledger.your-company.com
```

Use an ingest-scope key on a control node. It can record runs and it cannot
read your ledger back, so a key that leaks out of an AWX credential store
cannot be used to restate your history.

Run a playbook and you get one line at the end:

```
LumaTrack: recorded success run for 'os-patching'
```

## Configuration

Every option reads from `ansible.cfg` or an environment variable. The
environment is usually the right place for the key.

| Option | Environment variable | What it does |
|---|---|---|
| `url` | `LUMATRACK_URL` | Your LumaTrack host, no trailing path. Defaults to `https://lumatrack.io`; set it only for a self-hosted or custom domain |
| `key` | `LUMATRACK_KEY` | API key; ingest scope is enough |
| `automation` | `LUMATRACK_AUTOMATION` | Force every playbook onto one slug |
| `automation_map` | `LUMATRACK_AUTOMATION_MAP` | `playbook=slug` pairs, comma separated |
| `timeout` | `LUMATRACK_TIMEOUT` | Seconds to wait for the ingest call (default 10) |

There is also `LUMATRACK_EXTERNAL_ID` if you want to set the idempotency key
yourself.

An environment variable overrides the `ansible.cfg` value for the same option,
which is worth remembering when a mapping in the file appears to do nothing.

### Writing the mapping

One line is fine while it fits:

```ini
[callback_lumatrack]
automation_map = site.yml=os-patching,backup.yml=nightly-backup
```

Past a handful of playbooks, wrap it. `ansible.cfg` is read by `configparser`,
which joins indented continuation lines, and commas still separate the
entries — so every line except the last ends with one:

```ini
[callback_lumatrack]
automation_map =
    site.yml=os-patching,
    backup.yml=nightly-backup,
    compliance/cis-hardening.yml=cis-hardening,
    network/config-backup.yml=network-config-backup
```

Both forms parse to the same mapping. A fragment with no `=` is skipped rather
than raising, so a stray trailing comma costs nothing, and a typo costs you one
mapping instead of the whole run. `LUMATRACK_AUTOMATION_MAP` has no
continuation syntax, so from the environment it has to be a single line.

### Which automation a playbook reports against

In order: `automation` if set, then `automation_map` (matched on the full
path, then the file name, then the stem), then the slugified file stem, so
`Patch Windows.yml` becomes `patch-windows`.

Write the mapping out in production. The fallback is there so the first run
works without configuration, but it means renaming a playbook file quietly
starts reporting against a different automation, and you find out at QBR time.

## What gets sent

One `POST /api/v1/runs` per playbook execution, at the end:

```json
{
  "automation": "os-patching",
  "status": "success",
  "source": "ansible",
  "duration_seconds": 142,
  "units": 240,
  "external_id": "awx-99412",
  "metadata": {
    "playbook": "site.yml",
    "hosts": 240,
    "ok": 480,
    "changed": 231,
    "failures": 0,
    "unreachable": 0
  }
}
```

- **`status`** is `failure` when any task failed or any host was unreachable.
  A host Ansible never contacted did not do the work, so booking it as a save
  would be a lie. Tasks with `ignore_errors: true` do not count, because the
  play author already decided they are not failures.
- **`units`** is the host count, so a sweep over 240 machines can be valued
  differently from one over 3.
- **`external_id`** comes from the AWX/AAP job id when there is one
  (`AWX_JOB_ID`, `JOB_ID`, `TOWER_JOB_ID`), so a retried job dedupes instead
  of double-counting. Outside AWX there is nothing stable to derive from, so
  it generates a fresh id per execution.
- **`failure_reason`** is whichever failure happened first, because the first
  one is usually the cause and everything after it is the consequence.

## Roles, and what one run event covers

Roles are covered, because a role only ever runs inside a playbook and the
callback reports the playbook. A failure inside a role names both:

```
failure_reason: task failed: nginx_patch : Restart nginx
```

The unit of reporting is one playbook execution, not one role. A `site.yml`
that runs five roles produces a single run event against `site.yml`'s slug, and
the individual roles do not appear in the ledger. If a role is an automation
you want valued on its own, give it its own playbook and map that.

Ad-hoc `ansible` commands report nothing by default. The ad-hoc CLI skips
notification callbacks unless `bin_ansible_callbacks` is on:

```ini
[defaults]
bin_ansible_callbacks = True
```

Leaving it off is usually right. A one-off `ansible fleet -m ping` is not an
automation run with a manual baseline behind it. Turn it on and set
`LUMATRACK_AUTOMATION` for those invocations, because Ansible names the
synthetic playbook `__adhoc_playbook__` and the fallback turns that into a slug
called `adhoc-playbook`.

## Reporting never breaks your play

The callback catches everything. An unreachable LumaTrack, a bad key, a
timeout, a wrong slug: all of them print a warning and let the play finish
with its real exit status. Telemetry that can take down a patching run is not
worth having.

A slug LumaTrack does not recognise comes back as a 404 and a warning naming
the slug.

## AWX and Ansible Automation Platform

Set the four environment variables on the job template or in a custom
credential type. The job id becomes the `external_id` on its own, so retried
jobs dedupe.

If you would rather not touch the control node at all, AWX can post the same
thing from a webhook notification template instead. That path is documented
in the [open-source starter kit](https://github.com/LumaTrack/automation-roi-starter).

## Try it

```bash
export LUMATRACK_KEY=lmt_your_ingest_key
export LUMATRACK_AUTOMATION=os-patching
ansible-playbook -i 'localhost,' -c local examples/patch-servers.yml
```

Uncomment the last task in that playbook to watch a failed run report as
`status=failure`.

The rest of `examples/` covers the cases worth seeing before you trust the
numbers. They share `examples/ansible.cfg`, so run them from that directory
with the two environment variables set:

| Command | What lands in the ledger |
|---|---|
| `ansible-playbook -i inventory.ini patch-fleet.yml` | `success`, `units=3`; the `ignore_errors` task shows as ignored and does not spoil it |
| `ansible-playbook -i inventory.ini backup-configs.yml` | `failure`, `failure_reason: task failed: Write config to the archive`, though two of three hosts succeeded |
| `ansible-playbook -i inventory-unreachable.ini patch-fleet.yml` | `failure`, `failure_reason: unreachable: Check the host answers`, `metadata.unreachable: 1` |

## Tests

```bash
python3 -m unittest discover -s tests -v
```

They import no Ansible and hit a real stub HTTP server on a loopback port, so
the request line, headers and body are asserted as they go over the socket.

## License

MIT, see [LICENSE](LICENSE).

---

Built by the team behind [LumaTrack](https://lumatrack.io/?utm_source=ansible-collection&utm_medium=readme),
which turns run events into a value figure a finance team can check. The
plugin works against any LumaTrack host, including a
[free workspace](https://lumatrack.io/signup/?utm_source=ansible-collection&utm_medium=readme).
