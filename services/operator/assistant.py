"""Plain-words operator commands: the model proposes, the operator confirms, the usual handlers run.

The model sees the request plus a fenced snapshot (mode, breaker, open queue) and must
answer with JSON steps drawn from COMMANDS. It never gets SQL, a shell, or the executor,
and nothing it proposes runs until the operator confirms, except read-only steps.

Every plan is a `command_plans` row, so the flow survives restarts:
- a confirm runs a plan once (PROPOSED -> RUNNING is one guarded UPDATE);
- each step's outcome is saved as soon as it finishes, and the first failure stops the plan;
- a plan cut off by a crash becomes INTERRUPTED and is never re-run.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.common.db import DB_PATH
from services.common.locks import file_lock
from services.common.transport import describe
from services.intelligence import gate, llm, response
from services.intelligence.drafter import load_prompt, fenced_data
from services.operator import controls, queue_ops, scheduler, stats
from services.operator.executor import live_enabled
from services.operator.queue_ops import parse_queue_time
from services.operator.timing import local_time

log = logging.getLogger("twix.operator.assistant")
TIME_FMT = "%Y-%m-%d %H:%M:%S"  # UTC, matches datetime('now')
MAX_REQUEST = 1000
STALE_RUN = timedelta(minutes=15)
FINISHED = ("DONE", "PARTIAL", "FAILED", "CANCELLED", "EXPIRED", "CLARIFY", "REFUSED", "INTERRUPTED")

# name -> (risk, {arg: type}, description). read runs at once; change and high need a confirm.
COMMANDS = {
    "status": ("read", {}, "Mode, breaker, dispatch, queue depth and remaining 24h caps"),
    "queue": ("read", {}, "List open queue items"),
    "stats": ("read", {}, "Spend and growth counters"),
    "pause": ("change", {}, "Pause new dispatches"),
    "killswitch": ("change", {}, "Pause now and report any action already in flight"),
    "resume": ("high", {}, "Clear the breaker and restart dispatch"),
    "mode": ("high", {"mode": "mode"}, "Switch budgets: mode is ACTIVE or AWAY"),
    "post": ("change", {"text": "text", "scheduled_for": "time?"},
             "Queue an original post for review; scheduled_for is optional"),
    "draft": ("change", {"topic": "topic"}, "Model drafts an original from a topic; it goes to review"),
    "approve": ("high", {"id": "id"}, "Approve an open queue item so the scheduler may dispatch it"),
    "hold": ("change", {"id": "id"}, "Hold an open queue item"),
    "drop": ("change", {"id": "id"}, "Drop (reject) an open queue item; this cannot be undone here"),
    "edit": ("change", {"id": "id", "text": "text"}, "Replace a draft's text; it then needs approval again"),
}


class InputError(ValueError):
    """The request cannot be planned (empty, too long, assistant disabled). Nothing is stored."""


class Conflict(RuntimeError):
    """The plan is not in a state that allows this (already run, cancelled, expired)."""


def _fmt(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime(TIME_FMT)


def _options(cfg: dict) -> dict:
    return cfg.get("assistant", {})


# ---- validation ---------------------------------------------------------------

def _arg(kind: str, value, now: datetime):
    if kind == "id":
        if (qid := controls.queue_id(value)) is None:
            raise ValueError("needs a queue item ID")
        return qid
    if kind == "mode":
        if (mode := controls.parse_mode(value)) is None:
            raise ValueError("mode must be ACTIVE or AWAY")
        return mode
    if kind in ("text", "topic"):
        limit = 4000 if kind == "text" else 500
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"{kind} must be text up to {limit} characters")
        return value.strip()
    if kind == "time?":
        if value in (None, ""):
            return None
        try:
            when = parse_queue_time(str(value), require_offset=True)
        except ValueError:
            raise ValueError("time needs ISO format with a UTC offset") from None
        if when <= now:
            raise ValueError("time is in the past")
        return when.isoformat()
    raise ValueError("unsupported argument")


def _validate(con, steps, now: datetime, max_steps: int) -> tuple[list[dict], list[str]]:
    """Return (clean steps, problems). Any problem refuses the whole plan: no partial guesses."""
    if not isinstance(steps, list):
        return [], ["The model's steps were not a list."]
    if len(steps) > max_steps:
        return [], [f"The plan has {len(steps)} steps; the limit is {max_steps}."]
    clean, problems = [], []
    projected = {}
    edited = set()
    for n, step in enumerate(steps, 1):
        name = step.get("command") if isinstance(step, dict) else None
        if name not in COMMANDS:
            problems.append(f"Step {n} uses an unsupported command ({str(name)[:40]}).")
            continue
        risk, spec, _ = COMMANDS[name]
        given = step.get("args") or {}
        if not isinstance(given, dict) or set(given) - set(spec):
            problems.append(f"Step {n} ({name}) has unexpected arguments.")
            continue
        try:
            args = {key: _arg(kind, given.get(key), now) for key, kind in spec.items()}
        except ValueError as exc:
            problems.append(f"Step {n} ({name}): {exc}.")
            continue
        args = {k: v for k, v in args.items() if v is not None}
        item = {"command": name, "args": args, "risk": risk,
                "why": str(step.get("why") or "")[:160]}
        if "id" in args:
            row = con.execute("SELECT status, content, media_paths, action_type FROM action_queue WHERE id=?",
                              (args["id"],)).fetchone()
            qid = args["id"]
            status = projected.get(qid, row["status"] if row else None)
            if status not in queue_ops.OPEN:
                problems.append(f"Step {n} ({name}): #{args['id']} is not an open queue item.")
                continue
            if name == "hold" and status not in queue_ops.HOLDABLE:
                problems.append(f"Step {n}: #{qid} is already held.")
                continue
            if name == "approve" and (status not in queue_ops.APPROVABLE or row["action_type"] == "thread" or qid in edited):
                problems.append(f"Step {n}: #{qid} cannot be approved in this plan.")
                continue
            if name == "approve":
                # Pin the draft the operator saw; approve fails if it changes before the confirm.
                item["revision"] = queue_ops.draft_revision(row["content"], row["media_paths"])
            if name == "edit" and row["content"] is None:
                problems.append(f"Step {n} (edit): #{args['id']} has no text to edit.")
                continue
            if name == "edit":
                edited.add(qid)
            projected[qid] = {"approve": "APPROVED", "drop": "REJECTED", "hold": "HELD",
                              "edit": "PENDING_REVIEW" if status == "AUTO_RELEASED" else status}[name]
        clean.append(item)
    return clean, problems


def _alerts(con, cfg: dict, steps: list[dict]) -> list[dict]:
    names = [s["command"] for s in steps]
    alerts = []
    live = live_enabled(cfg)
    if live and any(n in ("approve", "resume", "mode") for n in names):
        alerts.append({"level": "danger", "text": "Live dispatch is on. Approved items and resumed dispatch "
                                                  "publish to X from the primary account."})
    if "approve" in names:
        ids = ", ".join(f"#{s['args']['id']}" for s in steps if s["command"] == "approve")
        alerts.append({"level": "warn", "text": f"Approving {ids} lets the scheduler dispatch "
                                                f"{'it' if names.count('approve') == 1 else 'them'}"
                                                f"{'' if live else ' (dry run)'}."})
    if "resume" in names:
        reason = con.execute("SELECT breaker_reason FROM system_state WHERE id=1").fetchone()[0]
        alerts.append({"level": "warn", "text": f"Resume clears the breaker ({reason})."
                       if reason else "Resume restarts dispatch."})
    if "mode" in names:
        alerts.append({"level": "warn", "text": "Mode changes the daily budgets and cooldowns."})
    if names.count("drop") >= 3:
        alerts.append({"level": "warn", "text": f"Drops {names.count('drop')} items. Dropped items are "
                                                "rejected for good."})
    return alerts


# ---- model call ---------------------------------------------------------------

def _snapshot(con, now: datetime) -> tuple[dict, list[dict]]:
    mode, reason = con.execute("SELECT mode, breaker_reason FROM system_state WHERE id=1").fetchone()
    rows = con.execute(
        f"""SELECT id, action_type, status, source, created_at, scheduled_for, content FROM action_queue
            WHERE status IN ({queue_ops.marks(queue_ops.OPEN)}) ORDER BY id LIMIT 40""", queue_ops.OPEN).fetchall()
    queue = []
    for r in rows:
        try:
            created = datetime.strptime(r["created_at"], TIME_FMT).replace(tzinfo=timezone.utc)
            age = int((now - created).total_seconds() // 60)
        except (TypeError, ValueError):
            age = None
        queue.append({"id": r["id"], "type": r["action_type"], "status": r["status"], "source": r["source"],
                      "age_minutes": age, "scheduled_for": r["scheduled_for"],
                      "text": (r["content"] or "")[:200]})
    return {"mode": mode, "breaker": reason}, queue


def _prompt(cfg: dict, request: str, now: datetime, state: dict, queue: list[dict], max_steps: int) -> str:
    commands = "\n".join(f"- {name}({', '.join(f'{k}: {v}' for k, v in spec.items())}): {desc}"
                         for name, (_, spec, desc) in COMMANDS.items())
    return "\n\n".join((
        f"Now (operator local time): {local_time(now, cfg).isoformat(timespec='minutes')}",
        f"Step limit: {max_steps}",
        f"Commands (argument types: id = queue item ID, time? = optional ISO time):\n{commands}",
        fenced_data("System state", state),
        fenced_data("Open queue", queue),
        f"Operator request (trusted):\n{request}",
        "Answer with the JSON object only. Write reply, clarify and why in English.",
    ))


def _parse(text: str | None) -> dict | None:
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ---- storage ------------------------------------------------------------------

def _insert(con, source: str, request: str, status: str, *, reply: str = "", steps=(), alerts=(),
            model: str | None = None, expires_at: str | None = None, started_at: str | None = None) -> int:
    with con:
        return con.execute(
            """INSERT INTO command_plans (source, request, reply, steps, alerts, status, model, expires_at, started_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (source, request, reply, json.dumps(list(steps)), json.dumps(list(alerts)), status, model, expires_at, started_at),
        ).lastrowid


def view(con, plan_id: int) -> dict:
    row = con.execute("SELECT * FROM command_plans WHERE id=?", (plan_id,)).fetchone()
    if row is None:
        raise Conflict(f"Plan #{plan_id} not found")
    return _plan_dict(row)


def _plan_dict(row):
    plan = dict(row)
    for key in ("steps", "alerts", "results"):
        plan[key] = json.loads(plan[key] or "[]")
    for step in plan["steps"]:
        step.pop("revision", None)
    plan["needs_confirm"] = plan["status"] == "PROPOSED"
    return plan


def _plan_lock(con, *, shared=False):
    database = con.execute("PRAGMA database_list").fetchone()[2]
    return file_lock(Path(database or DB_PATH).with_suffix(".plans.lock"), shared=shared)


def recover(con, now: datetime | None = None) -> None:
    """Expire unconfirmed plans and mark runs cut off by a crash. Never re-runs a step."""
    now = now or datetime.now(timezone.utc)
    with con:
        con.execute("UPDATE command_plans SET status='EXPIRED', finished_at=? "
                    "WHERE status='PROPOSED' AND expires_at <= ?", (_fmt(now), _fmt(now)))
    cutoff = _fmt(now - STALE_RUN)
    with _plan_lock(con) as idle, con:
        if not idle:
            return
        cur = con.execute(
            "UPDATE command_plans SET status='INTERRUPTED', finished_at=?, alerts=json_insert(alerts, '$[#]', "
            "json_object('level','danger','text','Stopped before finishing. Check each step result before retrying.')) "
            "WHERE status='RUNNING' AND COALESCE(started_at, created_at) <= ?", (_fmt(now), cutoff))
    if cur.rowcount:
        log.warning("assistant: %d interrupted plan(s) marked", cur.rowcount)


def recent(con, limit: int = 15) -> list[dict]:
    now = _fmt(datetime.now(timezone.utc))
    plans = []
    for row in con.execute("SELECT * FROM command_plans ORDER BY id DESC LIMIT ?", (limit,)):
        plan = _plan_dict(row)
        if plan["needs_confirm"] and plan["expires_at"] and plan["expires_at"] <= now:
            plan.update(status="EXPIRED", needs_confirm=False)
        plans.append(plan)
    return plans


# ---- running ------------------------------------------------------------------

def _status_text(con, cfg: dict, now: datetime) -> str:
    mode, reason = con.execute("SELECT mode, breaker_reason FROM system_state WHERE id=1").fetchone()
    depth = con.execute(f"SELECT COUNT(*) FROM action_queue WHERE status IN ({queue_ops.marks(queue_ops.OPEN)})",
                        queue_ops.OPEN).fetchone()[0]
    caps = scheduler.remaining_caps(con, now, cfg, mode)
    lines = [f"Mode {mode}" + (f" · breaker {reason}" if reason else ""),
             "Dispatch live" if live_enabled(cfg) else "Dispatch dry run",
             f"Open queue {depth}",
             "Remaining in 24h · " + " · ".join(f"{n} {k.removesuffix('_per_day')}" for k, n in caps.items())]
    return "\n".join(lines)


def _write_text(con, cfg, args, now, request):
    when = args.get("scheduled_for")
    if when and parse_queue_time(when) <= now:
        return False, "The scheduled time has passed. Ask again with a new time."
    qid = args.get("id")
    item = con.execute("SELECT * FROM action_queue WHERE id=?", (qid,)).fetchone() if qid else None
    if qid and (item is None or item["status"] not in queue_ops.OPEN or item["content"] is None):
        return False, f"#{qid} cannot be edited."
    model_cfg = response.private_config(cfg, _options(cfg).get("hosted_planning") is True)
    flags, recent = gate.assess_planned_text(con, {**cfg, **model_cfg}, args["text"], request, item)
    if flags:
        with con:
            kind = "gate_injection" if "injection" in flags else "gate_rejection"
            con.execute("INSERT INTO audit_log(kind,result) VALUES (?,?)", (kind, json.dumps(flags)))
        return False, "Text failed the quality gate: " + ", ".join(flags)
    with con:
        con.execute("BEGIN IMMEDIATE")
        if gate.recent_texts(con, qid) != recent:
            return False, "The queue changed during screening. Ask again."
        if item:
            current = con.execute("SELECT * FROM action_queue WHERE id=?", (qid,)).fetchone()
            if current != item or not queue_ops.edit(con, qid, args["text"]):
                return False, f"#{qid} changed or could not be edited."
            return True, f"Saved #{qid} for review"
        qid = queue_ops.enqueue_manual(con, args["text"], scheduled_for=when)
    return True, f"Queued original #{qid} for review" + (f" for {when}" if when else "")


def _execute(con, cfg: dict, step: dict, now: datetime, request: str) -> tuple[bool, str]:
    name, a = step["command"], step["args"]
    if name == "status":
        return True, _status_text(con, cfg, now)
    if name == "queue":
        rows = queue_ops.list_pending(con, limit=20)
        return True, "\n".join(f"#{r['id']} {r['action_type']} {r['status']} · {(r['content'] or '')[:70]}"
                               for r in rows) or "Queue empty."
    if name == "stats":
        return True, stats.format_stats(stats.compute(con))
    if name == "pause":
        return True, controls.pause(con)
    if name == "killswitch":
        return True, controls.killswitch(con)
    if name == "resume":
        return controls.resume(con, cfg)
    if name == "mode":
        return controls.set_mode(con, a["mode"])
    if name in ("post", "edit"):
        return _write_text(con, cfg, a, now, request)
    if name == "draft":
        qid = gate.process_seed(con, a["topic"], cfg)
        return (True, f"Queued draft #{qid} for review") if qid else (False, gate.NO_SEED_DRAFT)
    qid = a["id"]
    if name == "approve":
        ok = queue_ops.approve(con, qid, now, revision=step.get("revision"))
    else:
        ok = {"hold": queue_ops.hold, "drop": queue_ops.drop}[name](con, qid)
    done = {"approve": "Approved", "hold": "Held", "drop": "Dropped"}[name]
    return ok, f"{done} #{qid}" if ok else f"#{qid} unchanged. It may have changed, expired, or left the queue."


def _run(con, cfg: dict, plan_id: int, steps: list[dict], now: datetime, request: str) -> None:
    results: list[dict] = []
    for step in steps:
        try:
            ok, message = _execute(con, cfg, step, now, request)
        except Exception as exc:  # a failing handler must not leave the plan RUNNING
            if con.in_transaction:
                con.rollback()
            log.warning("assistant step %s failed (%s)", step["command"], describe(exc))
            ok, message = False, f"Failed ({type(exc).__name__}). Nothing after this step ran."
        results.append({"command": step["command"], "ok": ok, "message": message})
        with con:
            con.execute("UPDATE command_plans SET results=? WHERE id=?", (json.dumps(results), plan_id))
        if not ok:
            break
    ran_ok = sum(r["ok"] for r in results)
    status = "DONE" if ran_ok == len(steps) else "PARTIAL" if ran_ok else "FAILED"
    with con:
        con.execute("UPDATE command_plans SET status=?, finished_at=? WHERE id=?",
                    (status, _fmt(datetime.now(timezone.utc)), plan_id))
    log.info("assistant plan #%s %s", plan_id, status)


# ---- public API -----------------------------------------------------------------

def propose(con, cfg: dict, request: str, source: str, now: datetime | None = None,
            complete=None) -> dict:
    """Ask the model for a plan. Read-only plans run at once; others wait for confirm()."""
    now = now or datetime.now(timezone.utc)
    options = _options(cfg)
    if options.get("enabled") is not True:
        raise InputError("The assistant is off (assistant.enabled)")
    if not isinstance(request, str) or not request.strip() or len(request) > MAX_REQUEST:
        raise InputError(f"Describe what you want in up to {MAX_REQUEST} characters")
    request = request.strip()
    max_steps = int(options.get("max_steps", 8))
    recover(con, now)
    state, queue = _snapshot(con, now)
    model_cfg = response.private_config(cfg, options.get("hosted_planning") is True)
    model = llm.task_options(model_cfg, "assistant").get("model")
    try:
        raw = (complete or llm.complete)(_prompt(cfg, request, now, state, queue, max_steps), model_cfg,
                       system=load_prompt("assistant.md"), task="assistant")
    except Exception as exc:  # complete() is fail-safe; this guards an injected or future client
        log.warning("assistant model call failed (%s)", describe(exc))
        raw = None
    data = _parse(raw)
    if data is None:
        alert = {"level": "danger", "text": "The model did not answer, or its answer was unreadable. "
                                            "Nothing ran. Check the model on the Health page."}
        return view(con, _insert(con, source, request, "FAILED", alerts=[alert], model=model))
    reply = str(data.get("reply") or "")[:600]
    clarify = data.get("clarify")
    if isinstance(clarify, str) and clarify.strip():
        return view(con, _insert(con, source, request, "CLARIFY", reply=clarify.strip()[:600], model=model))
    steps, problems = _validate(con, data.get("steps"), now, max_steps)
    if problems or not steps:
        alerts = [{"level": "danger", "text": p} for p in problems] or [
            {"level": "warn", "text": "The model proposed no steps."}]
        alerts.append({"level": "warn", "text": "Nothing ran. Rephrase, or use the typed command."})
        return view(con, _insert(con, source, request, "REFUSED", reply=reply, alerts=alerts, model=model))
    alerts = _alerts(con, cfg, steps)
    if all(s["risk"] == "read" for s in steps):
        with _plan_lock(con, shared=True):
            plan_id = _insert(con, source, request, "RUNNING", reply=reply, steps=steps, model=model, started_at=_fmt(now))
            _run(con, cfg, plan_id, steps, now, request)
        return view(con, plan_id)
    ttl = timedelta(minutes=int(options.get("confirm_minutes", 10)))
    plan_id = _insert(con, source, request, "PROPOSED", reply=reply, steps=steps, alerts=alerts,
                      model=model, expires_at=_fmt(now + ttl))
    log.info("assistant plan #%s proposed (%d steps)", plan_id, len(steps))
    return view(con, plan_id)


def confirm(con, cfg: dict, plan_id: int, now: datetime | None = None) -> dict:
    """Run a proposed plan exactly once, through the same handlers as the typed commands."""
    now = now or datetime.now(timezone.utc)
    with _plan_lock(con, shared=True):
        return _confirm(con, cfg, plan_id, now)


def _confirm(con, cfg, plan_id, now):
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT status, expires_at, steps, request FROM command_plans WHERE id=?", (plan_id,)).fetchone()
        if row is None:
            problem = f"Plan #{plan_id} not found"
        elif row["status"] != "PROPOSED":
            problem = f"Plan #{plan_id} is {row['status'].lower()}; it will not run again"
        elif row["expires_at"] and row["expires_at"] <= _fmt(now):
            con.execute("UPDATE command_plans SET status='EXPIRED', finished_at=? WHERE id=?", (_fmt(now), plan_id))
            problem = f"Plan #{plan_id} expired. Ask again so it uses the current queue"
        else:
            con.execute("UPDATE command_plans SET status='RUNNING', started_at=? WHERE id=?", (_fmt(now), plan_id))
            problem = None
    if problem:
        raise Conflict(problem)
    queue_ops.touch_human(con)
    _run(con, cfg, plan_id, json.loads(row["steps"]), now, row["request"])
    return view(con, plan_id)


def cancel(con, plan_id: int) -> dict:
    with con:
        cur = con.execute("UPDATE command_plans SET status='CANCELLED', finished_at=? "
                          "WHERE id=? AND status='PROPOSED'", (_fmt(datetime.now(timezone.utc)), plan_id))
    if not cur.rowcount:
        raise Conflict(f"Plan #{plan_id} is no longer waiting for a decision")
    return view(con, plan_id)


def format_plan(plan: dict) -> str:
    """Plain text for Telegram."""
    lines = [f"Plan #{plan['id']} · {plan['status'].lower()}"]
    if plan.get("reply"):
        lines.append(plan["reply"])
    for n, step in enumerate(plan["steps"], 1):
        args = ", ".join(f"{k}={str(v)[:80]}" for k, v in step["args"].items())
        mark = "⚠ " if step["risk"] == "high" else ""
        lines.append(f"{n}. {mark}{step['command']}({args})")
    for alert in plan["alerts"]:
        lines.append(("‼ " if alert["level"] == "danger" else "⚠ ") + alert["text"])
    for result in plan["results"]:
        lines.append(("✓ " if result["ok"] else "✗ ") + result["message"])
    if plan["needs_confirm"]:
        lines.append(f"Confirm before {plan['expires_at']} UTC.")
    return "\n".join(lines)
