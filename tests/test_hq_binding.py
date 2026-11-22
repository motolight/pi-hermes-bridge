"""Same-chat observability bindings (HQ-20261123-008): unit-level tests.

Covers the chat-id decoder (both gateway spellings, and every way a token can
be garbage without raising), the operator store (0600, validation, corrupt
files degrade to "no binding" instead of failing a delivery path), the
lookup rules (exact route AND exact profile, webhook platform only), the
in-session capture used by the one-time "bind this chat" command, and the
CLI surface.  Delivery integration lives in test_delivery.py; the lamp-side
mirror in extensions/pi-lamp/tests/test_writer_bindings.py.
"""
import base64
import json
import os
import stat

import pytest
from conftest import bridge

from pi_bridge import hq_binding
from pi_bridge.state import BridgeError


def v2(profile, route, delivery):
    payload = json.dumps((profile, route, delivery), ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return "webhook:v2:" + base64.urlsafe_b64encode(payload).decode().rstrip("=")


# the exact token shape the live gateway produces (webhook.py
# _WebhookDeliveryIdentity.session_chat_id): compact JSON tuple, urlsafe
# base64, padding stripped
OK_CHAT_ID = v2("default", "deuterion-queue", "hq-20261123-008")


# ---------------------------------------------------------------- decode

def test_decode_v2_and_legacy_forms():
    assert hq_binding.decode_webhook_chat_id(OK_CHAT_ID) == \
        ("default", "deuterion-queue", "hq-20261123-008")
    assert hq_binding.decode_webhook_chat_id(
        v2("work", "r.x-y_1", "d/2:x")) == ("work", "r.x-y_1", "d/2:x")
    # legacy pre-v2 spelling reads as the default profile (gateway parity)
    assert hq_binding.decode_webhook_chat_id("webhook:oldroute:d7") == \
        ("default", "oldroute", "d7")


@pytest.mark.parametrize("bad", [
    "", "webhook:", "webhook:v2:", "webhook:v2:!!!not-b64!!!",
    "webhook:v2:" + base64.urlsafe_b64encode(b"{}").decode().rstrip("="),
    "webhook:v2:" + base64.urlsafe_b64encode(b'[1,"r","d"]').decode().rstrip("="),
    "webhook:v2:" + base64.urlsafe_b64encode(b'["p","","d"]').decode().rstrip("="),
    "webhook:v2:" + base64.urlsafe_b64encode(b'["p","r"]').decode().rstrip("="),
    "webhook:v2:" + base64.urlsafe_b64encode(b'["p","r","d","x"]').decode().rstrip("="),
    "webhook:noroute", "telegram:123", "webui:ee58f3039666",
    None, 5, {"chat": "webhook:v2:xxx"},
])
def test_decode_garbage_is_none_never_raises(bad):
    assert hq_binding.decode_webhook_chat_id(bad) is None


# ---------------------------------------------------------------- store

def test_missing_file_is_silence(env):
    assert hq_binding.load_bindings() == {}
    assert hq_binding.lookup({"platform": "webhook", "chat_id": OK_CHAT_ID}) is None


def test_bind_roundtrip_permissions_and_lookup(env):
    entry = hq_binding.bind("deuterion-queue", "6fe30064f5c9")
    assert entry["ui_session_id"] == "6fe30064f5c9" and entry["profile"] == "default"
    path = hq_binding.bindings_path()
    assert path == env["home"] / "hq-bindings.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    o = {"platform": "webhook", "chat_id": OK_CHAT_ID}
    assert hq_binding.lookup(o) == {"ui_session_id": "6fe30064f5c9",
                                    "route": "deuterion-queue"}
    # a DIFFERENT route on the same gateway: not governed by this binding
    other = {"platform": "webhook",
             "chat_id": v2("default", "some-other-route", "x1")}
    assert hq_binding.lookup(other) is None
    # same route, DIFFERENT profile: not this operator's route either
    assert hq_binding.lookup({"platform": "webhook",
                              "chat_id": v2("work", "deuterion-queue", "x1")}) is None
    # only webhook origins resolve
    assert hq_binding.lookup({"platform": "webui", "ui_session_id": "x"}) is None
    assert hq_binding.lookup({}) is None
    assert hq_binding.lookup("webhook") is None

    assert hq_binding.unbind("deuterion-queue") is True
    assert hq_binding.lookup(o) is None
    assert hq_binding.unbind("deuterion-queue") is False


@pytest.mark.parametrize("route,sid,profile", [
    ("bad route", "abc", "default"), ("", "abc", "default"),
    ("ok", "bad id/with slash", "default"), ("ok", "", "default"),
    ("ok", "abc", "BAD PROFILE"), ("ok", "abc", ""),
])
def test_bind_rejects_invalid_input(env, route, sid, profile):
    with pytest.raises(BridgeError):
        hq_binding.bind(route, sid, profile=profile)
    assert hq_binding.load_bindings() == {}


def test_corrupt_store_degrades_per_entry(env):
    p = hq_binding.bindings_path()
    p.write_text("{not json", encoding="utf-8")
    assert hq_binding.load_bindings() == {}
    p.write_text(json.dumps({"bindings": {
        "good": {"ui_session_id": "abc123", "profile": "default"},
        "bad$$route": {"ui_session_id": "abc123"},
        "no-sid": {"profile": "default"},
        "slash-sid": {"ui_session_id": "a/b"},
        "bad-profile": {"ui_session_id": "abc", "profile": "X Y"},
    }}), encoding="utf-8")
    got = hq_binding.load_bindings()
    assert set(got) == {"good"}
    # an unreadable file is "no binding", never an exception into delivery
    os.chmod(p, 0o000)
    assert hq_binding.load_bindings() == {}
    os.chmod(p, 0o600)


# ---------------------------------------------------------------- capture

def test_capture_reads_bridged_session_env():
    e = {"HERMES_SESSION_PLATFORM": "webui",
         "HERMES_UI_SESSION_ID": "6fe30064f5c9",
         "HERMES_SESSION_CHAT_ID": "other"}
    assert hq_binding.capture_webui_session_id(e) == "6fe30064f5c9"
    # no separate UI tab id -> the session's own chat id is the key
    assert hq_binding.capture_webui_session_id(
        {"HERMES_SESSION_PLATFORM": "webui",
         "HERMES_SESSION_CHAT_ID": "6fe30064f5c9"}) == "6fe30064f5c9"
    with pytest.raises(BridgeError):
        hq_binding.capture_webui_session_id(
            {"HERMES_SESSION_PLATFORM": "telegram",
             "HERMES_SESSION_CHAT_ID": "123"})
    with pytest.raises(BridgeError):
        hq_binding.capture_webui_session_id({})
    with pytest.raises(BridgeError):
        hq_binding.capture_webui_session_id({"HERMES_SESSION_PLATFORM": "webui"})


# ---------------------------------------------------------------- CLI

def test_cli_bind_status_unbind(env):
    r = bridge("hq-bind", "bind", "--route", "deuterion-queue",
               "--session-id", "6fe30064f5c9", "--json", check=0)
    assert json.loads(r.stdout)["bound"]["ui_session_id"] == "6fe30064f5c9"
    r = bridge("hq-bind", "status", check=0)
    st = json.loads(r.stdout)
    assert st["bindings"]["deuterion-queue"]["ui_session_id"] == "6fe30064f5c9"
    r = bridge("hq-bind", "unbind", "--route", "deuterion-queue", check=0)
    assert json.loads(r.stdout) == {"route": "deuterion-queue", "removed": True}
    r = bridge("hq-bind", "status", check=0)
    assert json.loads(r.stdout)["bindings"] == {}


def test_cli_bind_capture_uses_session_env(env):
    r = bridge("hq-bind", "bind", "--route", "deuterion-queue", "--capture",
               check=0, extra_env={"HERMES_SESSION_PLATFORM": "webui",
                                   "HERMES_UI_SESSION_ID": "cafe1234beef"})
    assert json.loads(r.stdout)["bound"]["ui_session_id"] == "cafe1234beef"
    # outside a webui session it refuses instead of guessing (exit 2)
    r = bridge("hq-bind", "bind", "--route", "deuterion-queue", "--capture",
               extra_env={"HERMES_SESSION_PLATFORM": "cli"}, check=2)
    assert "WebUI session" in r.stderr or "WebUI session" in r.stdout
