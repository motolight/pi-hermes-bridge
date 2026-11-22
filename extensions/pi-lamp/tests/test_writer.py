"""Writer tests: run writer.py against synthetic PI_BRIDGE_HOME copies.

Covers: running / stalled (stale mtimes) / interrupted (dead runner) /
done / failed views, terminal TTL pruning, non-webui origin exclusion, that no
task text or cwd ever reaches status.json, that filesystem paths in `error` are
redacted, that a terminal job's duration is fixed, that the writer leaves
PI_BRIDGE_HOME byte-for-byte unchanged, and that PI WEB links are opt-in and
restricted to private addresses.  Also covers the 1.1 UI fields: finished_at
from the last turn (falling back to updated_at) and the active / recent /
quiet / aged grouping that decides what the badge counts and what the card
lists, the 1.3 `hermes` delivery honesty field, and the 1.4 additive
`watchdog` field (state -> wd_view colour contract, absent/corrupt blocks
ignored, diagnosis capped and path-free).  PI_LAMP_PIWEB=0 keeps the view tests free of
any pi-web dependency.  Nothing here touches the real bridge state.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WRITER = HERE.parent / "writer.py"

import subprocess as _sp
_python3 = _sp.run(["which", "python3.12"], capture_output=True, text=True).stdout.strip() or sys.executable


def make_job(root: Path, job_id: str, *, status="running", origin=None,
             created="-300", updated="-30", turns=None, delivery=None,
             last_run=None, error=None, task="SECRET task text", cwd="/secret/cwd",
             final_result_chars=0, watchdog=None):
    d = root / "jobs" / job_id
    d.mkdir(parents=True)
    job = {
        "job_id": job_id,
        "status": status,
        "created_at": _iso(time.time() + int(created)),
        "updated_at": _iso(time.time() + int(updated)),
        "cwd": cwd,
        "task": task,
        "pi_session_id": "11111111-1111-1111-1111-111111111111",
        "origin": origin if origin is not None else {"platform": "webui", "chat_id": "sess-a", "ui_session_id": "sess-a"},
        "turns": turns if turns is not None else [
            {"n": 1, "kind": "task", "started_at": _iso(time.time() - 300),
             "finished_at": _iso(time.time() - 100) if status not in ("queued", "running") else None,
             "exit_code": 0 if status == "completed" else None},
        ],
        "last_run": last_run if last_run is not None else {"launcher": "manual", "pid": os.getpid(), "started_at": _iso(time.time() - 300)},
        "wake": {"delivered": True, "enabled": True, "attempts": 1, "last_error": None},
        "delivery": delivery if delivery is not None else {"attempted": True, "ok": True, "channel": "webui:sess-a", "reason": "ok"},
        "final_result_chars": final_result_chars,
        "error": error,
    }
    if watchdog is not None:
        # additive v0.5.0 block; None means the job has no watchdog block at all
        job["watchdog"] = watchdog
    (d / "job.json").write_text(json.dumps(job))
    tdir = d / "turns"
    tdir.mkdir(exist_ok=True)
    (tdir / "01.out").write_text("stream")
    return d, job


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def run_writer(tmp_path: Path, root: Path, stall_s="300", result_ttl="604800", pi_sessions=None,
               done_quiet_s=None, notable_window_s=None):
    out = tmp_path / "status.json"
    env = dict(os.environ)
    env.update({
        "PI_BRIDGE_HOME": str(root),
        "PI_LAMP_OUT": str(out),
        "PI_LAMP_CACHE": str(tmp_path / "cache.json"),
        "PI_LAMP_PIWEB": "0",
        "PI_LAMP_STALL_S": stall_s,
        "PI_LAMP_RESULT_TTL_S": result_ttl,
        "PI_LAMP_PI_SESSIONS": str(pi_sessions) if pi_sessions else str(tmp_path / "no-sessions"),
    })
    if done_quiet_s is not None:
        env["PI_LAMP_DONE_QUIET_S"] = str(done_quiet_s)
    if notable_window_s is not None:
        env["PI_LAMP_NOTABLE_WINDOW_S"] = str(notable_window_s)
    r = subprocess.run([_python3, str(WRITER)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(out.read_text())


JOB_OK = "pb-20260101T000000Z-aaaaaa"
JOB_B = "pb-20260101T000001Z-bbbbbb"
JOB_C = "pb-20260101T000002Z-cccccc"
JOB_D = "pb-20260101T000003Z-dddddd"
JOB_E = "pb-20260101T000004Z-eeeeee"


def test_running_view(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)  # last_run.pid = this test pid => alive
    data = run_writer(tmp_path, root)
    jobs = {j["job_id"]: j for j in data["jobs"]}
    assert jobs[JOB_OK]["view"] == "running"
    assert jobs[JOB_OK]["sessions"] == ["sess-a"]
    assert jobs[JOB_OK]["activity_age_s"] < 120
    assert jobs[JOB_OK]["turn_n"] == 1 and jobs[JOB_OK]["turn_kind"] == "task"


def test_stalled_view_with_stale_mtimes(tmp_path):
    root = tmp_path / "bridge"
    d, _ = make_job(root, JOB_OK, created=str(-3700), updated=str(-3600))  # alive runner, stale files
    old = time.time() - 3600
    for p in [d / "job.json", d / "turns" / "01.out"]:
        os.utime(p, (old, old))
    data = run_writer(tmp_path, root, stall_s="300")
    jobs = {j["job_id"]: j for j in data["jobs"]}
    assert jobs[JOB_OK]["view"] == "stalled"
    assert jobs[JOB_OK]["activity_age_s"] > 3000


def _dead_pid() -> int:
    """A pid this process can prove is gone (PermissionError would mean
    'alive' to the writer, so probing is the only safe way to pick one)."""
    for pid in range(999999, 40000, -1):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except OSError:
            continue
    raise AssertionError("no provably dead pid found")


def test_interrupted_when_runner_dead(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, last_run={"launcher": "manual", "pid": _dead_pid(),
                                     "started_at": _iso(time.time() - 300)})
    data = run_writer(tmp_path, root)
    jobs = {j["job_id"]: j for j in data["jobs"]}
    assert jobs[JOB_OK]["view"] == "interrupted"


def test_live_pi_session_jsonl_resets_stall(tmp_path):
    """Runner alive + stale job-dir mtimes, but pi's session JSONL is being
    appended to right now => running, not stalled."""
    root = tmp_path / "bridge"
    d, job = make_job(root, JOB_OK, created=str(-3700), updated=str(-3700))
    old = time.time() - 3600
    for p in [d / "job.json", d / "turns" / "01.out"]:
        os.utime(p, (old, old))
    sess = tmp_path / "sessions" / "--cwd--"
    sess.mkdir(parents=True)
    (sess / f"2026-10-10T00-00-00-000Z_{job['pi_session_id']}.jsonl").write_text("{}")
    data = run_writer(tmp_path, root, stall_s="300", pi_sessions=tmp_path / "sessions")
    jobs = {j["job_id"]: j for j in data["jobs"]}
    assert jobs[JOB_OK]["view"] == "running"
    assert jobs[JOB_OK]["activity_age_s"] < 5


def test_done_and_failed_views(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="completed", final_result_chars=1234)
    make_job(root, JOB_B, status="failed", error="boom",
             origin={"platform": "webui", "chat_id": "sess-b", "ui_session_id": "sess-b"},
             turns=[{"n": 1, "kind": "task", "started_at": _iso(time.time() - 300),
                     "finished_at": _iso(time.time() - 100), "exit_code": 1}])
    data = run_writer(tmp_path, root)
    jobs = {j["job_id"]: j for j in data["jobs"]}
    assert jobs[JOB_OK]["view"] == "done"
    assert jobs[JOB_OK]["delivery"]["ok"] is True
    assert jobs[JOB_B]["view"] == "failed"
    assert jobs[JOB_B]["exit_code"] == 1
    # active first, sorted by view order
    assert [j["view"] for j in data["jobs"]] == ["failed", "done"]


def test_terminal_ttl_prunes(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="completed", updated=str(-9 * 86400), created=str(-10 * 86400))
    make_job(root, JOB_B, status="completed", updated=str(-3600))
    data = run_writer(tmp_path, root, result_ttl="7 days".replace("7 days", "604800"))
    ids = {j["job_id"] for j in data["jobs"]}
    assert JOB_OK not in ids and JOB_B in ids


def test_non_webui_origin_excluded(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, origin={"platform": "telegram", "chat_id": "123"})
    data = run_writer(tmp_path, root)
    assert data["jobs"] == []


def _drop_origin(d: Path, job: dict, value=None) -> None:
    """Rewrite job.json with origin replaced (null / {} / whatever)."""
    job["origin"] = value
    (d / "job.json").write_text(json.dumps(job))


def test_null_origin_visible_as_wildcard(tmp_path):
    # The live bug: a running job with origin=null used to be dropped whole
    # (session_keys [] -> job_view None), so the lamp never lit for it.
    root = tmp_path / "bridge"
    d, job = make_job(root, JOB_OK)          # running, alive runner
    _drop_origin(d, job, None)
    data = run_writer(tmp_path, root)
    assert [j["sessions"] for j in data["jobs"]] == [["*"]]
    j = data["jobs"][0]
    assert j["view"] == "running" and j["group"] == "active"


def test_null_origin_terminal_job_still_counted(tmp_path):
    root = tmp_path / "bridge"
    d, job = make_job(root, JOB_C, status="completed", updated=str(-3600),
                      turns=_turns(finished_off=-3600))
    _drop_origin(d, job, None)
    data = run_writer(tmp_path, root)
    assert [j["sessions"] for j in data["jobs"]] == [["*"]]
    assert data["jobs"][0]["group"] == "recent"


def test_empty_origin_wildcards_but_explicit_platforms_still_filter(tmp_path):
    root = tmp_path / "bridge"
    d, job = make_job(root, JOB_OK)
    _drop_origin(d, job, {})                  # origin present but empty: same class as null
    make_job(root, JOB_B, origin={"platform": "telegram", "chat_id": "123"})
    make_job(root, JOB_C, status="completed", updated=str(-3600),
             turns=_turns(finished_off=-3600))  # normal webui origin (sess-a)
    data = run_writer(tmp_path, root)
    by_id = {j["job_id"]: j for j in data["jobs"]}
    assert JOB_B not in by_id                 # an explicit foreign origin stays invisible
    assert by_id[JOB_OK]["sessions"] == ["*"]
    assert by_id[JOB_C]["sessions"] == ["sess-a"]  # and is NOT merged into the wildcard


def test_no_secrets_leak(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)
    data = run_writer(tmp_path, root)
    raw = json.dumps(data)
    assert "SECRET task text" not in raw
    assert "/secret/cwd" not in raw


def test_error_paths_are_redacted(tmp_path):
    """status.json is served over HTTP: an error string must not carry the
    local filesystem layout."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="failed",
             error=("pi exited with code 1; stderr tail: ENOENT: no such file "
                    "or directory, open '/home/hermes/.pi/agent/sessions/--home-hermes--/x.jsonl'"),
             turns=[{"n": 1, "kind": "task", "started_at": _iso(time.time() - 300),
                     "finished_at": _iso(time.time() - 100), "exit_code": 1}])
    data = run_writer(tmp_path, root)
    jobs = {j["job_id"]: j for j in data["jobs"]}
    err = jobs[JOB_OK]["error"]
    assert err and "ENOENT" in err
    assert "/home/" not in err and ".jsonl" not in err
    assert "/home/" not in json.dumps(data) and str(Path.home()) not in json.dumps(data)


def test_error_truncation_never_cuts_a_placeholder(tmp_path):
    """A very long path in `error` must be redacted and truncated without
    leaving a half-written "<path>" fragment or any path remnant."""
    root = tmp_path / "bridge"
    long_err = "open '" + "/home/hermes/" + "d" * 300 + "/secret.txt'"
    make_job(root, JOB_OK, status="failed", error=long_err,
             turns=[{"n": 1, "kind": "task", "started_at": _iso(time.time() - 300),
                     "finished_at": _iso(time.time() - 100), "exit_code": 1}])
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    err = jobs[JOB_OK]["error"]
    assert err and len(err) <= 200
    assert "secret.txt" not in err and "/home" not in err and "dddd" not in err
    assert not re.search(r"<p(?:a(?:t(?:h)?)?)?$", err), err


def test_terminal_duration_does_not_count_up(tmp_path):
    """A dead job whose last turn never recorded finished_at keeps a fixed
    duration instead of ticking forever in the card."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="failed", created=str(-3600), updated=str(-1800),
             turns=[{"n": 1, "kind": "task", "started_at": _iso(time.time() - 3600),
                     "finished_at": None, "exit_code": 1}])
    first = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}[JOB_OK]["duration_s"]
    second = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}[JOB_OK]["duration_s"]
    assert first == second and 1700 <= first <= 1900


def test_authoritative_pi_session_file_is_used(tmp_path):
    """job.json's pi_session_file is trusted only when the file really sits
    inside the pi sessions tree; a path outside it is never statted."""
    root = tmp_path / "bridge"
    sess = tmp_path / "sessions" / "--cwd--"
    sess.mkdir(parents=True)
    d, job = make_job(root, JOB_OK, created=str(-3700), updated=str(-3700))
    old = time.time() - 3600

    def freeze():
        for p in [d / "job.json", d / "turns" / "01.out"]:
            os.utime(p, (old, old))

    freeze()
    live = sess / f"2026-10-10T00-00-00-000Z_{job['pi_session_id']}.jsonl"
    live.write_text("{}")
    # in-tree session file, referenced authoritatively -> activity is fresh
    (d / "job.json").write_text(json.dumps({**job, "pi_session_file": str(live)}))
    freeze()
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root, stall_s="300",
                                               pi_sessions=tmp_path / "sessions")["jobs"]}
    assert jobs[JOB_OK]["view"] == "running"

    # same session file but found only by the name glob (no pi_session_file) -> same answer
    (d / "job.json").write_text(json.dumps(job))
    freeze()
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root, stall_s="300",
                                               pi_sessions=tmp_path / "sessions")["jobs"]}
    assert jobs[JOB_OK]["view"] == "running"

    # a pi_session_file outside the pi sessions tree, hot right now, with
    # nothing left in the tree -> must be ignored, so the job looks stalled
    live.unlink()
    decoy = tmp_path / f"hot_{job['pi_session_id']}.jsonl"
    decoy.write_text("{}")
    (d / "job.json").write_text(json.dumps({**job, "pi_session_file": str(decoy)}))
    freeze()
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root, stall_s="300",
                                               pi_sessions=tmp_path / "sessions")["jobs"]}
    assert jobs[JOB_OK]["view"] == "stalled"


def test_writer_never_touches_bridge_state(tmp_path):
    """The writer is read-only with respect to PI_BRIDGE_HOME: every file name,
    size and mtime is unchanged after a run (this is what makes 'do not break
    other jobs' true)."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)
    make_job(root, JOB_B, status="completed", updated=str(-60))

    def fingerprint():
        out = {}
        for p in sorted(root.rglob("*")):
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_size, int(st.st_mtime))
        return out

    before = fingerprint()
    run_writer(tmp_path, root)
    assert fingerprint() == before


def test_piweb_is_opt_in_and_local_only(tmp_path, monkeypatch):
    """PI_LAMP_PIWEB=0 (what the tests use) means no HTTP at all; with a config
    whose host is not private there is still no link and no request."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pilamp_writer", WRITER)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setenv("PI_LAMP_PIWEB", "1")
    spec.loader.exec_module(mod)
    cfg = tmp_path / "pi-web-config.json"
    mod.PIWEB_CONFIG = cfg

    def base_for(host, port=8504):
        cfg.write_text(json.dumps({"host": host, "port": port}))
        mod._base_memo["done"] = False   # one read per process; reset per case
        return mod.piweb_base()

    assert base_for("8.8.8.8") is None
    for host in ("127.0.0.1", "192.168.2.10", "10.0.0.5", "172.16.5.9", "169.254.4.4", "::1"):
        assert base_for(host) == f"http://{'[' + host + ']' if ':' in host else host}:8504"
    # the one accepted name resolves to loopback itself, never via DNS
    assert base_for("localhost") == "http://127.0.0.1:8504"
    for host in ("0.0.0.0", "1.1.1.1", "8.8.8.8", "pi-web.example.com", "localhost.evil", ""):
        assert base_for(host) is None
    for port in ("8504", True, None, 0.5):
        assert base_for("127.0.0.1", port) is None
    assert base_for("127.0.0.1", 70000) == "http://127.0.0.1:70000"  # not our job to validate
    # loopback config + a job in an unknown cwd => no link, no crash, no request
    base_for("127.0.0.1", 1)
    budget = mod.Budget(0.001)
    job = {"job_id": JOB_OK, "status": "running", "cwd": str(tmp_path), "updated_at": _iso(time.time()),
           "pi_session_id": "11111111-1111-1111-1111-111111111111"}
    assert mod.piweb_view(job, {}, time.time(), budget) is None
    assert mod.Budget(0).expired() is True


def test_http_get_never_follows_redirects(tmp_path):
    """A 3xx from the local PI WEB must not turn into a request to a host the
    private-address guard never validated (both servers here are loopback; the
    redirect target's own hit counter proves we never connected to it)."""
    import importlib.util
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    spec = importlib.util.spec_from_file_location("pilamp_writer2", WRITER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hits = {"target": 0}

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits["target"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"projects": []}')

        def log_message(self, *a):  # silence
            pass

    class Redirecter(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/x")
            self.end_headers()

        def log_message(self, *a):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    redir = ThreadingHTTPServer(("127.0.0.1", 0), Redirecter)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (target, redir)]
    for t in threads:
        t.start()
    try:
        base = f"http://127.0.0.1:{redir.server_port}"
        status, parsed = mod.http_get(base, "/api/projects", mod.Budget(5))
        assert status is None and parsed is None
        assert hits["target"] == 0, "redirect target was contacted"
        # and a plain failed read is a failed read, not an exception
        assert mod.http_get("http://127.0.0.1:1", "/api/projects", mod.Budget(5)) == (None, None)
        # a budget already spent issues nothing at all
        assert mod.http_get(base, "/api/projects", mod.Budget(-1)) == (None, None)
    finally:
        for s in (target, redir):
            s.shutdown()
            s.server_close()


def test_cache_is_shape_validated_and_private(tmp_path):
    """A corrupted/hand-edited cache must not wedge a tick, and the cache file
    (whose keys are local absolute paths) must not be world-readable."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pilamp_writer3", WRITER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cache_file = tmp_path / "cache.json"
    mod.CACHE_PATH = cache_file
    cache_file.write_text(json.dumps({
        "ok": {"ts": 1.0, "view": None},
        "bad_ts": {"ts": "soon", "view": {}},
        "bad_map": {"ts": 1.0, "map": "not-a-dict"},
        "bad_ttl": {"ts": 1.0, "ttl": "300"},
        "not_a_dict": [1, 2, 3],
    }), encoding="utf-8")
    loaded = mod.load_cache()
    assert set(loaded) == {"ok"}

    mod.save_cache({"k": {"ts": 2.0, "map": {"/home/hermes": {"id": "p1"}}}})
    assert (cache_file.stat().st_mode & 0o077) == 0

    # projects_map survives a poisoned-by-hand cache without raising
    assert mod.projects_map("http://127.0.0.1:1", mod.Budget(0.2),
                            {"__projects__": {"ts": 0.0, "map": "oops"}}, 0.0) == {}


def test_negative_answers_expire_but_links_survive(tmp_path):
    """A transient PI WEB failure must not erase a working workspace id, and a
    negative answer must expire (retry) instead of refreshing forever."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("pilamp_writer4", WRITER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    now = 1_000.0
    cache = {"__ws__p1": {"ts": now - 400.0, "id": "w1"}}   # expired for META_TTL_S
    # budget spent -> the stale answer is still returned
    assert mod.workspace_id("http://127.0.0.1:1", "p1", "/home/hermes",
                            mod.Budget(-1), cache, now) == "w1"
    cache["__ws__p1"]["ts"] = now - 400.0
    # a real failure keeps the old id but shortens its life to NEG_TTL_S
    wid = mod.workspace_id("http://127.0.0.1:1", "p1", "/home/hermes",
                           mod.Budget(0.3), cache, now)
    assert wid == "w1"
    assert cache["__ws__p1"]["ttl"] == mod.NEG_TTL_S
    assert mod._cache_get(cache, "__ws__p1", mod.META_TTL_S, now + mod.NEG_TTL_S + 1) is None


def test_corrupt_job_dir_ignored(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)
    bad = root / "jobs" / JOB_B
    bad.mkdir(parents=True)
    (bad / "job.json").write_text("{not json")
    junk = root / "jobs" / "not-a-job"
    junk.mkdir(parents=True)
    data = run_writer(tmp_path, root)
    assert {j["job_id"] for j in data["jobs"]} == {JOB_OK}


# ───────────────────────────────── finished_at / UI grouping (writer 1.1) ──

# what a writer-1.0 consumer reads; the 1.1 fields are strictly additive
V1_JOB_FIELDS = {"job_id", "view", "status", "sessions", "created_at", "updated_at",
                 "duration_s", "turn_n", "turn_kind", "turn_started_at", "turns_total",
                 "exit_code", "error", "delivery", "wake_delivered", "result_chars"}


def _turns(finished_off=None, n=1, kind="task", exit_code=0, started_off=-300):
    return [{"n": n, "kind": kind, "started_at": _iso(time.time() + started_off),
             "finished_at": _iso(time.time() + finished_off) if finished_off is not None else None,
             "exit_code": exit_code}]


def test_new_fields_are_additive_for_existing_consumers(tmp_path):
    """Old readers (or an old cached snapshot) must keep working: every 1.0 key
    is still there, and only finished_at / finished_age_s / group were added."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)                                  # running
    make_job(root, JOB_B, status="completed", updated=str(-3600),
             turns=_turns(finished_off=-3600))
    data = run_writer(tmp_path, root)
    assert {"generated_at", "writer_version", "stall_threshold_s", "jobs"} <= set(data)
    assert (tuple(int(x) for x in data["writer_version"].split(".")) >= (1, 1, 0))
    jobs = {j["job_id"]: j for j in data["jobs"]}
    assert V1_JOB_FIELDS <= set(jobs[JOB_OK]) and V1_JOB_FIELDS <= set(jobs[JOB_B])
    assert {"finished_at", "finished_age_s", "group"} <= set(jobs[JOB_B])


def test_active_job_has_no_finished_at(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)
    j = {x["job_id"]: x for x in run_writer(tmp_path, root)["jobs"]}[JOB_OK]
    assert j["group"] == "active"
    assert j["finished_at"] is None and j["finished_age_s"] is None


def test_done_finished_at_comes_from_the_last_turn(tmp_path):
    root = tmp_path / "bridge"
    made = _iso(time.time() - 3600)
    make_job(root, JOB_OK, status="completed", updated=str(-3600),
             turns=[{"n": 2, "kind": "task", "started_at": _iso(time.time() - 4000),
                     "finished_at": made, "exit_code": 0}])
    j = {x["job_id"]: x for x in run_writer(tmp_path, root)["jobs"]}[JOB_OK]
    assert j["finished_at"] == made                     # exact turn timestamp
    assert 3500 <= j["finished_age_s"] <= 3700
    assert j["group"] == "recent"                       # finished an hour ago: still a row


def test_finished_at_falls_back_to_updated_at(tmp_path):
    """A runner killed mid-turn writes no finished_at: updated_at is the only
    honest end-of-work timestamp, and it must drive the quiet window too."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="failed", created=str(-5 * 3600), updated=str(-4 * 3600),
             turns=_turns(finished_off=None, exit_code=1))
    # compare against what was actually written, never against a clock read
    # again at assert time (a writer tick crossing a second boundary made the
    # old equality flaky)
    written = json.loads((root / "jobs" / JOB_OK / "job.json").read_text())["updated_at"]
    j = {x["job_id"]: x for x in run_writer(tmp_path, root)["jobs"]}[JOB_OK]
    assert j["finished_at"] == written
    assert 14300 <= j["finished_age_s"] <= 14500
    assert j["group"] == "recent"                       # a failure is never quiet


def test_done_leaves_the_card_after_three_hours(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="completed", updated=str(-5 * 3600),
             turns=_turns(finished_off=-5 * 3600))
    make_job(root, JOB_B, status="completed", updated=str(-3500), origin={
        "platform": "webui", "chat_id": "sess-b", "ui_session_id": "sess-b"},
        turns=_turns(finished_off=-3500))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert jobs[JOB_OK]["group"] == "quiet"             # 5 h old: counted, not listed
    assert jobs[JOB_B]["group"] == "recent"             # 1 h old: still a row
    # ...and the threshold is configuration, not a hard-coded constant
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root, done_quiet_s="600")["jobs"]}
    assert jobs[JOB_B]["group"] == "quiet"


def test_failures_are_never_quiet_but_cancelled_is(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="failed", updated=str(-5 * 3600),
             error="boom", turns=_turns(finished_off=-5 * 3600, exit_code=1))
    make_job(root, JOB_B, status="cancelled", updated=str(-5 * 3600),
             turns=_turns(finished_off=-5 * 3600))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert jobs[JOB_OK]["group"] == "recent"   # acknowledge is the only hide-off
    assert jobs[JOB_B]["group"] == "quiet"     # nothing to look at, three hours on


def test_terminal_jobs_older_than_a_day_stop_counting(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="completed", updated=str(-30 * 3600),
             turns=_turns(finished_off=-30 * 3600))
    make_job(root, JOB_B, status="failed", updated=str(-30 * 3600), error="old",
             turns=_turns(finished_off=-30 * 3600, exit_code=1))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    # still in status.json (other consumers, RESULT_TTL_S=7d), just not on the lamp
    assert jobs[JOB_OK]["group"] == "aged" and jobs[JOB_B]["group"] == "aged"
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root, notable_window_s="3600")["jobs"]}
    assert jobs[JOB_OK]["group"] == "aged"


def test_groups_order_the_snapshot_active_first(tmp_path):
    """One chat, four jobs: running + a fresh failure + a fresh done + a quiet
    done.  The badge question is 'what is running', so active sorts first and
    the quiet one sorts last — the MAX_JOBS cut then eats the boring tail."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)                                             # running
    make_job(root, JOB_B, status="failed", updated=str(-7200), error="boom",
             turns=_turns(finished_off=-7200, exit_code=1))
    make_job(root, JOB_C, status="completed", updated=str(-3600),
             turns=_turns(finished_off=-3600))
    make_job(root, JOB_D, status="completed", updated=str(-5 * 3600),
             turns=_turns(finished_off=-5 * 3600))
    make_job(root, JOB_E, origin={"platform": "telegram", "chat_id": "1"})  # invisible
    data = run_writer(tmp_path, root)
    assert [(j["job_id"], j["group"]) for j in data["jobs"]] == [
        (JOB_OK, "active"), (JOB_B, "recent"), (JOB_C, "recent"), (JOB_D, "quiet")]
    assert {j["sessions"][0] for j in data["jobs"]} == {"sess-a"}


def test_vanished_runner_never_counts_up_in_the_card(tmp_path):
    """status=running but the runner is gone => view `interrupted`, which the
    card files under Problems: its duration must be frozen at the last update,
    not tick away under a row that reads "30m ago"."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, created=str(-3 * 3600), updated=str(-1800),
             last_run={"launcher": "manual", "pid": _dead_pid(),
                       "started_at": _iso(time.time() - 3600)},
             turns=_turns(finished_off=None))
    first = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}[JOB_OK]
    second = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}[JOB_OK]
    assert first["view"] == "interrupted" and first["group"] == "recent"
    assert first["finished_at"] == second["finished_at"]
    assert first["duration_s"] == second["duration_s"]
    assert 8900 <= first["duration_s"] <= 9100   # created 3h ago, last update 30m ago


# ─────────────────────── delivery honesty: did Hermes receive it? (1.3) ────
#
# For a webui-origin job `status == completed` only means Pi finished: the
# bridge spools the completion as a `webui-event` and the in-browser Hermes
# backend picks it up later.  Until that happens a green lamp is a lie, so the
# writer publishes an additive per-job `hermes` = {state, reason, kind} with
# state "delivered" | "awaiting" | "failed" | null, where null means "the
# Hermes side is unknowable" (no delivery record, a synchronous `send`
# delivery, a malformed record, writer/bridge version skew) and every consumer
# must then render exactly what writer 1.2 rendered.

def _writer_mod(name="pilamp_writer_delivery"):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, WRITER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _webui_event(reason, *, ok=False, attempted=True, channel="webui:sess-a"):
    """A delivery record in the shape the bridge's webui_event module writes."""
    return {"attempted": attempted, "ok": ok, "channel": channel,
            "kind": "webui-event", "reason": reason, "error": None,
            "turn": 1, "at": _iso(time.time())}


def _completed(delivery=None, *, off=-5 * 3600, **kw):
    """make_job() kwargs for a job finished long ago (past the quiet window).
    `delivery` may be a raw record or just the reason of a webui-event one."""
    if isinstance(delivery, str):
        delivery = _webui_event(delivery)
    out = dict(status="completed", updated=str(off), created=str(off - 600),
               turns=_turns(finished_off=off))
    if delivery is not None:
        out["delivery"] = delivery
    out.update(kw)
    return out


def test_version_is_bumped_for_delivery_honesty():
    assert tuple(int(x) for x in _writer_mod().VERSION.split(".")) >= (1, 3, 0)


def test_hermes_delivery_state_truth_table():
    m = _writer_mod()
    j = lambda d: {"status": "completed", "delivery": d}  # noqa: E731

    # received: ok wins over any reason text
    assert m.hermes_delivery_state(j(_webui_event("ok", ok=True))) == "delivered"
    assert m.hermes_delivery_state(j({"attempted": True, "ok": "yes",
                                      "kind": "webui-event", "reason": "ok"})) == "delivered"
    # waiting: the event is queued (or the record simply carries no verdict)
    for reason in ("queued", "", None):
        assert m.hermes_delivery_state(j(_webui_event(reason))) == "awaiting", reason
    # abandoned: Hermes will not take it any more -> a failure, not a wait
    for reason in ("injection-attempts-exhausted", "native-delivery-exhausted",
                   "no-webui-session-id"):
        assert m.hermes_delivery_state(j(_webui_event(reason))) == "failed", reason

    # unknowable shapes: never amber, never red, never a crash
    assert m.hermes_delivery_state(j(None)) is None
    assert m.hermes_delivery_state(j("garbage")) is None
    assert m.hermes_delivery_state(j([])) is None
    assert m.hermes_delivery_state(j({})) is None
    assert m.hermes_delivery_state({"status": "completed"}) is None       # old job.json
    assert m.hermes_delivery_state({}) is None
    assert m.hermes_delivery_state(None) is None
    assert m.hermes_delivery_state("nope") is None
    # a synchronous send (telegram) is rendered exactly as it always was
    for d in ({"attempted": True, "ok": True, "kind": "send", "channel": "telegram:1", "reason": "ok"},
              {"attempted": True, "ok": False, "kind": "send", "channel": "telegram:1", "reason": "send-failed"},
              {"attempted": True, "ok": False, "kind": None, "reason": "hermes-binary-not-found"},
              {"attempted": False, "ok": False, "kind": None, "reason": None}):
        assert m.hermes_delivery_state(j(d)) is None, d
    # a never-attempted record with no verdict says nothing (writer 1.2 shape)
    assert m.hermes_delivery_state(j({"attempted": False, "ok": False,
                                      "kind": "webui-event", "reason": ""})) is None
    # a terminal reason that also claims never to have been attempted is not a
    # verdict either — an inconsistent record must not invent a red lamp
    assert m.hermes_delivery_state(j(_webui_event("injection-attempts-exhausted",
                                                  attempted=False))) is None
    # an unknown reason code is neither a wait nor a failure
    assert m.hermes_delivery_state(j(_webui_event("superseded"))) is None
    assert m.hermes_delivery_state(j({"attempted": True, "ok": False,
                                      "kind": "webui-event", "reason": 123})) is None


def test_group_of_keeps_actionable_deliveries_visible():
    m = _writer_mod()
    old = 5 * 3600                       # past DONE_QUIET_S
    assert m.group_of("done", old) == "quiet"             # 1.2 behaviour, unchanged
    assert m.group_of("done", old, "delivered") == "quiet"
    assert m.group_of("done", old, None) == "quiet"
    assert m.group_of("done", old, "awaiting") == "recent"   # still actionable
    assert m.group_of("done", old, "failed") == "recent"     # a failure, full stop
    assert m.group_of("cancelled", old, "awaiting") == "recent"
    # …but the 24 h day window still applies to a pending delivery
    assert m.group_of("done", 30 * 3600, "awaiting") == "aged"
    assert m.group_of("done", 30 * 3600, "failed") == "aged"


def test_delivery_honesty_fields_on_the_snapshot(tmp_path):
    """Four finished jobs of the same age, four different Hermes answers."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, **_completed("queued"))                        # amber
    make_job(root, JOB_B, **_completed(_webui_event("ok", ok=True)))       # green
    make_job(root, JOB_C, **_completed("injection-attempts-exhausted"))    # red
    make_job(root, JOB_D, **_completed({"attempted": True, "ok": True,
                                        "kind": "send", "channel": "telegram:1",
                                        "reason": "ok"}))                  # as today
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert jobs[JOB_OK]["hermes"] == {"state": "awaiting", "reason": "queued",
                                      "kind": "webui-event"}
    assert jobs[JOB_B]["hermes"] == {"state": "delivered", "reason": "ok",
                                     "kind": "webui-event"}
    assert jobs[JOB_C]["hermes"] == {"state": "failed",
                                     "reason": "injection-attempts-exhausted",
                                     "kind": "webui-event"}
    assert jobs[JOB_D]["hermes"] == {"state": None, "reason": "ok", "kind": "send"}
    # grouping: only the truly-delivered and the synchronous ones quiet down
    assert [jobs[k]["group"] for k in (JOB_OK, JOB_B, JOB_C, JOB_D)] == \
        ["recent", "quiet", "recent", "quiet"]
    # the view of every job is untouched: `hermes` is strictly additive
    assert [jobs[k]["view"] for k in (JOB_OK, JOB_B, JOB_C, JOB_D)] == ["done"] * 4
    # …and the 1.0 delivery block still has exactly its old keys
    assert set(jobs[JOB_OK]["delivery"]) == {"attempted", "ok", "channel", "reason"}


def test_abandoned_delivery_is_never_time_quieted(tmp_path):
    root = tmp_path / "bridge"
    for job_id, reason in ((JOB_OK, "injection-attempts-exhausted"),
                           (JOB_B, "native-delivery-exhausted"),
                           (JOB_C, "no-webui-session-id")):
        make_job(root, job_id, **_completed(reason))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    for job_id in (JOB_OK, JOB_B, JOB_C):
        assert jobs[job_id]["hermes"]["state"] == "failed", job_id
        assert jobs[job_id]["group"] == "recent", job_id   # Acknowledge is the only hide-off


def test_awaiting_delivery_survives_the_quiet_window_but_not_the_day(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, **_completed("queued", off=-5 * 3600))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert jobs[JOB_OK]["group"] == "recent"
    # the knob is still a knob: past the day window even a pending delivery stops counting
    jobs = {j["job_id"]: j for j in
            run_writer(tmp_path, root, notable_window_s="3600")["jobs"]}
    assert jobs[JOB_OK]["group"] == "aged"


def test_running_job_has_no_hermes_verdict(tmp_path):
    """A queued/running job has no delivery answer yet: no `hermes` key."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, delivery=_webui_event("queued"))
    j = {x["job_id"]: x for x in run_writer(tmp_path, root)["jobs"]}[JOB_OK]
    assert j["group"] == "active"
    assert "hermes" not in j


def test_hermes_field_degrades_safely(tmp_path):
    """Old/odd job shapes: `hermes.state` is null and nothing else changes."""
    root = tmp_path / "bridge"
    d, job = make_job(root, JOB_OK, **_completed("queued"))         # will lose delivery
    make_job(root, JOB_B, **_completed({}))                          # empty record
    make_job(root, JOB_C, **_completed(["garbage"]))                 # not a dict at all
    make_job(root, JOB_D, **_completed({"attempted": True, "ok": True,
                                        "kind": "carrier-pigeon", "reason": "ok"}))
    (d / "job.json").write_text(json.dumps({k: v for k, v in job.items() if k != "delivery"}))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    for job_id in (JOB_OK, JOB_B, JOB_C, JOB_D):
        assert jobs[job_id]["hermes"]["state"] is None, job_id
        assert jobs[job_id]["view"] == "done", job_id
        assert jobs[job_id]["group"] == "quiet", job_id   # 5 h old: exactly writer 1.2


def test_unfinished_jobs_keep_their_existing_view(tmp_path):
    """A failed/interrupted job may well have a pending delivery record; it is
    already a red problem row, so its view and group must not move — the
    delivery state is only extra detail for the card."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="failed", updated=str(-5 * 3600), error="boom",
             delivery=_webui_event("queued"),
             turns=_turns(finished_off=-5 * 3600, exit_code=1))
    make_job(root, JOB_B, status="cancelled", updated=str(-5 * 3600),
             delivery=_webui_event("ok", ok=True),
             turns=_turns(finished_off=-5 * 3600, exit_code=None))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert jobs[JOB_OK]["view"] == "failed" and jobs[JOB_OK]["group"] == "recent"
    assert jobs[JOB_OK]["hermes"]["state"] == "awaiting"     # reported, not re-grouped
    assert jobs[JOB_B]["view"] == "cancelled" and jobs[JOB_B]["group"] == "quiet"
    assert jobs[JOB_B]["hermes"]["state"] == "delivered"


def test_abandoned_delivery_sorts_with_the_failures(tmp_path):
    """The MAX_JOBS cut eats the tail of this ordering, so a completion Hermes
    never received must never be dropped while a boring green row survives."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, **_completed("queued", off=-3000))                  # amber
    make_job(root, JOB_B, **_completed(_webui_event("ok", ok=True), off=-3600))  # green
    make_job(root, JOB_C, **_completed("native-delivery-exhausted", off=-4000))  # red
    data = run_writer(tmp_path, root)
    assert [j["job_id"] for j in data["jobs"]] == [JOB_C, JOB_OK, JOB_B]


# ────────────────────── stall watchdog: the bridge watches the job (1.4) ───
#
# The bridge's stall watchdog keeps its findings in an additive `watchdog`
# block inside job.json.  For an ACTIVE job the writer mirrors a compact,
# privacy-safe view of it under `watchdog`, whose `wd_view` is the browser's
# colour contract:
#
#   suspected_stall / diagnosing -> "checking"    (amber pulse)
#   recovering                   -> "recovering"  (orange)
#   needs_attention              -> "attention"   (red)
#   healthy / recovered / absent -> null          (blue)
#
# It is strictly additive: `view` and `group` never move, a job without a
# usable block carries no `watchdog` key at all, and a corrupt block is
# exactly as silent as a missing one.

WD_EXPECT_KEYS = {"state", "wd_view", "suspicion_age_s", "attempts",
                  "diagnosis_summary", "last_action_at", "recovered_at",
                  "needs_attention_at"}


def _wd(state="suspected_stall", **over):
    """A watchdog block in the shape pi_bridge.watchdog writes into job.json."""
    block = {"state": state, "updated_at": _iso(time.time()),
             "last_activity_at": _iso(time.time() - 900),
             "suspicion_age_s": 420.0, "suspected_since": _iso(time.time() - 420),
             "snoozed_until": None,
             "diagnosis": {"summary": "stale-descendant-zero-cpu; silence=900s src=session_jsonl",
                           "reasons": ["stale-descendant-zero-cpu"],
                           "at": _iso(time.time())},
             "confirm_repeat": 0, "attempts": 1,
             "last_action": {"at": _iso(time.time() - 60),
                             "trigger": "watchdog:confirmed-stall", "ok": True,
                             "terminated": [{"pid": 4242,
                                             "cmdline": "bash -c ssh secret-host tail -f /home/hermes/secret.log"}],
                             "killed": []},
             "recovered_at": None, "needs_attention_at": None,
             "recover_baseline_ts": 1234.5, "recover_deadline_ts": 1299.5,
             "tier2_strikes": 0}
    block.update(over)
    return block


def test_version_is_bumped_for_the_writer_contract():
    # pinned on purpose: any writer-visible contract change must bump
    # VERSION (and manage.py's registration version) together
    assert _writer_mod().VERSION == "1.5.0"


def test_watchdog_block_maps_to_wd_view(tmp_path):
    """One active job per watchdog state; every state maps to the colour the
    browser contract requires, and the block's own fields ride along."""
    root = tmp_path / "bridge"
    expect = {"healthy": None, "suspected_stall": "checking", "diagnosing": "checking",
              "recovering": "recovering", "recovered": None,
              "needs_attention": "attention"}
    ids = [JOB_OK, JOB_B, JOB_C, JOB_D, JOB_E, "pb-20260101T000005Z-ffffff"]
    assert len(expect) == len(ids)
    for job_id, (state, _want) in zip(ids, sorted(expect.items())):
        make_job(root, job_id, watchdog=_wd(state))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert len(jobs) == len(expect)
    for jid, j in jobs.items():
        assert set(j["watchdog"]) == WD_EXPECT_KEYS
        assert j["view"] == "running" and j["group"] == "active"   # untouched
    by_state = {j["watchdog"]["state"]: j for j in jobs.values()}
    for state, want in expect.items():
        w = by_state[state]["watchdog"]
        assert w["wd_view"] == want, (state, w)
    # the interesting fields survive the copy
    w = by_state["suspected_stall"]["watchdog"]
    assert w["suspicion_age_s"] == 420.0 and w["attempts"] == 1
    assert w["diagnosis_summary"].startswith("stale-descendant-zero-cpu")
    assert w["last_action_at"] and w["recovered_at"] is None
    w = by_state["recovered"]["watchdog"]
    assert w["state"] == "recovered" and w["wd_view"] is None      # blue again


def test_watchdog_absent_means_no_key(tmp_path):
    root = tmp_path / "bridge"
    make_job(root, JOB_OK)
    make_job(root, JOB_B, watchdog={})          # an empty block is still a block
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert "watchdog" not in jobs[JOB_OK]
    assert jobs[JOB_B]["watchdog"]["wd_view"] is None              # empty = healthy


def test_watchdog_corrupt_block_is_silent_not_fatal(tmp_path):
    """A hand-edited or half-written block must behave exactly like no block:
    no `watchdog` key, no crash, the view unchanged."""
    root = tmp_path / "bridge"
    bad = ["garbage", 42, [1, 2, 3], None, True]
    ids = [JOB_OK, JOB_B, JOB_C, JOB_D, JOB_E]
    for job_id, raw in zip(ids, bad):
        make_job(root, job_id, watchdog=raw if raw is not None else "x")
    # None above became "x"; also cover a real JSON null via a rewrite
    d = root / "jobs" / JOB_E
    job = json.loads((d / "job.json").read_text())
    job["watchdog"] = None
    (d / "job.json").write_text(json.dumps(job))
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert len(jobs) == len(ids)
    for jid in ids:
        assert "watchdog" not in jobs[jid], jid
        assert jobs[jid]["view"] == "running" and jobs[jid]["group"] == "active"


def test_watchdog_invalid_fields_degrade_to_healthy(tmp_path):
    """Unknown state, junk numbers, a diagnosis of the wrong shape: never a
    guess, never a crash — the row stays blue."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, watchdog=_wd("exploded",
                                        attempts="many",
                                        suspicion_age_s="soon",
                                        diagnosis=["not", "a", "dict"],
                                        last_action="nope",
                                        recovered_at=17,
                                        needs_attention_at=["x"]))
    w = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}[JOB_OK]["watchdog"]
    assert w == {"state": "healthy", "wd_view": None, "suspicion_age_s": None,
                 "attempts": 0, "diagnosis_summary": None, "last_action_at": None,
                 "recovered_at": None, "needs_attention_at": None}


def test_watchdog_view_pure_helper():
    m = _writer_mod()
    assert m.watchdog_view({}) is None
    assert m.watchdog_view({"watchdog": "garbage"}) is None
    assert m.watchdog_view(None) is None
    assert m.watchdog_view("nope") is None
    w = m.watchdog_view({"watchdog": {"state": "recovering"}})   # partial block
    assert w["state"] == "recovering" and w["wd_view"] == "recovering"
    assert w["attempts"] == 0 and w["diagnosis_summary"] is None
    # a summary of the wrong type is not stringified into status.json
    assert m.watchdog_view({"watchdog": {"state": "diagnosing",
                                         "diagnosis": {"summary": {"a": 1}}}})["diagnosis_summary"] is None
    assert m.watchdog_view({"watchdog": {"state": "diagnosing",
                                         "diagnosis": {"summary": "   "}}})["diagnosis_summary"] is None


def test_watchdog_only_for_active_jobs(tmp_path):
    """The watchdog only speaks about jobs the bridge still considers active;
    a finished job keeps the block in job.json but the lamp ignores it (and an
    interrupted-but-still-running job is reported, because the bridge has)."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, status="completed", updated=str(-3600),
             turns=_turns(finished_off=-3600), watchdog=_wd("needs_attention"))
    make_job(root, JOB_B, watchdog=_wd("needs_attention"))       # active, alive
    jobs = {j["job_id"]: j for j in run_writer(tmp_path, root)["jobs"]}
    assert "watchdog" not in jobs[JOB_OK]
    assert jobs[JOB_B]["watchdog"]["wd_view"] == "attention"


def test_watchdog_text_is_capped_and_path_free(tmp_path):
    """status.json is served over HTTP: a diagnosis summary is capped at 300
    chars and carries no local paths, and a last_action cmdline never leaves
    the box at all."""
    root = tmp_path / "bridge"
    long_summary = ("/home/hermes/secret-dir/secret.log stalled; " + "x" * 500)
    make_job(root, JOB_OK, watchdog=_wd("suspected_stall",
                                        diagnosis={"summary": long_summary,
                                                   "reasons": ["x"],
                                                   "at": _iso(time.time())}))
    data = run_writer(tmp_path, root)
    w = {j["job_id"]: j for j in data["jobs"]}[JOB_OK]["watchdog"]
    assert len(w["diagnosis_summary"]) <= 300
    assert "/home" not in w["diagnosis_summary"] and "secret.log" not in w["diagnosis_summary"]
    assert not re.search(r"<p(?:a(?:t(?:h)?)?)?$", w["diagnosis_summary"]), w["diagnosis_summary"]
    raw = json.dumps(data)
    for secret in ("secret-host", "secret.log", "/home/hermes", "ssh secret"):
        assert secret not in raw, secret


def test_watchdog_does_not_change_ranking_or_other_jobs(tmp_path):
    """A watchdog-attended running job sorts exactly where the same running
    job without one does; the rest of the snapshot is untouched."""
    root = tmp_path / "bridge"
    make_job(root, JOB_OK, watchdog=_wd("diagnosing"))
    make_job(root, JOB_B, status="failed", updated=str(-7200), error="boom",
             turns=_turns(finished_off=-7200, exit_code=1))
    make_job(root, JOB_C, status="completed", updated=str(-3600),
             turns=_turns(finished_off=-3600))
    plain = run_writer(tmp_path, root)["jobs"]
    ids = [j["job_id"] for j in plain]
    assert ids == [JOB_OK, JOB_B, JOB_C]
    # same order with the block removed
    d = root / "jobs" / JOB_OK
    job = json.loads((d / "job.json").read_text())
    job.pop("watchdog")
    (d / "job.json").write_text(json.dumps(job))
    assert [j["job_id"] for j in run_writer(tmp_path, root)["jobs"]] == ids

