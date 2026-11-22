"""pi-bridge CLI.

pi-bridge submit   [--cwd DIR] [--task TEXT | --task-file F]  (default: task on stdin)
                   [--light]            (ask for the light/urgent queue slot;
                   default = heavy, the pre-queue behaviour)
                   [--origin-platform P] [--origin-chat-id ID] [--origin-thread-id T]
                   [--origin-ui-session-id S]   (delivery origin metadata; invalid
                   values are dropped, never an error; the bridge never routes on it)
pi-bridge status   JOB_ID [--json] [--full]
pi-bridge feedback JOB_ID [--feedback TEXT | --feedback-file F]  (default: on stdin)
pi-bridge cancel   JOB_ID [--json]
pi-bridge list     [--limit N] [--json]
pi-bridge queue    status [--json]   (read-only: slot budget, running and waiting jobs)
pi-bridge queue    pump  [--json]    (run one FIFO admission pass now)
pi-bridge health   [--json]  (read-only poller health records, one row per live poller pid)
pi-bridge watchdog tick      (one stall-watchdog evaluation pass; systemd-timer entry point)
pi-bridge watchdog status [--json]  (read-only watchdog heartbeat + per-job watchdog state)
pi-bridge recover  JOB_ID [--json]  (tier-1 stall recovery: interrupt ONLY verified descendant
                   tool commands of that one bridge job; never Pi, never arbitrary PIDs)
pi-bridge web-info JOB_ID   (read-only PI WEB observability view, JSON)
pi-bridge hq-bind  status [--json]   (route -> own-WebUI-chat bindings, HQ-20261123-008)
pi-bridge hq-bind  bind --route R (--capture | --session-id S) [--profile P] [--json]
                   (make webhook-origin jobs on route R observable in the
                   owner's WebUI chat: lamp card + native completion event;
                   --capture binds the chat THIS command runs in)
pi-bridge hq-bind  unbind --route R  (back to the pre-binding behaviour)
"""
from __future__ import annotations

import argparse
import json
import sys

from . import bridge, state
from .state import BridgeError


def _emit(job: dict, as_json: bool, full: bool = False) -> None:
    if as_json:
        print(json.dumps(bridge.status_view(job, full=full), ensure_ascii=False))
    else:
        v = bridge.status_view(job, full=full)
        for k in ("job_id", "status", "created_at", "updated_at", "cwd",
                  "pi_session_id", "error", "final_result_truncated", "wake",
                  "origin"):
            if v.get(k) is None:
                continue
            val = v[k]
            if isinstance(val, (dict, list)):
                val = json.dumps(val, ensure_ascii=False)
            print(f"{k}: {val}")
        if v.get("final_result") is not None:
            print("--- final_result ---")
            print(v["final_result"])


def _read_text(text: str | None, file: str | None, stdin_label: str) -> str:
    if text is not None and file is not None:
        raise BridgeError("pass either text or file, not both")
    if file is not None:
        try:
            return open(file, "r", encoding="utf-8").read()
        except OSError as e:
            raise BridgeError(f"cannot read {file}: {e}") from None
    if text is not None:
        return text
    if sys.stdin.isatty():
        raise BridgeError(f"no {stdin_label} given (stdin is a tty; use --task/--feedback or a file flag)")
    return sys.stdin.read()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pi-bridge")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("submit", help="submit a task to the Pi orchestrator")
    sp.add_argument("--cwd", default=".", help="working directory for the Pi job")
    sp.add_argument("--task", default=None)
    sp.add_argument("--task-file", default=None)
    sp.add_argument("--pi-bin", default=None, help="path to the pi executable")
    sp.add_argument("--session-id", default=None,
                    help="explicit Pi session id (default: generated uuid)")
    sp.add_argument("--origin-platform", default="",
                    help="platform of the requesting session (e.g. telegram, webui)")
    sp.add_argument("--origin-chat-id", default="",
                    help="chat id of the requesting session")
    sp.add_argument("--origin-thread-id", default="",
                    help="thread/topic id of the requesting session (optional)")
    sp.add_argument("--origin-ui-session-id", default="",
                    help="UI session id for webui-originated requests (optional)")
    sp.add_argument("--light", action="store_true",
                    help="use the light/urgent queue slot instead of the heavy one "
                         "(default: heavy; ignored when the queue is disabled)")
    sp.add_argument("--json", action="store_true")

    st = sub.add_parser("status", help="show job status")
    st.add_argument("job_id")
    st.add_argument("--json", action="store_true")
    st.add_argument("--full", action="store_true", help="do not truncate final result")

    fb = sub.add_parser("feedback", help="send feedback to the same Pi session")
    fb.add_argument("job_id")
    fb.add_argument("--feedback", default=None)
    fb.add_argument("--feedback-file", default=None)
    fb.add_argument("--json", action="store_true")

    ins = sub.add_parser("install", help="detect pi binary, capability-check it, record it in bridge config")
    ins.add_argument("--pi-bin", default="", help="explicit pi path (default: PI_BRIDGE_PI_BIN then PATH)")
    ins.add_argument("--json", action="store_true")

    hs = sub.add_parser("hermes-setup",
                        help="managed Hermes-side config (SOUL block, routing skill, "
                             "wake route, wake.json) — used by install.sh/uninstall.sh")
    hs_sub = hs.add_subparsers(dest="hs_cmd", required=True)
    hs_sub.add_parser("soul-install", help="insert/update the managed SOUL.md routing block")
    hs_sub.add_parser("soul-remove", help="remove only the managed SOUL.md block")
    p = hs_sub.add_parser("skill-install", help="install the pi-routing-policy skill")
    p.add_argument("--repo-root", default="", help="repo checkout root (default: package parent)")
    hs_sub.add_parser("skill-remove", help="remove the skill only if we installed it")
    p = hs_sub.add_parser("route-install", help="insert/update the bridge-owned webhook route")
    p.add_argument("--secret", default="", help="HMAC secret (default: reuse owned secret or generate)")
    p.add_argument("--port", type=int, default=0, help="webhook port (default: existing or 8644)")
    p.add_argument("--allow-non-loopback-webhook", action="store_true",
                   help="explicitly accept a non-loopback platform bind (NOT recommended)")
    p.add_argument("--json", action="store_true")
    p = hs_sub.add_parser("route-remove", help="remove only the bridge-owned route")
    p.add_argument("--json", action="store_true")
    p = hs_sub.add_parser("wake-write", help="write bridge wake.json (0600)")
    p.add_argument("--secret", default="", help="HMAC secret (default: bridge-owned secret)")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--force", action="store_true",
                   help="overwrite even a wake.json we do not own")
    p.add_argument("--json", action="store_true")
    p = hs_sub.add_parser("stall-route-install",
                          help="insert/update the bridge-owned stall webhook route")
    p.add_argument("--allow-non-loopback-webhook", action="store_true",
                   help="explicitly accept a non-loopback platform bind (NOT recommended)")
    p.add_argument("--json", action="store_true")
    p = hs_sub.add_parser("stall-route-remove",
                          help="remove only the bridge-owned stall route")
    p.add_argument("--json", action="store_true")
    hs_sub.add_parser("watchdog-install",
                      help="install + enable the bridge-owned watchdog systemd units")
    hs_sub.add_parser("watchdog-remove",
                      help="disable + remove only the bridge-owned watchdog units + state")
    p = hs_sub.add_parser("wake-disable", help="disable (or remove, if owned) wake.json")
    p.add_argument("--keep", action="store_true", help="disable in place instead of removing")
    p.add_argument("--json", action="store_true")
    hs_sub.add_parser("state", help="dump the ownership state (secrets redacted)")

    cn = sub.add_parser("cancel", help="cancel a running bridge job")
    cn.add_argument("job_id")
    cn.add_argument("--json", action="store_true")

    ls = sub.add_parser("list", help="list recent jobs (newest first)")
    ls.add_argument("--limit", type=int, default=bridge.LIST_LIMIT_DEFAULT,
                    help="max rows, newest first (default: "
                         f"{bridge.LIST_LIMIT_DEFAULT})")
    ls.add_argument("--json", action="store_true")

    qu = sub.add_parser("queue",
                        help="durable FIFO job queue: status + manual admission pump")
    qu_sub = qu.add_subparsers(dest="queue_cmd", required=True)
    qs = qu_sub.add_parser("status", help="read-only slot budget, running and waiting jobs")
    qs.add_argument("--json", action="store_true")
    qp = qu_sub.add_parser("pump", help="run one FIFO admission pass now")
    qp.add_argument("--json", action="store_true",
                    help="accepted for symmetry; output is always JSON")

    wi = sub.add_parser("web-info",
                        help="read-only PI WEB observability view of a job")
    wi.add_argument("job_id")
    wi.add_argument("--json", action="store_true",
                    help="accepted for symmetry; output is always JSON")

    ht = sub.add_parser("health",
                        help="read-only webui-poller health records "
                             "(one row per live poller process)")
    ht.add_argument("--json", action="store_true",
                    help="dump the raw record list as JSON")

    wd = sub.add_parser("watchdog",
                        help="stall watchdog: timer tick + read-only status")
    wd_sub = wd.add_subparsers(dest="wd_cmd", required=True)
    wd_sub.add_parser("tick", help="run one evaluation pass (timer entry point)")
    wds = wd_sub.add_parser("status", help="read-only watchdog heartbeat + per-job state")
    wds.add_argument("--json", action="store_true")

    rc = sub.add_parser("recover",
                        help="tier-1 stall recovery for one bridge job: SIGTERM "
                             "then SIGKILL ONLY its verified descendant tool "
                             "commands; the Pi process and session stay alive")
    rc.add_argument("job_id")
    rc.add_argument("--json", action="store_true")

    hb = sub.add_parser("hq-bind",
                        help="same-chat observability for webhook-origin jobs "
                             "(HQ tasks): bind one webhook route to the "
                             "owner's own WebUI session (operator-only "
                             "state, 0600; jobs never choose their chat)")
    hb_sub = hb.add_subparsers(dest="hq_cmd", required=True)
    hbs = hb_sub.add_parser("status", help="list the current bindings")
    hbs.add_argument("--json", action="store_true")
    hbb = hb_sub.add_parser("bind", help="bind one route to a WebUI session")
    hbb.add_argument("--route", required=True,
                     help="webhook route name, e.g. deuterion-queue")
    group = hbb.add_mutually_exclusive_group(required=True)
    group.add_argument("--capture", action="store_true",
                       help="bind the WebUI session this command runs inside "
                            "(send the command as a message in the target chat)")
    group.add_argument("--session-id", metavar="S",
                       help="explicit WebUI session id (operator is the peer)")
    hbb.add_argument("--profile", default="default",
                     help="Hermes profile the route belongs to (default: default)")
    hbb.add_argument("--json", action="store_true")
    hbu = hb_sub.add_parser("unbind", help="remove one binding")
    hbu.add_argument("--route", required=True)
    hbu.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "submit":
            task = _read_text(args.task, args.task_file, "task")
            origin = bridge.clean_origin(
                platform=args.origin_platform,
                chat_id=args.origin_chat_id,
                thread_id=args.origin_thread_id,
                ui_session_id=args.origin_ui_session_id,
            )
            job = bridge.submit(task, args.cwd, pi_bin=args.pi_bin,
                                session_id=args.session_id, origin=origin,
                                light=args.light)
            if args.json:
                print(json.dumps(bridge.status_view(job), ensure_ascii=False))
            else:
                print(job["job_id"])
        elif args.cmd == "status":
            job = state.load_job(args.job_id)
            job = bridge.reconcile(job)
            _emit(job, args.json, full=args.full)
        elif args.cmd == "feedback":
            text = _read_text(args.feedback, args.feedback_file, "feedback")
            job = bridge.feedback(args.job_id, text)
            if args.json:
                print(json.dumps(bridge.status_view(job), ensure_ascii=False))
            else:
                print(job["job_id"])
        elif args.cmd == "cancel":
            job = bridge.cancel(args.job_id)
            if args.json:
                print(json.dumps(bridge.status_view(job), ensure_ascii=False))
            else:
                print(f"{job['job_id']}: {job['status']}")
        elif args.cmd == "queue":
            from . import queue as bridge_queue
            if args.queue_cmd == "status":
                out = bridge_queue.summary()
            else:
                out = bridge_queue.pump(reason="cli")
            print(json.dumps(out, ensure_ascii=False))
            if out.get("error"):
                return 2
        elif args.cmd == "web-info":
            job = state.load_job(args.job_id)
            print(json.dumps(bridge.piweb_view(job), ensure_ascii=False))
        elif args.cmd == "health":
            from . import health as health_mod
            from . import watchdog as wdog_mod
            if not args.json:
                # human view only: `health --json` keeps its exact V1.5
                # record-list shape (plugin/tests parse it)
                hb = wdog_mod.heartbeat()
                if hb:
                    print(f"stall watchdog: last tick {hb.get('last_tick_at', '?')}"
                          f"  scanned={hb.get('scanned', 0)}"
                          f"  states={json.dumps(hb.get('states') or {}, ensure_ascii=False)}"
                          f"  events={json.dumps(hb.get('events') or {}, ensure_ascii=False)}")
                else:
                    print("stall watchdog: no tick recorded "
                          "(install the timer with ./install.sh, or run "
                          "`pi-bridge watchdog tick` manually)")
            recs = health_mod.read_records(state.bridge_home())
            if args.json:
                print(json.dumps(recs, ensure_ascii=False))
            elif not recs:
                print("no live poller records")
            else:
                print(f"{'PID':>7}  {'ROLE':<12} {'VER':<7} "
                      f"{'GATE':<16} {'HOST':<4} {'PEND':>4}  "
                      f"{'LAST_TICK':<20} {'LAST_SCAN':<20} "
                      f"{'LAST_INJ':<28} {'LAST_DEL':<28} "
                      f"{'LAST_ABN':<28} {'ERR':<12} COUNTERS")
                for r in recs:
                    last = r.get("last") or {}
                    c = r.get("counters") or {}
                    err = (last.get("error") or {}).get("type") or "-"
                    print(f"{r.get('pid', 0):>7}  "
                          f"{str(r.get('role') or '-'):<12} "
                          f"{str(r.get('plugin_version') or '-'):<7} "
                          f"{str(r.get('last_gate_reason') or '-'):<16} "
                          f"{str(bool(r.get('may_host'))):<4} "
                          f"{int(r.get('last_pending_count') or 0):>4}  "
                          f"{str(r.get('last_tick_at') or '-'):<20} "
                          f"{str(r.get('last_scan_at') or '-'):<20} "
                          f"{str(last.get('injected_job') or '-'):<28} "
                          f"{str(last.get('delivered_job') or '-'):<28} "
                          f"{str(last.get('abandoned_job') or '-'):<28} "
                          f"{err:<12} "
                          f"ticks={c.get('ticks', 0)} scans={c.get('scans', 0)} "
                          f"inj={c.get('injected', 0)} "
                          f"del={c.get('delivered', 0)} "
                          f"abn={c.get('abandoned', 0)} "
                          f"rej={c.get('gate_rejected', 0)}")
        elif args.cmd == "recover":
            from . import watchdog as wdog
            result = wdog.recover(args.job_id, trigger="cli")
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(json.dumps(result, ensure_ascii=False))
            if not result.get("ok"):
                return 2
        elif args.cmd == "hq-bind":
            from . import hq_binding
            if args.hq_cmd == "status":
                out = {"path": str(hq_binding.bindings_path()),
                       "bindings": hq_binding.load_bindings()}
                print(json.dumps(out, ensure_ascii=False))
            elif args.hq_cmd == "bind":
                sid = (hq_binding.capture_webui_session_id()
                       if args.capture else args.session_id)
                entry = hq_binding.bind(args.route, sid, profile=args.profile)
                print(json.dumps({"bound": entry}, ensure_ascii=False))
            else:
                existed = hq_binding.unbind(args.route)
                print(json.dumps({"route": args.route, "removed": existed},
                                 ensure_ascii=False))
        elif args.cmd == "watchdog":
            from . import watchdog as wdog
            if args.wd_cmd == "tick":
                out = wdog.tick()
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(json.dumps(wdog.status_view(), ensure_ascii=False))
        elif args.cmd == "hermes-setup":
            from pathlib import Path as _Path
            from . import hermes_setup as hsetup
            res = None
            if args.hs_cmd == "soul-install":
                res = hsetup.soul_install_file()
            elif args.hs_cmd == "soul-remove":
                res = hsetup.soul_remove_file()
            elif args.hs_cmd == "skill-install":
                root = args.repo_root or str(_Path(__file__).resolve().parent.parent)
                res = hsetup.skill_install_file(_Path(root).expanduser())
            elif args.hs_cmd == "skill-remove":
                res = hsetup.skill_remove_file()
            elif args.hs_cmd == "route-install":
                st = hsetup.load_state()
                known = str(st.get("wake", {}).get("secret", ""))
                secret = args.secret or known or hsetup.generate_secret()
                res = hsetup.route_install(
                    secret, port=args.port or hsetup.DEFAULT_PORT,
                    allow_non_loopback=args.allow_non_loopback_webhook)
                safe = dict(res)
                safe.pop("route_secret", None)
                safe["secret_source"] = "provided" if args.secret else (
                    "reused" if secret == known else "generated")
                res = safe
            elif args.hs_cmd == "route-remove":
                res = hsetup.route_remove()
            elif args.hs_cmd == "wake-write":
                st = hsetup.load_state()
                secret = args.secret or str(st.get("wake", {}).get("secret", ""))
                port = args.port
                if not secret:
                    # manual v0.1 route: reuse its secret instead of inventing one
                    secret, cfg_port = hsetup.route_secret_in_config()
                    port = port or (cfg_port or 0)
                if not secret:
                    raise BridgeError("no wake secret: pass --secret or run route-install first")
                port = port or int(st.get("wake", {}).get("port") or hsetup.DEFAULT_PORT)
                url_host = str(st.get("wake", {}).get("url_host") or "127.0.0.1")
                res = hsetup.wake_write(secret, port, force=args.force, url_host=url_host)
            elif args.hs_cmd == "wake-disable":
                res = hsetup.wake_disable(remove=not args.keep)
            elif args.hs_cmd == "stall-route-install":
                st = hsetup.load_state()
                secret = str(st.get("wake", {}).get("secret", ""))
                if not secret:
                    # manual/v0.1 wake setup: reuse the existing route secret
                    # (wake.json already carries it; no second secret invented)
                    secret, _cfg_port = hsetup.route_secret_in_config()
                if not secret:
                    # route name beyond the bridge's known one (e.g. a custom
                    # manual 'pi-bridge-wake'): the bridge wake.json itself is
                    # the last legitimate source of the platform secret
                    try:
                        secret = str(json.loads(
                            hsetup.wake_json_path().read_text()).get("secret") or "")
                    except Exception:
                        secret = ""
                if not secret:
                    raise BridgeError("no wake secret: run route-install first")
                port = int(st.get("wake", {}).get("port") or hsetup.DEFAULT_PORT)
                res = hsetup.stall_route_install(secret, port=port,
                                                 allow_non_loopback=args.allow_non_loopback_webhook)
            elif args.hs_cmd == "stall-route-remove":
                res = hsetup.stall_route_remove()
            elif args.hs_cmd == "watchdog-install":
                import shutil as _sh2
                cli_path = (_sh2.which(str(_Path(__file__).resolve().parent.parent
                                          / ".venv" / "bin" / "pi-bridge"))
                            or str(_Path(__file__).resolve().parent.parent
                                   / ".venv" / "bin" / "pi-bridge"))
                res = hsetup.watchdog_install(cli_path, state.bridge_home())
            elif args.hs_cmd == "watchdog-remove":
                res = hsetup.watchdog_remove()
            elif args.hs_cmd == "state":
                def _redact(x):
                    if isinstance(x, dict):
                        return {k: ("<redacted>" if k == "secret" and v else _redact(v))
                                for k, v in x.items()}
                    if isinstance(x, list):
                        return [_redact(v) for v in x]
                    return x
                res = _redact(hsetup.load_state())
            print(json.dumps(res, ensure_ascii=False))
        elif args.cmd == "install":
            import os as _os
            import shutil as _shutil
            from pathlib import Path as _Path
            cand = (args.pi_bin or _os.environ.get("PI_BRIDGE_PI_BIN") or "").strip() \
                or (_shutil.which("pi") or "")
            if not cand:
                raise BridgeError(
                    "pi executable not found. Install Pi (or pass --pi-bin / export PI_BRIDGE_PI_BIN). "
                    "The installer does NOT install or update Pi automatically.")
            p = _Path(cand).expanduser()
            if not p.is_absolute():
                found = _shutil.which(str(p))
                if not found:
                    raise BridgeError(f"pi executable not found: {cand}")
                p = _Path(found)
            p = p.resolve()
            if not p.is_file() or not _os.access(p, _os.X_OK):
                raise BridgeError(f"pi executable not usable: {p}")
            version = bridge.check_pi_capability(str(p))
            cfg_path = state.bridge_home() / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            existing = bridge.bridge_config()
            existing["pi_bin"] = str(p)
            existing["pi_version"] = version
            state.write_text_atomic(cfg_path, json.dumps(existing, indent=2) + "\n")
            out = {"ok": True, "pi_bin": str(p), "pi_version": version,
                   "config": str(cfg_path)}
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(f"recorded pi: {p} ({version})\nconfig: {cfg_path}")

        elif args.cmd == "list":
            jobs = [bridge.reconcile(state.load_job(j["job_id"]))
                    for j in state.list_jobs()]
            rows = bridge.list_rows(jobs, limit=args.limit)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False))
            else:
                for r in rows:
                    woken = ("wake:yes" if r["wake"]["delivered"]
                             else ("wake:no" if r["wake"]["enabled"] else "wake:off"))
                    print(f"{r['job_id']}  {r['status']:<12}  "
                          f"{r['updated_at']}  turns={r['turns']} "
                          f"fb={r['feedback_turns']} {woken:<8} {r['cwd']}")
    except BridgeError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False), file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
