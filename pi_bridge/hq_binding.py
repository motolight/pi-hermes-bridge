"""Same-chat observability for webhook-origin jobs (HQ-20261123-008).

Why: a GitHub-queue (HQ) task enters Hermes through the webhook platform, so
the Hermes run that dispatches it carries the origin
``{"platform": "webhook", "chat_id": "webhook:v2:<token>"}`` -- a session no
human reads.  The Pi job it submits therefore had no visible channel: its
progress never reached the Pi Lamp card of any chat, and its outcome went to
the operator fallback or to nowhere.  The owner had to poll
``pi-bridge list`` by hand.

What this module adds: an operator-local mapping from ONE webhook route name
to the owner's own WebUI session id.  With a binding in place a webhook-origin
job behaves exactly like a job submitted from that chat:

* its outcome rides the native V1.5 completion-event path
  (`pi_bridge/webui_event.py` -> the bridge plugin injects it into Hermes'
  own completion pipeline for that session);
* the Pi Lamp writer files its card and badge under that session
  (see extensions/pi-lamp/writer.py, which mirrors this file read-only).

Trust model -- this is the whole point of the design:

* the ONLY routing authority is `hq-bindings.json` inside PI_BRIDGE_HOME
  (0600), written solely by `pi-bridge hq-bind` run by the local operator;
* a job never chooses its destination.  Task text, webhook payload and job
  state are never consulted here; the only input is the *decoded route name*
  of the webhook session the gateway itself authenticated (the gateway HMAC-
  verifies the delivery before the run that produced this origin ever
  started), plus the session id the operator recorded earlier;
* a route with no binding behaves exactly as before (fallback / silence), and
  a binding never opens any other chat: the destination is the single exact
  session id stored for that one route.
"""
from __future__ import annotations

import base64
import json
import os
import re

from .state import BridgeError, bridge_home, write_text_atomic

BINDINGS_FILE = "hq-bindings.json"

# Same shape the rest of the bridge accepts for ids (deliver.ID_RE /
# bridge.ORIGIN_ID_RE): safe for argv, spool files and session keys.
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
# Webhook route names as installed by hermes_setup (letters, digits, . _ -).
_ROUTE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Hermes profile names (built-ins are lowercase words; user dirs follow the same shape).
_PROFILE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")

_V2_PREFIX = "webhook:v2:"


def decode_webhook_chat_id(chat_id):
    """Decode a webhook delivery chat id into (profile, route, delivery_id).

    Accepts the canonical ``webhook:v2:`` form -- base64url of the JSON tuple
    ``[profile, route, delivery_id]`` written by the gateway's
    ``_WebhookDeliveryIdentity`` (padding stripped) -- and the legacy
    ``webhook:{route}:{delivery}`` form.  Returns None for anything else,
    including a v2 token that does not decode to exactly three non-empty
    strings.  Never raises.
    """
    if not isinstance(chat_id, str):
        return None
    if chat_id.startswith(_V2_PREFIX):
        token = chat_id[len(_V2_PREFIX):]
        if not token:
            return None
        try:
            payload = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            parts = json.loads(payload.decode("utf-8"))
        except Exception:
            return None
        if (isinstance(parts, list) and len(parts) == 3
                and all(isinstance(p, str) and p for p in parts)):
            return tuple(parts)
        return None
    if chat_id.startswith("webhook:"):
        parts = chat_id.split(":", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return ("default", parts[1], parts[2])
    return None


def bindings_path():
    return bridge_home() / BINDINGS_FILE


def _valid_entry(route: str, entry) -> dict | None:
    """Return the normalized entry for one route, or None if unusable."""
    if not isinstance(route, str) or not _ROUTE_RE.fullmatch(route):
        return None
    if not isinstance(entry, dict):
        return None
    sid = entry.get("ui_session_id")
    if not isinstance(sid, str) or not _ID_RE.fullmatch(sid):
        return None
    profile = entry.get("profile", "default")
    if not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile):
        return None
    return {"ui_session_id": sid, "profile": profile,
            "bound_at": entry.get("bound_at"),
            "bound_by": entry.get("bound_by")}


def load_bindings() -> dict:
    """The operator's route -> session map; a missing or corrupt file is {}.

    Invalid entries are dropped one by one, so a hand-edit that breaks one
    route can never switch off the others or raise into a delivery path.
    """
    try:
        raw = json.loads(bindings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    if isinstance(raw, dict) and isinstance(raw.get("bindings"), dict):
        for route, entry in raw["bindings"].items():
            ok = _valid_entry(route, entry)
            if ok:
                out[route] = ok
    return out


def save_bindings(bindings: dict) -> None:
    body = {"version": 1, "bindings": bindings}
    # write_text_atomic goes through mkstemp: the file lands 0600, operator-only.
    write_text_atomic(bindings_path(),
                      json.dumps(body, ensure_ascii=False, indent=1) + "\n")


def lookup(origin) -> dict | None:
    """The binding that governs this job's origin, or None.

    Only a webhook origin whose chat id decodes to a bound route (and whose
    profile matches the recorded one) resolves.  Never raises: an
    unreadable bindings file simply means "no binding", i.e. the pre-binding
    behaviour.
    """
    if not isinstance(origin, dict) or origin.get("platform") != "webhook":
        return None
    decoded = decode_webhook_chat_id(origin.get("chat_id"))
    if not decoded:
        return None
    profile, route, _delivery = decoded
    entry = load_bindings().get(route)
    if entry and entry["profile"] == profile:
        return {"ui_session_id": entry["ui_session_id"], "route": route}
    return None


def bind(route: str, ui_session_id: str, profile: str = "default",
         bound_by: str = "cli") -> dict:
    """Record one route -> session binding; returns the stored entry."""
    if not isinstance(route, str) or not _ROUTE_RE.fullmatch(route):
        raise BridgeError(f"invalid webhook route name: {route!r} "
                          "(letters, digits, '.', '_', '-')")
    if not isinstance(ui_session_id, str) or not _ID_RE.fullmatch(ui_session_id):
        raise BridgeError(f"invalid WebUI session id: {ui_session_id!r}")
    if not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile):
        raise BridgeError(f"invalid profile name: {profile!r}")
    from .state import now_iso
    entry = {"ui_session_id": ui_session_id, "profile": profile,
             "bound_at": now_iso(), "bound_by": bound_by}
    bindings = load_bindings()
    bindings[route] = entry
    save_bindings(bindings)
    return dict(entry, route=route)


def unbind(route: str) -> bool:
    if not isinstance(route, str) or not _ROUTE_RE.fullmatch(route):
        raise BridgeError(f"invalid webhook route name: {route!r}")
    bindings = load_bindings()
    existed = bindings.pop(route, None) is not None
    save_bindings(bindings)
    return existed


def capture_webui_session_id(env=None) -> str:
    """The WebUI session id of the session THIS process runs in.

    The gateway bridges the per-session identity (HERMES_SESSION_PLATFORM,
    HERMES_SESSION_CHAT_ID, HERMES_UI_SESSION_ID) into every tool-command
    environment, so a `pi-bridge hq-bind --capture` run by the agent *inside
    the target chat* sees exactly that chat's identity -- the one-time
    "bind this chat" gesture.  Outside a WebUI session this refuses rather
    than guessing.
    """
    env = os.environ if env is None else env
    platform = (env.get("HERMES_SESSION_PLATFORM") or "").strip()
    if platform != "webui":
        raise BridgeError(
            "not running inside a WebUI session "
            f"(HERMES_SESSION_PLATFORM={platform or 'unset'!r}); run this "
            "command from the chat you want to bind (send it there as a "
            "message), or pass --session-id explicitly")
    sid = ((env.get("HERMES_UI_SESSION_ID") or "").strip()
           or (env.get("HERMES_SESSION_CHAT_ID") or "").strip())
    if not _ID_RE.fullmatch(sid):
        raise BridgeError("WebUI session exposes no usable session id "
                          "(HERMES_UI_SESSION_ID/HERMES_SESSION_CHAT_ID)")
    return sid
