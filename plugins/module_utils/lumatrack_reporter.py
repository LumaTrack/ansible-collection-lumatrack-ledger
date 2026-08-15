"""Reporting logic for the LumaTrack callback plugin.

Kept separate from the callback so it imports no Ansible and can be tested
with the standard library alone. Standard library only, no third-party
dependencies: a callback plugin runs inside whatever interpreter the control
node happens to have, and asking operators to pip-install into it to get
telemetry is a good way to have no telemetry.

The API contract this speaks to is POST /api/v1/runs, bearer-authenticated.
See docs/api-reference.md and docs/recording-runs.md.
"""

import json
import os
import re
import urllib.error
import urllib.request
import uuid

DEFAULT_TIMEOUT = 10
RUNS_PATH = "/api/v1/runs"

# Almost every control node reports to the hosted service, so an unset url is
# that rather than a mistake. A custom host stays configurable for anyone
# running LumaTrack on their own domain.
DEFAULT_BASE_URL = "https://lumatrack.io"

# Server-side maxima from the /runs request schema (core/api.py).
MAX_EXTERNAL_ID = 200
MAX_FAILURE_REASON = 200

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


class RunResult:
    """The outcome of one report attempt.

    Never an exception: a telemetry call that raises would take down the play
    it is measuring, which is the opposite of the point.
    """

    def __init__(self, ok, status_code=None, message="", held=False, deduplicated=False):
        self.ok = ok
        self.status_code = status_code
        self.message = message
        self.held = held
        self.deduplicated = deduplicated

    def __repr__(self):
        return f"RunResult(ok={self.ok}, status_code={self.status_code}, message={self.message!r})"


def parse_mapping(raw):
    """Parse `playbook=slug,other=slug` into a dict.

    Entries without an `=` are skipped rather than raising: a typo in an
    environment variable should cost you one mapping, not the whole run.
    """
    mapping = {}
    for entry in (raw or "").split(","):
        if "=" not in entry:
            continue
        name, _, slug = entry.partition("=")
        name, slug = name.strip(), slug.strip()
        if name and slug:
            mapping[name] = slug
    return mapping


def slugify(value):
    return _SLUG_STRIP.sub("-", (value or "").lower()).strip("-")


def resolve_slug(playbook_path, explicit=None, mapping=None):
    """Which automation slug this playbook reports against.

    Precedence: an explicit slug, then the mapping (matched on full path,
    file name, then stem), then the slugified file stem. The fallback is a
    convenience; an explicit mapping is what you want in production, because
    renaming a playbook file should not silently start a new automation.
    """
    if explicit:
        return explicit.strip()
    path = playbook_path or ""
    if not path:
        return ""
    name = os.path.basename(path)
    stem = name.rsplit(".", 1)[0] if "." in name else name
    for key in (path, name, stem):
        if mapping and key in mapping:
            return mapping[key]
    return slugify(stem)


def status_from_counts(failures=0, unreachable=0):
    """A play with failed or unreachable hosts is a failed run.

    Unreachable counts as failure because a host Ansible never contacted did
    not do the work, and a ledger that books it as a save is lying.
    """
    return "failure" if (failures or unreachable) else "success"


def resolve_external_id(env=None):
    """An idempotency key for this execution.

    Under AWX/AAP the job id is the natural one: a retried job reports the
    same id, so LumaTrack dedupes it (HTTP 200) instead of double-counting.
    Outside AWX there is nothing stable to derive, so a fresh uuid keeps each
    execution distinct without inventing a false identity.
    """
    env = os.environ if env is None else env
    explicit = (env.get("LUMATRACK_EXTERNAL_ID") or "").strip()
    if explicit:
        return explicit
    for key in ("AWX_JOB_ID", "JOB_ID", "TOWER_JOB_ID"):
        job_id = (env.get(key) or "").strip()
        if job_id:
            return f"awx-{job_id}"
    return f"ansible-{uuid.uuid4()}"


def build_payload(
    slug,
    status,
    duration_seconds=None,
    units=None,
    external_id=None,
    failure_reason=None,
    metadata=None,
):
    """The /api/v1/runs body. Unset optional fields are omitted, never sent
    as null, so server-side defaults apply."""
    payload = {"automation": slug, "status": status, "source": "ansible"}
    if duration_seconds is not None and duration_seconds >= 0:
        payload["duration_seconds"] = int(round(duration_seconds))
    if units is not None and units >= 0:
        payload["units"] = int(units)
    if external_id:
        payload["external_id"] = str(external_id)[:MAX_EXTERNAL_ID]
    if failure_reason:
        payload["failure_reason"] = str(failure_reason)[:MAX_FAILURE_REASON]
    if metadata:
        payload["metadata"] = metadata
    return payload


def resolve_base_url(base_url):
    """Which host to report to. Unset means the hosted service."""
    return (base_url or "").strip().rstrip("/") or DEFAULT_BASE_URL


def post_run(base_url, api_key, payload, timeout=DEFAULT_TIMEOUT):
    """Record one run. Returns a RunResult and never raises."""
    if not api_key:
        return RunResult(
            False,
            message="LUMATRACK_KEY must be set; nothing was reported.",
        )
    url = resolve_base_url(base_url) + RUNS_PATH
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "lumatrack-ansible-callback",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return _result_from(response.status, response.read())
    except urllib.error.HTTPError as exc:
        return _result_from(exc.code, exc.read())
    except Exception as exc:  # noqa: BLE001 (telemetry never breaks the play)
        return RunResult(False, message=f"{type(exc).__name__}: {exc}")


def _result_from(status_code, raw):
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        data = {}
    if 200 <= status_code < 300:
        run = data.get("run") or {}
        return RunResult(
            True,
            status_code=status_code,
            held=bool(run.get("held")),
            deduplicated=bool(data.get("deduplicated")),
            message=data.get("warning") or "",
        )
    return RunResult(
        False,
        status_code=status_code,
        message=data.get("error") or f"HTTP {status_code}",
    )
