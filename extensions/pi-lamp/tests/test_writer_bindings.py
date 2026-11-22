"""Writer side of same-chat observability (HQ-20261123-008).

A webhook-origin job is invisible to every chat by default (no human reads a
webhook delivery session).  When the operator binds the job's webhook ROUTE
to their own WebUI session (`pi-bridge hq-bind`, file
PI_BRIDGE_HOME/hq-bindings.json), the writer must file the job under exactly
that recorded session id -- and add `hq_task_id`, the text of a strict
HQ-YYYYMMDD-NNN match inside the task, so the card says which HQ task it is.
Everything else stays the pre-binding behaviour: unbound routes, undecodable
chat ids, foreign profiles, corrupt stores and non-webhook platforms are
filtered exactly as before, and no task text ever reaches status.json.

Mirrors tests/test_hq_binding.py: writer.py cannot import the bridge package
(standalone stdlib script), so both sides implement the decode + lookup rules
and these two test files pin them to the same vectors.
"""
import base64
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from test_writer import JOB_OK, JOB_B, make_job, run_writer  # noqa: E402

BOUND_SID = "6fe30064f5c9"
BOUND_ROUTE = "deuterion-queue"


def webhook_chat_id(route, profile="default", delivery="hq-1"):
    payload = json.dumps((profile, route, delivery), separators=(",", ":"))
    return "webhook:v2:" + base64.urlsafe_b64encode(
        payload.encode()).decode().rstrip("=")


def webhook_origin(route=BOUND_ROUTE, profile="default",
                   chat_id=None):
    return {"platform": "webhook",
            "chat_id": (chat_id if chat_id is not None
                        else webhook_chat_id(route, profile))}


def write_bindings(root, bindings):
    (root / "hq-bindings.json").write_text(json.dumps(
        {"version": 1, "bindings": bindings}), encoding="utf-8")


def bind_default(root, sid=BOUND_SID, profile="default"):
    write_bindings(root, {BOUND_ROUTE: {"ui_session_id": sid,
                                        "profile": profile}})


def bound_job(tmp_path, root, **kw):
    make_job(root, JOB_OK, origin=webhook_origin(),
             task=kw.pop("task", "HQ-20261123-008: same-chat observability"),
             **kw)
    return run_writer(tmp_path, root)


def by_id(data):
    return {j["job_id"]: j for j in data["jobs"]}


def test_bound_route_files_the_job_under_the_recorded_session(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    bind_default(root)
    data = bound_job(tmp_path, root)
    jobs = by_id(data)
    assert JOB_OK in jobs
    assert jobs[JOB_OK]["sessions"] == [BOUND_SID]
    assert jobs[JOB_OK]["hq_task_id"] == "HQ-20261123-008"


def test_hq_task_id_only_from_a_strict_match(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    bind_default(root)
    make_job(root, JOB_OK, origin=webhook_origin(),
             task="fix /home/user/HQ-20991231-99999-not-an-id.py")
    data = run_writer(tmp_path, root)
    j = by_id(data)[JOB_OK]
    assert "hq_task_id" not in j
    assert "HQ-20991231" not in json.dumps(data)  # nothing near-miss leaks


def test_unbound_route_stays_invisible(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    write_bindings(root, {BOUND_ROUTE: {"ui_session_id": BOUND_SID,
                                        "profile": "default"}})
    make_job(root, JOB_OK, origin=webhook_origin(route="other-route"))
    data = run_writer(tmp_path, root)
    assert data["jobs"] == []


def test_profile_mismatch_and_bad_chat_id_stay_invisible(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    bind_default(root)  # profile "default"
    make_job(root, JOB_OK, origin=webhook_origin(profile="someone-else"))
    make_job(root, JOB_B, origin=webhook_origin(chat_id="webhook:v2:!!!"))
    data = run_writer(tmp_path, root)
    assert data["jobs"] == []


def test_corrupt_store_disables_only_bindings(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    (root / "hq-bindings.json").write_text("{not json", encoding="utf-8")
    make_job(root, JOB_OK, origin=webhook_origin())
    make_job(root, JOB_B)  # ordinary webui job
    data = run_writer(tmp_path, root)
    jobs = by_id(data)
    assert JOB_OK not in jobs               # binding off -> old behaviour
    assert jobs[JOB_B]["sessions"] == ["sess-a"]


def test_invalid_binding_entry_grants_nothing(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    write_bindings(root, {BOUND_ROUTE: {"ui_session_id": "../evil",
                                        "profile": "default"}})
    make_job(root, JOB_OK, origin=webhook_origin())
    assert run_writer(tmp_path, root)["jobs"] == []


def test_legacy_webhook_chat_id_is_bound_too(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    bind_default(root)
    make_job(root, JOB_OK, origin={"platform": "webhook",
                                   "chat_id": f"webhook:{BOUND_ROUTE}:d9"})
    jobs = by_id(run_writer(tmp_path, root))
    assert jobs[JOB_OK]["sessions"] == [BOUND_SID]


def test_bound_webhook_job_leaks_no_task_text(tmp_path):
    root = tmp_path / "bridge"
    root.mkdir()
    bind_default(root)
    bound_job(tmp_path, root)
    blob = json.dumps(run_writer(tmp_path, root))
    assert "SECRET task text" not in blob
    assert "/secret/cwd" not in blob
