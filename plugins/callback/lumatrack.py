# Copyright (c) 2026 LumaTrack
# MIT licensed, see LICENSE
"""Report every playbook run to LumaTrack, including the ones that failed."""

# No `from __future__` or `__metaclass__` boilerplate: meta/runtime.yml pins
# ansible-core >= 2.15, which requires Python 3.9 or newer on the control node,
# so the Python 2 compatibility shims collections used to carry are dead weight.
import os
import time

from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
  name: lumatrack
  type: notification
  short_description: Record each playbook run in LumaTrack
  version_added: "1.0.0"
  description:
    - Posts one run event per playbook execution to the LumaTrack ingest API.
    - A play with failed or unreachable hosts reports as a failure. Failures cost
      money and save nothing, and a ledger that only hears about the good runs
      is marketing.
    - Uses the Python standard library only, so nothing needs installing into
      the control node's interpreter.
    - Roles are covered, since a role runs inside a playbook. The unit is one
      playbook execution though, so a playbook running five roles reports one
      run event against the playbook's slug, not five. Give a role its own
      playbook when it needs valuing on its own.
    - Ad-hoc C(ansible) commands report nothing unless C(bin_ansible_callbacks)
      is enabled, because the ad-hoc CLI does not load notification callbacks.
      With it on, set I(automation) for those commands, because Ansible names
      the synthetic playbook C(__adhoc_playbook__) and the fallback turns that
      into a slug called C(adhoc-playbook).
  options:
    url:
      description:
        - Base URL of your LumaTrack host, with no trailing path.
        - Leave it unset for the hosted service. Set it when you run LumaTrack
          on your own domain.
      type: str
      default: https://lumatrack.io
      env:
        - name: LUMATRACK_URL
      ini:
        - section: callback_lumatrack
          key: url
    key:
      description:
        - A LumaTrack API key. An ingest-scope key is enough, and is what you want
          on a control node, because it can record runs but cannot read your
          ledger back.
      type: str
      env:
        - name: LUMATRACK_KEY
      ini:
        - section: callback_lumatrack
          key: key
    automation:
      description:
        - Force every playbook to report against this one automation slug.
        - Takes precedence over I(automation_map).
      type: str
      env:
        - name: LUMATRACK_AUTOMATION
      ini:
        - section: callback_lumatrack
          key: automation
    automation_map:
      description:
        - Explicit playbook-to-slug mapping, as C(site.yml=os-patching,backup.yml=nightly-backup).
        - Matched against the playbook's full path, then its file name, then its
          stem. Anything unmatched falls back to the slugified file stem.
        - Prefer this in production. Without it, renaming a playbook file quietly
          starts reporting against a different automation.
        - In C(ansible.cfg) the value may be one line, or spread over several
          indented continuation lines once it stops being readable. Entries are
          separated by commas either way, so every wrapped line except the last
          needs a trailing comma. A fragment without an C(=) is skipped rather
          than raising, which makes a stray trailing comma harmless.
        - The environment variable takes precedence over the C(ansible.cfg)
          value, and has to be a single line.
      type: str
      env:
        - name: LUMATRACK_AUTOMATION_MAP
      ini:
        - section: callback_lumatrack
          key: automation_map
    timeout:
      description: Seconds to wait for the ingest call.
      type: int
      default: 10
      env:
        - name: LUMATRACK_TIMEOUT
      ini:
        - section: callback_lumatrack
          key: timeout
"""

# Every line is commented: ansible-doc parses EXAMPLES as YAML, and an ini
# snippet is not YAML.
EXAMPLES = """
# In ansible.cfg:
#
#   [defaults]
#   callbacks_enabled = lumatrack.ledger.lumatrack
#
#   [callback_lumatrack]
#   url = https://lumatrack.io
#   automation_map = site.yml=os-patching,backup.yml=nightly-backup
#
# The same mapping, wrapped once there are more than a handful. Continuation
# lines are indented, and the comma still separates entries, so every line but
# the last ends with one:
#
#   [callback_lumatrack]
#   automation_map =
#       site.yml=os-patching,
#       backup.yml=nightly-backup,
#       compliance/cis-hardening.yml=cis-hardening
#
# Or entirely from the environment, where it has to be a single line:
#
#   export LUMATRACK_URL=https://lumatrack.io
#   export LUMATRACK_KEY=lmt_your_ingest_key
#   export LUMATRACK_AUTOMATION_MAP=site.yml=os-patching
"""

try:
    from ansible_collections.lumatrack.ledger.plugins.module_utils import (
        lumatrack_reporter as reporter,
    )
except ImportError:
    # Also usable as a loose plugin in a `callback_plugins/` directory, where
    # there is no `ansible_collections` package to import through.
    import sys

    sys.path.insert(
        0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "module_utils")
    )
    import lumatrack_reporter as reporter


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "lumatrack.ledger.lumatrack"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self):
        super().__init__()
        self._started_at = None
        self._playbook_path = ""
        self._failure_reason = ""

    def v2_playbook_on_start(self, playbook):
        self._started_at = time.time()
        self._playbook_path = getattr(playbook, "_file_name", "") or ""

    def v2_runner_on_failed(self, result, ignore_errors=False):
        # ignore_errors means the play author decided this is not a failure, so
        # neither does the ledger.
        if ignore_errors:
            return
        self._remember_reason(result, "task failed")

    def v2_runner_on_unreachable(self, result):
        self._remember_reason(result, "unreachable")

    def _remember_reason(self, result, prefix):
        """Keep the FIRST reason, not the last: the first thing that broke is
        usually the cause, and everything after it is the consequence."""
        if self._failure_reason:
            return
        try:
            task = result._task.get_name()
        except Exception:  # noqa: BLE001
            task = ""
        self._failure_reason = f"{prefix}: {task}" if task else prefix

    def v2_playbook_on_stats(self, stats):
        try:
            self._report(stats)
        except Exception as exc:  # noqa: BLE001
            # Telemetry must never take down the play it measures.
            self._display.warning(f"LumaTrack report failed: {exc}")

    def _report(self, stats):
        hosts = sorted(stats.processed.keys())
        failures = sum(stats.failures.get(host, 0) for host in hosts)
        unreachable = sum(stats.dark.get(host, 0) for host in hosts)
        status = reporter.status_from_counts(failures=failures, unreachable=unreachable)

        slug = reporter.resolve_slug(
            self._playbook_path,
            explicit=self.get_option("automation"),
            mapping=reporter.parse_mapping(self.get_option("automation_map")),
        )
        if not slug:
            self._display.warning(
                "LumaTrack: could not determine an automation slug for this playbook; "
                "set LUMATRACK_AUTOMATION or LUMATRACK_AUTOMATION_MAP. Nothing was reported."
            )
            return

        duration = time.time() - self._started_at if self._started_at else None
        payload = reporter.build_payload(
            slug=slug,
            status=status,
            duration_seconds=duration,
            # Hosts processed, so a sweep over 240 machines can be valued
            # differently from one over 3 (per-unit valuation).
            units=len(hosts),
            external_id=reporter.resolve_external_id(),
            failure_reason=self._failure_reason if status == "failure" else None,
            metadata={
                "playbook": os.path.basename(self._playbook_path),
                "hosts": len(hosts),
                "ok": sum(stats.ok.get(host, 0) for host in hosts),
                "changed": sum(stats.changed.get(host, 0) for host in hosts),
                "failures": failures,
                "unreachable": unreachable,
            },
        )

        result = reporter.post_run(
            self.get_option("url"),
            self.get_option("key"),
            payload,
            timeout=self.get_option("timeout"),
        )
        if result.ok:
            note = " (replay, already recorded)" if result.deduplicated else ""
            if result.held:
                note = " (held: the plan's run cap is reached)"
            self._display.display(f"LumaTrack: recorded {status} run for '{slug}'{note}")
        else:
            self._display.warning(f"LumaTrack report failed: {result.message}")
