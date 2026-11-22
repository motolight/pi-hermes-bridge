"""Origin delivery: hand the finished result back to whoever asked for it.

Why this exists (the 2026-10-07 incident)
-----------------------------------------
Until V1.4 the *user-visible* delivery of a finished job was entirely a
prompt instruction inside the wake run: the woken Hermes session was told to
run `hermes send -t <platform>:<chat_id>` or
`hermes --resume <ui_session_id> chat -q ... -Q` with its own terminal tool.
That path failed silently, three times over, and nothing reached the user:

1. the wake run executes in a **webhook** session, which has no channel a
   human can answer on -- when the dangerous-command approval gate fires
   there, the prompt goes into the route's log-only sink and the tool call
   simply blocks until `approvals.timeout` (60 s here) and is then denied
   fail-closed (`tools/approval.py:745-747`, "Silence is not consent");
2. the delivery command itself trips that gate as often as not, because the
   gate regex-matches the WHOLE command line, and the one-shot
   `chat -q "<free-form outcome text>"` interpolates untrusted result text
   into it (an outcome mentioning "systemctl restart x" is detected as
   "stop/restart system service");
3. after the third 60-second denial the model gave up, and its final reply
   went to the route's `deliver: log` sink -- so the job's `wake.delivered`
   was `true` (the wake POST was accepted) while the user saw nothing.

So delivery must not depend on a model's shell command.  This module runs
the Hermes CLI **directly as a subprocess, argv-only, never through a shell**
(outside the agent's terminal tool, so the approval gate is not involved at
all and quoted result text cannot be re-interpreted as a command), STRICTLY
by the job's recorded `origin`, with a hard timeout and no retries.

Policy (fixed, no configuration of routes)
------------------------------------------
* `origin.platform` is a messaging platform WITH a usable chat id ->
  `hermes send -t
  <platform>:<chat_id>[:<thread_id>] <text> -q`
* `origin.platform == "webui"` **with a usable session id** -> no Hermes CLI at
  all (V1.5): a durable
  spool request is written into the job directory and the bridge's Hermes
  plugin injects the completion into Hermes' own native background-completion
  pipeline, in-process, in the backend that hosts the session.  Running
  `hermes --resume ... chat -q` against a live webui session raced the
  backend's lease and in-memory history and orphaned user-like messages --
  see docs/WEBUI_COMPLETION_EVENT_SPEC.md.
* the origin names **no channel a human can read** -- empty, `webhook`,
  `local`, an unknown platform, a messaging platform with no usable chat id,
  or a `webui` origin with no usable session id -- -> nothing is delivered
  **along the origin**.  When the operator has configured a
  **fallback channel** (`fallback_channel` in `wake.json`, e.g.
  `"telegram:261266401"`, or the `PI_BRIDGE_DELIVERY_FALLBACK` env var) that
  one summary goes there instead, once, recorded as
  `channel: "<platform>-fallback"`.

  The fallback is **opt-in and off by default** (no `fallback_channel` = the
  old "deliver nowhere" behaviour, byte for byte), it is **never retried**,
  and its target comes **only from the operator's own config file or
  environment** -- never from a job, its `origin` or its result text.  A `webui`
  origin WITH a usable session id never uses it either: that delivery is the
  native completion event and runs no Hermes CLI at all (see
  docs/WEBUI_COMPLETION_EVENT_SPEC.md); only a `webui` origin with no usable
  session id -- no channel at all -- falls back, and it falls back to a plain
  `send`, never to a `chat -q` resume.

Configuration (same file as the wake notifier; `~/.local/state/pi-bridge/wake.json`)
-------------------------------------------------------------------------------------

    {"enabled": true, "url": "...", "secret": "...",
     "origin_delivery": true,          # false -> this module is a no-op
     "hermes_bin": "",                 # optional absolute path
     "delivery_timeout": 240,          # seconds, SIGTERM then SIGKILL
     "delivery_max_chars": 1200,       # size of the delivered summary
     "fallback_channel": ""}           # e.g. "telegram:261266401" (opt-in)

`origin_delivery` defaults to **true**, and it is **independent of the wake
notifier**: `wake.json` `{"enabled": false}` silences the wake POST but not the
delivery.  `"origin_delivery": false` is the kill switch for delivery (V1.3
log-only behaviour).  The Hermes binary is discovered as `PI_BRIDGE_HERMES_BIN` >
`hermes_bin` > `PATH`, so tests (and odd installs) can point it at a stub.
The text is a plain summary; `MEDIA:` line prefixes and `[[as_document]]`
are neutralised so a result can never turn into a file attachment.

Robustness contract (identical to wake.py)
------------------------------------------
This module MUST NEVER change a job's status and MUST NEVER raise into the
runner.  Every outcome -- including "nothing to do" -- is recorded in the
job's `delivery` field and in runner.log.  A delivery failure is data, not
an error: `pi_status` remains the durable source of truth either way.
"""
from __future__ import annotations

import json
import os
import re
import signal
import shutil
import subprocess
import time

from . import hq_binding, state, wake, webui_event

# Platforms whose chats a human reads asynchronously; `hermes send` reaches
# them by bot token.  Anything else is not a delivery target.
MESSAGING_PLATFORMS = frozenset({
    "telegram", "discord", "slack", "signal", "whatsapp",
    "mattermost", "matrix",
})
WEBUI_PLATFORM = "webui"

# A webui delivery is a real agent turn in the user's session: startup plus
# one (often slow, often large-history) model call.  90 s was measured too
# tight on a 46k-token session behind a local model -- the message landed but
# the resumed answer was cut off -- so the default is generous and the runner
# unit (TimeoutStartSec=infinity) is expected to stay alive that long.
DEFAULT_TIMEOUT = 240.0
DEFAULT_MAX_CHARS = 1200
MAX_TIMEOUT = 900.0
# SIGTERM grace before SIGKILL, so the CLI can close its session cleanly.
TERM_GRACE = 10.0
MIN_TIMEOUT = 1.0
OUTPUT_KEEP = 300
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

# Reasons that mean "this job's origin names no channel a human reads".  Only
# these may fall back to the operator's fallback channel.  A webui origin WITH
# a session id is deliberately absent: its delivery is the native completion
# event (never a CLI).  hermes-binary-not-found is a misconfiguration, not a
# missing channel -- a fallback would fail on the very same missing binary.
FALLBACK_ELIGIBLE_REASONS = frozenset({
    "no-origin", "no-delivery-channel", "no-chat-id", "no-webui-session-id",
})

# Reason codes recorded in job["delivery"]["reason"] (never a secret).
REASON_OK = "ok"


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------

def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def load_config() -> dict:
    """Delivery knobs from wake.json.  Missing/broken -> safe defaults.

    Shares wake.json with the notifier on purpose: one operator knob per
    feature, and the secret is read by wake.load_config() alone (never
    re-exposed here).
    """
    raw = {}
    try:
        with open(wake.config_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            raw = data
    except (FileNotFoundError, OSError, json.JSONDecodeError,
            UnicodeDecodeError):
        raw = {}
    enabled = raw.get("origin_delivery")
    out = {
        "enabled": True if enabled is None else bool(enabled),
        "hermes_bin": str(raw.get("hermes_bin") or "").strip(),
        "timeout": _env_float("PI_BRIDGE_DELIVERY_TIMEOUT",
                              raw.get("delivery_timeout")
                              if isinstance(raw.get("delivery_timeout"),
                                            (int, float)) else
                              DEFAULT_TIMEOUT),
        "max_chars": _env_float("PI_BRIDGE_DELIVERY_MAX_CHARS",
                                raw.get("delivery_max_chars")
                                if isinstance(raw.get("delivery_max_chars"),
                                              (int, float)) else
                                DEFAULT_MAX_CHARS),
        # Operator-owned fallback target ("platform:chat_id[:thread]").
        # Env wins over the file, exactly like hermes_bin.  Never derived
        # from a job.
        "fallback_channel": (os.environ.get("PI_BRIDGE_DELIVERY_FALLBACK")
                             or str(raw.get("fallback_channel") or "")),
    }
    out["timeout"] = min(MAX_TIMEOUT, max(MIN_TIMEOUT, out["timeout"]))
    out["max_chars"] = max(200, int(out["max_chars"]))
    return out


def discover_hermes_bin(cfg: dict) -> str:
    """PI_BRIDGE_HERMES_BIN > wake.json hermes_bin > PATH ('' if none)."""
    env = (os.environ.get("PI_BRIDGE_HERMES_BIN") or "").strip()
    if env:
        return env
    if cfg.get("hermes_bin"):
        return str(cfg["hermes_bin"])
    return shutil.which("hermes") or ""


# ---------------------------------------------------------------------------
# message text (plain text, never an attachment, never a command)
# ---------------------------------------------------------------------------

def _one_line(text: str, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def sanitize_text(text: str) -> str:
    """Neutralise the two markers Hermes' send path interprets.

    `MEDIA:<path>` becomes a native attachment (and is stripped from the
    body) and `[[as_document]]` forces document delivery; both are meaningful
    *content* inside a Pi result, so they are defanged rather than dropped.
    """
    text = re.sub(r"(?m)^MEDIA:", "[MEDIA:]", text)
    return text.replace("[[as_document]]", "")


def build_text(job: dict, max_chars: int) -> str:
    """The delivered summary: a fixed header, then the result (or error).

    Starts with a stable, non-flag-looking prefix so the text can never be
    parsed as an option by the CLI it is passed to.
    """
    status = job.get("status") or "finished"
    label = "выполнена" if status == "completed" else "завершилась ошибкой"
    header = (f"Pi-задача {job.get('job_id')} (turn "
              f"{len(job.get('turns') or [])}) {label}: "
              f"{_one_line(job.get('task') or '', 120)}")
    body = job.get("final_result") if status == "completed" else None
    if not body:
        body = job.get("error") or ""
    body = sanitize_text(str(body).strip())
    budget = max(200, max_chars - len(header) - 2)
    if len(body) > budget:
        body = body[:budget] + "…"
    text = f"{header}\n\n{body}" if body else header
    return text[:max_chars]


# ---------------------------------------------------------------------------
# target planning (pure: no subprocess, testable directly)
# ---------------------------------------------------------------------------

def parse_fallback(spec: str) -> dict | None:
    """Parse the operator's fallback target 'platform:chat_id[:thread_id]'.

    Returns {platform, target} or None.  Anything malformed, empty or not a
    messaging platform disables the fallback -- it never degrades into 'send
    somewhere vague'.  The value is read from wake.json / the environment by
    the operator, never from a job.
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    parts = [p.strip() for p in spec.split(":")]
    if len(parts) not in (2, 3):
        return None
    platform, chat = parts[0].lower(), parts[1]
    thread = parts[2] if len(parts) == 3 else ""
    if (platform not in MESSAGING_PLATFORMS or not chat
            or not ID_RE.fullmatch(chat)):
        return None
    if thread and not ID_RE.fullmatch(thread):
        return None
    target = f"{platform}:{chat}" + (f":{thread}" if thread else "")
    return {"platform": platform, "target": target}


def _binary_ok(hermes_bin: str) -> bool:
    """A usable CLI: discovered, and an existing file (not a dangling path)."""
    return bool(hermes_bin) and os.path.isfile(hermes_bin)


def _nowhere(reason: str, fallback: dict | None, hermes_bin: str,
             text: str) -> dict:
    """An origin with no channel: the operator's fallback, or genuinely nowhere."""
    if (fallback and reason in FALLBACK_ELIGIBLE_REASONS
            and _binary_ok(hermes_bin)):
        # The binary check matters only on the webui path: for a messaging
        # origin a missing binary already returned hermes-binary-not-found
        # above.  Planning a `send` without a runnable CLI would report a
        # lie (`not-runnable`) and burn the one-shot `attempted` marker.
        return {
            "kind": "send-fallback",
            # The channel name says *why* the message went out (the origin
            # had no channel), not only where: `telegram-fallback`.
            "channel": f"{fallback['platform']}-fallback",
            "argv": [hermes_bin, "send", "-t", fallback["target"], text, "-q"],
            "reason": None,
            "target": fallback["target"],
        }
    return {"kind": None, "channel": None, "argv": None, "reason": reason}


def plan(job: dict, hermes_bin: str, text: str,
         fallback: dict | None = None) -> dict:
    """What delivery would look like for this job: {kind, channel, argv, reason}.

    `kind` is None for "deliver nowhere" (that is a *success* per policy, not
    a failure: there simply is no user channel, and the operator turned no
    fallback on).  `kind == "send-fallback"` is the operator's configured
    fallback channel, used only when the origin names no channel at all; its
    `target` key carries the real address for the log.  `argv` is None for
    "webui-event": that delivery is a durable spool request consumed by the
    bridge's Hermes plugin in-process (V1.5, see
    docs/WEBUI_COMPLETION_EVENT_SPEC.md) -- it never runs a Hermes CLI and
    needs no hermes binary.
    """
    origin = job.get("origin") if isinstance(job.get("origin"), dict) else {}
    platform = origin.get("platform") or ""
    if platform == "webhook":
        # HQ-20261123-008: a webhook session is no channel a human reads --
        # unless the operator bound its ROUTE to their own WebUI chat
        # (`pi-bridge hq-bind`).  The destination then is that recorded
        # session id and nothing else (see pi_bridge/hq_binding.py); the
        # delivery itself rides the same native completion-event path a
        # webui-origin job uses below: no CLI, no second resume, no retry.
        # Without a binding the pre-binding behaviour is untouched.
        bound = hq_binding.lookup(origin)
        if bound:
            return {
                "kind": "webui-event",
                "channel": f"webui:{bound['ui_session_id']}",
                "argv": None,
                "reason": None,
            }
    if platform == WEBUI_PLATFORM:
        sid = origin.get("ui_session_id") or origin.get("chat_id") or ""
        if not sid or not ID_RE.fullmatch(sid):
            # No session to inject into: there is no channel here either, so
            # the operator's fallback applies (a webui job is still never
            # delivered by a CLI -- `send` is not a `chat -q` resume).
            return _nowhere("no-webui-session-id", fallback, hermes_bin, text)
        return {
            "kind": "webui-event",
            "channel": f"webui:{sid}",
            "argv": None,
            "reason": None,
        }
    if not hermes_bin:
        return {"kind": None, "channel": None, "argv": None,
                "reason": "hermes-binary-not-found"}
    if not os.path.isfile(hermes_bin):
        # An explicit PI_BRIDGE_HERMES_BIN / hermes_bin that points nowhere is
        # a misconfiguration, and it must read as one rather than as an
        # OSError from subprocess.
        return {"kind": None, "channel": None, "argv": None,
                "reason": "hermes-binary-not-found"}
    if platform in MESSAGING_PLATFORMS:
        chat = origin.get("chat_id") or ""
        if not chat or not ID_RE.fullmatch(chat):
            return _nowhere("no-chat-id", fallback, hermes_bin, text)
        target = f"{platform}:{chat}"
        thread = origin.get("thread_id") or ""
        if thread and ID_RE.fullmatch(thread):
            target += f":{thread}"
        return {
            "kind": "send",
            "channel": target,
            "argv": [hermes_bin, "send", "-t", target, text, "-q"],
            "reason": None,
        }
    return _nowhere("no-delivery-channel" if platform else "no-origin",
                    fallback, hermes_bin, text)


# ---------------------------------------------------------------------------
# job-state bookkeeping
# ---------------------------------------------------------------------------

FIELDS = ("attempted", "ok", "channel", "kind", "reason", "error", "turn",
          "at")


def blank_state() -> dict:
    return {"attempted": False, "ok": False, "channel": None, "kind": None,
            "reason": None, "error": None, "turn": None, "at": None}


def normalize_state(job: dict) -> dict:
    d = job.get("delivery") if isinstance(job.get("delivery"), dict) else {}
    out = blank_state()
    for k in FIELDS:
        if k in d:
            out[k] = d[k]
    out["attempted"] = bool(out["attempted"])
    out["ok"] = bool(out["ok"])
    if isinstance(out["error"], str):
        out["error"] = out["error"][:300]
    return out


def _update(job_id: str, **fields) -> None:
    """Merge delivery fields into job.json under the lock (best effort)."""
    try:
        with state.job_lock(job_id):
            job = state.load_job(job_id)
            d = normalize_state(job)
            d.update(fields)
            job["delivery"] = d
            state.save_job(job)
    except Exception:
        pass


def _log(jd, msg: str) -> None:
    try:
        with open(jd / "runner.log", "a", encoding="utf-8") as f:
            f.write(f"{state.now_iso()} pid={os.getpid()} {msg}\n")
    except OSError:
        pass


class _DeliveryTimeout(Exception):
    """The delivery CLI outran its hard budget (already terminated)."""


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    """Signal the delivery CLI's whole process group.

    The hermes CLI may hand its pipes to a grandchild (client, gateway
    connection); signalling only the direct child would then leave the pipes
    open and `communicate()` blocked *after* the deadline -- precisely the
    hang this budget exists to prevent.
    """
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _run_bounded(argv: list, timeout: float) -> tuple:
    """Run argv to completion, or terminate its process group at the deadline.

    Never a shell, never a queue: argv only, output captured, own process
    group, SIGTERM before SIGKILL, and a bounded drain after the kill so a
    lingering descendant can never pin the runner past its budget.
    """
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", err or ""
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.communicate(timeout=TERM_GRACE)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            try:  # last bounded read; anything left is not worth waiting for
                proc.communicate(timeout=TERM_GRACE)
            except subprocess.TimeoutExpired:
                pass
        raise _DeliveryTimeout()


def _classify_returncode(stderr: str) -> str:
    """Map the CLI's typed refusal line to a reason code (no retry either way)."""
    m = re.search(r"hermes-refusal-reason:\s*([A-Z_]{1,64})", stderr or "")
    if m:
        return m.group(1).lower()
    if "Session not found" in (stderr or ""):
        return "session-not-found"
    return "cli-failed"


# ---------------------------------------------------------------------------
# entry point (runner calls this right after a terminal turn was persisted)
# ---------------------------------------------------------------------------

def deliver_result(job_id: str, turn_n: int) -> dict:
    """Deliver turn `turn_n` of `job_id` to its origin.  Never raises.

    Returns a small dict for runner.log.  Blocks for at most the configured
    timeout: a delivery is a courtesy, never a queue.
    """
    try:
        return _deliver(job_id, turn_n)
    except Exception as e:  # absolute guarantee for the caller
        try:
            _update(job_id, attempted=True, ok=False,
                    reason="internal", error=f"{type(e).__name__}",
                    turn=turn_n, at=state.now_iso())
        except Exception:
            pass
        return {"ok": False, "reason": f"internal:{type(e).__name__}"}


def _deliver(job_id: str, turn_n: int) -> dict:
    jd = state.job_dir(job_id)
    cfg = load_config()
    if not cfg["enabled"]:
        return {"ok": False, "reason": "disabled"}

    job = state.load_job(job_id)
    if len(job.get("turns") or []) > turn_n or job.get("cancel_requested"):
        # A newer turn (or a cancel) owns the outcome now; a stale summary
        # in the user's chat is worse than no summary.
        return {"ok": False, "reason": "superseded"}
    if (job.get("delivery") or {}).get("turn") == turn_n and \
            (job.get("delivery") or {}).get("attempted"):
        return {"ok": False, "reason": "already-attempted"}

    text = build_text(job, cfg["max_chars"])
    hermes = discover_hermes_bin(cfg)
    p = plan(job, hermes, text, parse_fallback(cfg["fallback_channel"]))
    # What the log shows: a fallback names the channel it *replaced* plus the
    # real address it used, so an operator can always tell the two apart.
    where = p["channel"] or "nowhere"
    if p.get("target") and p["target"] != p["channel"]:
        where = f"{p['channel']} -> {p['target']}"

    if p["kind"] is None:
        # Nothing to do is the normal outcome for local/unknown origins.
        reason = p["reason"]
        attempted = reason in ("hermes-binary-not-found",)
        _update(job_id, attempted=attempted, ok=False, channel=None,
                kind=None, reason=reason, error=None, turn=turn_n,
                at=state.now_iso())
        _log(jd, f"turn {turn_n} delivery: nothing delivered ({reason})")
        return {"ok": False, "reason": reason}

    if p["kind"] == "webui-event":
        # V1.5: never a second agent turn in a second process.  Record a
        # durable request; the bridge plugin inside the Hermes process that
        # hosts the session injects it into Hermes' native completion
        # pipeline (webui_event module).  No subprocess, no lease contact.
        status = "completed" if job.get("status") == "completed" \
            else "failed"
        goal = (f"Pi job {job_id} (turn {turn_n}): "
                f"{' '.join((job.get('task') or '').split())[:120]}")
        webui_event.write_request(
            job_id, ui_session_id=p["channel"].split(":", 1)[1],
            turn=turn_n, text=text, status=status,
            goal=goal,
            error=None if status == "completed" else
            str(job.get("error") or job.get("status") or "failed"))
        webui_event.record_queued(job_id, p["channel"])
        _log(jd, f"turn {turn_n} delivery -> {p['channel']}: queued as a "
                 "native completion event (no CLI resume, no retry)")
        return {"ok": False, "reason": "queued", "channel": p["channel"],
                "kind": "webui-event"}

    started = time.monotonic()
    _log(jd, f"turn {turn_n} delivery -> {where} ({p['kind']}, "
             f"{len(text)} chars)")
    try:
        rc, out, err = _run_bounded(p["argv"], cfg["timeout"])
    except _DeliveryTimeout:
        dur = time.monotonic() - started
        _update(job_id, attempted=True, ok=False, channel=p["channel"],
                kind=p["kind"], reason="timeout",
                error=f"killed after {cfg['timeout']:.0f}s", turn=turn_n,
                at=state.now_iso())
        _log(jd, f"turn {turn_n} delivery -> {where}: timed out after "
                 f"{dur:.1f}s (no retry)")
        return {"ok": False, "reason": "timeout", "channel": p["channel"]}
    except OSError as e:
        _update(job_id, attempted=True, ok=False, channel=p["channel"],
                kind=p["kind"], reason="not-runnable",
                error=str(e)[:300], turn=turn_n, at=state.now_iso())
        _log(jd, f"turn {turn_n} delivery -> {where}: not runnable: {e}")
        return {"ok": False, "reason": "not-runnable",
                "channel": p["channel"]}

    if rc == 0:
        _update(job_id, attempted=True, ok=True, channel=p["channel"],
                kind=p["kind"], reason=REASON_OK, error=None, turn=turn_n,
                at=state.now_iso())
        _log(jd, f"turn {turn_n} delivery -> {where}: ok")
        return {"ok": True, "channel": p["channel"], "kind": p["kind"]}

    reason = _classify_returncode(err)
    _update(job_id, attempted=True, ok=False, channel=p["channel"],
            kind=p["kind"], reason=reason,
            error=(err.strip() or out.strip() or f"rc={rc}")[:OUTPUT_KEEP],
            turn=turn_n, at=state.now_iso())
    _log(jd, f"turn {turn_n} delivery -> {where}: {reason} (rc={rc}); "
             "no retry, no further channel")
    return {"ok": False, "reason": reason, "channel": p["channel"], "rc": rc}
