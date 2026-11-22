# Same-chat observability for webhook-origin (HQ) tasks — HQ-20261123-008

Status: implemented on branch `hermes/hq008-same-chat-obs`, source + tests
only; nothing is deployed until the operator registers it (see *Rollout*).

## The problem

GitHub-queue (HQ) tasks reach Hermes through the webhook platform: the
dispatching Hermes run carries the delivery origin

```json
{"platform": "webhook", "chat_id": "webhook:v2:<base64url([profile, route, delivery_id])>"}
```

and a webhook delivery session is a channel no human ever reads. V1.4's
delivery rule — "outcome follows the origin; nothing for `webhook`" — was
correct as an anti-misrouting rule, but it left HQ jobs *operationally
invisible*: the Pi Lamp card never appeared in the owner's chat, the outcome
went to the `fallback_channel` or to nowhere, and watching progress meant
polling `pi-bridge list` by hand.

## The rule now

> A webhook-origin job is visible in exactly ONE chat — the chat the
> OPERATOR bound its webhook ROUTE to — and to no other. Every other job
> behaves exactly as before.

Two independent visibility surfaces use the same binding:

1. **Outcome delivery** (`pi_bridge/deliver.py`): a bound webhook job plans as
   `webui-event` and rides the existing V1.5 native completion-event path
   (`webui_event.py` spool → the bridge plugin inside the hosting Hermes
   process calls `ctx.inject_message(..., session_key=<recorded session>)`).
   No CLI subprocess, no fallback copy, no second resume; unbound routes keep
   the fallback/nowhere behaviour byte-for-byte.
2. **Pi Lamp** (`extensions/pi-lamp/writer.py` v1.5): `session_keys()` files
   a bound webhook job under the recorded session id instead of dropping it,
   and the card carries `hq_task_id` — strictly the text of a
   `HQ-YYYYMMDD-NNN` match inside the task (never task text, so the
   no-secrets rule is untouched), e.g. `HQ-20261123-008 · pb-2026…`.

## Trust model

The ONLY routing authority is `hq-bindings.json` inside `PI_BRIDGE_HOME`
(0600, operator-owned, written solely by `pi-bridge hq-bind`). A job never
chooses its destination: task text, webhook payload contents and job state
are never consulted. The inputs are the *decoded route name* of the webhook
session the gateway itself authenticated (HMAC-verified before the run that
produced the origin started) and the session id the operator recorded
earlier. A binding maps one route to one exact session id — it cannot open
"all chats" or any other chat. Corrupt or missing store = no bindings = the
pre-change behaviour; entries are validated one by one, so a hand-edit
mistake can only disable its own route, and never raises into a delivery
path.

## Operator usage

One-time, from inside the WebUI chat that should own HQ tasks (the gateway
bridges that session's identity into the command's environment, so the
command cannot point at a chat it is not in):

```console
$ pi-bridge hq-bind bind --route deuterion-queue --capture
{"bound": {"ui_session_id": "6fe30064f5c9", "profile": "default", ...}}

$ pi-bridge hq-bind status      # inspect; --json for machine output
$ pi-bridge hq-bind unbind --route deuterion-queue   # revert to V1.4 behaviour
```

`--session-id S` instead of `--capture` is for the operator typing at a
shell (they are the trusted party); `--profile P` selects a non-default
Hermes profile. Both the legacy `webhook:{route}:{delivery}` chat-id
spelling and the canonical `webhook:v2:` token are governed by the same
binding.

## Scope / non-goals

- **Live step-by-step streaming** into the chat remains the lamp's job
  (running card + watchdog colours), not message spam: the chat sees
  running/stalled/failed/done live via the lamp and the *final result* as one
  native acceptance turn. Injecting every turn as a message would flood the
  chat and is deliberately not done.
- No change to wake (task admission), the queue, the sandbox, or messaging
  origins — `telegram/discord/...` origins still deliver to their own chat
  and can never be retargeted by a binding (the binding table only governs
  `platform: "webhook"`).
- The lamp side cannot import the bridge package (standalone stdlib script),
  so the decode/lookup rules are mirrored in `writer.py`;
  `tests/test_hq_binding.py`, `tests/test_delivery.py` (binding section) and
  `extensions/pi-lamp/tests/test_writer_bindings.py` pin both sides to the
  same vectors, including the exact live token the gateway produces.

## Rollout (not performed here)

1. `pi-bridge hq-bind bind --route <route> --capture` from the owner's chat.
2. Re-register the lamp extension at its normal deployment step
   (`extensions/pi-lamp/manage.py register`) so writer 1.5 and the new
   assets are live; the writer keeps producing the identical pre-1.5 view
   while no binding file exists.

## Verification

```console
PYTHONPATH=. .venv/bin/python3 -m pytest \
    tests/test_hq_binding.py tests/test_delivery.py \
    extensions/pi-lamp/tests/test_writer_bindings.py -q
```

Full suite: 562 passed (branch), zero baseline failures.
