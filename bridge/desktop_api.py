"""Narrow JSON bridge used by the TEAMYRA desktop process.

This keeps destructive Git lifecycle logic in the tested Python core rather than
duplicating it inside Electron. One invocation handles one action and prints one
JSON response to stdout.
"""
import contextvars
import datetime
import json
import os
import sys
import threading
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BRIDGE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("TEAMYRA_ROOT") or BRIDGE.parent).resolve()
WORKTREES = ROOT / "worktrees"
sys.path.insert(0, str(BRIDGE))

import worktree_manager
import observability
import project_memory
import workspace_tools
import media_engine


# Per-request environment in --serve mode (one long-lived process answers
# many desktop calls at once, each with its own token).
_REQUEST_ENV = contextvars.ContextVar("teamyra_request_env", default=None)

_LEAD_TOOLS = frozenset((
    "start_task", "job_status", "job_wait", "job_result", "job_cancel",
    "job_message", "worker_status", "team_report", "queue_list",
    "worktree_create", "worktree_diff", "worktree_merge", "worktree_discard",
    "test_run", "memory_search", "memory_add",
))
_LEAD_AUDIT_LOCK = threading.Lock()

def _audit_lead_tool(name, outcome, args_count=0):
    # Never log caller-provided names, arguments, or exception messages.
    entry = {
        "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "name": name if isinstance(name, str) and name in _LEAD_TOOLS else "denied",
        "outcome": outcome,
        "args_count": min(args_count, 100),
    }
    path = ROOT / "logs" / "lead-tools.jsonl"
    with _LEAD_AUDIT_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, separators=(",", ":")) + "\n")


def _bridge_token(payload):
    request_env = _REQUEST_ENV.get() or {}
    return (request_env.get("TEAMYRA_LOCAL_AGENT_TOKEN") or os.environ.get("TEAMYRA_LOCAL_AGENT_TOKEN")
            or payload.get("bridge_token"))


def handle(action, payload):
    payload = payload if isinstance(payload, dict) else {}

    if action == "lead.tool":
        name = None
        args_count = 0
        outcome = "denied"
        try:
            if not isinstance(payload.get("name"), str):
                raise ValueError("lead tool name is required")
            name = payload["name"]
            if name.startswith("lead."):
                name = name[5:]
            if name not in _LEAD_TOOLS:
                raise ValueError("unsupported lead tool")
            args = payload.get("args", {})
            if not isinstance(args, dict) or any(not isinstance(key, str) for key in args):
                raise ValueError("lead tool args must be an object with string keys")
            args_count = len(args)
            forwarded = dict(args)
            if name == "job_wait":
                timeout = forwarded.get("timeout_seconds", 120)
                if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not -1e999 < timeout < float("inf"):
                    raise ValueError("job_wait timeout_seconds must be a finite number")
                forwarded["timeout_seconds"] = min(timeout, 120)
            outcome = 'error'
            import server
            outcome = "error"
            result = server.tool_call(name, forwarded)
            if isinstance(result, dict) and result.get('ok') is False:
                outcome = 'error'
            else:
                outcome = 'success'
            return result
        except Exception:
            if outcome != "denied":
                outcome = "error"
            raise
        finally:
            _audit_lead_tool(name, outcome, args_count)

    if action == "scheduler.dispatch":
        import scheduler
        import job_transfer
        # A web-chat job that just stopped (limit, check, error) moves to
        # another agent first, so its continuation is dispatched right here.
        moved = []
        try:
            import server
            moved = job_transfer.sweep(ROOT, server.start_job)
        except Exception as exc:
            print("TEAMYRA hand-over error:", exc, file=sys.stderr, flush=True)
        result = scheduler.dispatch_once(ROOT, BRIDGE, sys.executable)
        if moved and isinstance(result, dict):
            result = {**result, "transferred": moved}
        return result

    if action == "codex.models":
        import server
        return server.codex_model_state()
    if action == "codex.set_model":
        import server
        return server.set_codex_model(payload.get("model"))
    if action == "antigravity.models":
        import server
        return server.antigravity_model_state(bool(payload.get("refresh")))
    if action == "antigravity.set_model":
        import server
        return server.set_antigravity_model(payload.get("model"))
    if action == "transfer.check":
        # Asked by a web-chat tab before it gives up on a paused job: is there
        # another ready agent that could continue it?
        import job_transfer
        import scheduler
        job_id = str(payload.get("job_id") or "")
        if not job_id or any(c in job_id for c in "/\\") or ".." in job_id:
            raise ValueError("job_id is required")
        meta = scheduler._read_json(ROOT / "jobs" / job_id / "meta.json")
        if not isinstance(meta, dict):
            raise ValueError("no such job")
        meta.setdefault("id", job_id)
        config = job_transfer.load_config()
        options = job_transfer.candidates(ROOT, meta, config) if job_transfer.transferable_now(meta, config) else []
        return {"possible": bool(options),
                # Paused long enough (transfer.pause_minutes) and someone can take it: move it now.
                "handover": bool(options) and job_transfer.pause_over(meta, config),
                "to": [info.get("label") or worker for worker, info, _ in options[:3]]}

    if action == "task.start":
        import server
        task = str(payload.get("task") or "").strip()
        project_path = str(payload.get("project_path") or "").strip()
        worker = str(payload.get("worker") or "auto").strip() or "auto"
        if not task:
            raise ValueError("task is required")
        if len(task) > 24000:
            raise ValueError("task is too long")
        if not project_path:
            raise ValueError("project_path is required")
        timeout_minutes = max(1, min(int(payload.get("timeout_minutes", 180)), 720))
        write = payload.get("write") is not False
        auto_failover = payload.get("auto_failover", worker == "auto") is True
        label = str(payload.get("label") or task.splitlines()[0])[:80]
        job_id, selected_worker = server.start_job(
            worker,
            task,
            project_path,
            label=label,
            timeout_minutes=timeout_minutes,
            write=write,
            auto_failover=auto_failover,
        )
        return {"job_id": job_id, "worker": selected_worker}

    if action == "task.cancel":
        import server
        job_id = str(payload.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        terminal_id = server.failover_terminal_job_id(job_id)
        server.read_meta(terminal_id)
        (server.JOBS / terminal_id / "CANCEL").write_text("cancel", encoding="utf-8")
        import scheduler
        scheduler.cancel_waiting_desktop_job(ROOT, terminal_id)
        return {
            "ok": True,
            "job_id": job_id,
            "cancelled_job_id": terminal_id,
        }

    if action == "observability.timeline":
        return observability.timeline(
            ROOT,
            payload.get("limit", 120),
            payload.get("project_path"),
            payload.get("worker"),
            payload.get("sources"),
            payload.get("query"),
            payload.get("since"),
        )
    if action == "observability.search":
        return observability.search_logs(
            ROOT,
            payload.get("query"),
            payload.get("limit", 50),
            payload.get("project_path"),
            payload.get("worker"),
            payload.get("kinds"),
        )
    if action == "media.claim":
        return media_engine.claim_next_job(ROOT, payload.get("surface"), payload.get("worker"),
                                           lane=payload.get("lane", 0), lanes=payload.get("lanes", 1),
                                           refs_key=payload.get("refs_key"), profile_id=payload.get("profile_id"),
                                           main=payload.get("main"), resume_only=payload.get("resume_only") is True)
    if action == "media.status":
        return media_engine.job_status(ROOT, payload.get("job_id"), payload.get("limit", 30),
                                       payload.get("batch_id"))
    if action == "media.recover-incomplete":
        return media_engine.recover_incomplete_jobs(ROOT)
    if action == "media.claimed-keys":
        return media_engine.claimed_result_keys(ROOT, payload.get("provider_url"))
    if action == "media.flow-project":
        return media_engine.flow_project_for(ROOT, payload.get("project_path"), lane=payload.get("lane", 0),
                                             profile_id=payload.get("profile_id"))
    if action == "media.status-many":
        return media_engine.status_many(ROOT, payload.get("job_ids") or [])
    if action == "media.suno-requeue":
        return media_engine.suno_requeue_uncreated(ROOT, payload["job_id"], reason=payload.get("reason"),
                                                   delay=payload.get("delay", 5))
    if action == "media.flow-requeue":
        return media_engine.flow_requeue_refused(ROOT, payload["job_id"], reason=payload.get("reason"),
                                                 delay=payload.get("delay", 60))
    if action == "media.release":
        return media_engine.release_job(ROOT, payload["job_id"], delay=payload.get("delay", 15),
                                        reason=payload.get("reason"))
    if action == "media.handoff":
        return media_engine.handoff_job(ROOT, payload["job_id"], reason=payload.get("reason"))
    if action == "media.batch":
        return media_engine.create_batch(ROOT, payload.get("requests") or [],
                                         max_parallel=payload.get("max_parallel"))
    if action == "media.gemini-limit":
        return media_engine.gemini_limit_handoff(ROOT, payload["job_id"], payload.get("profile_id"),
                                                 seconds=payload.get("seconds") or 3600, reason=payload.get("reason"),
                                                 scope=payload.get("scope") or "all")
    if action == "media.suno-limit":
        import media_suno
        return media_suno.limit_handoff(ROOT, payload["job_id"], payload.get("profile_id"),
                                        seconds=payload.get("seconds") or 3600, reason=payload.get("reason"),
                                        scope=payload.get("scope"))
    if action == "media.suno-preview-paths":
        import media_suno
        return media_suno.preview_paths(ROOT, payload["job_id"], payload.get("clips") or [])
    if action == "media.suno-register-previews":
        import media_suno
        return media_suno.register_previews(ROOT, payload["job_id"], payload.get("clips") or [])
    if action == "media.suno-account-status":
        import media_suno
        return media_suno.write_account_status(ROOT, payload.get("profile_id"), payload.get("patch") or {})
    if action == "media.suno-accounts":
        import media_suno
        return {"accounts": media_suno.suno_accounts(ROOT)}
    if action == "media.engine-cooldowns":
        return {"cooldowns": media_engine.engine_cooldowns(ROOT, payload.get("engine"))}
    if action == "media.cancel":
        return media_engine.cancel_job(ROOT, payload["job_id"])
    if action == "media.cancel-batch":
        return media_engine.cancel_batch(ROOT, payload["batch_id"])
    if action == "media.recover":
        return media_engine.recover_job(ROOT, payload["job_id"], automatic=payload.get("automatic") is True)
    if action == "media.prepare-output":
        return media_engine.prepare_output(ROOT, payload["job_id"])
    if action == "media.update-state":
        return media_engine.update_job_state(
            ROOT, payload["job_id"], payload["state"], payload.get("detail"), payload.get("extra")
        )
    if action == "media.patch":
        return media_engine.append_job_metadata(ROOT, payload["job_id"], payload.get("patch") or {})
    if action == "media.register-asset":
        return media_engine.register_asset(
            ROOT,
            payload["job_id"],
            payload["local_path"],
            provider=payload.get("provider") or "google-flow",
            provider_asset_id=payload.get("provider_asset_id"),
            provider_project_id=payload.get("provider_project_id"),
            provider_url=payload.get("provider_url"),
            generation_settings=payload.get("generation_settings"),
            metadata=payload.get("metadata"),
        )
    if action == "media.cleanup-staging":
        return media_engine.cleanup_staging(ROOT, payload["job_id"])
    if action == "media.connection-status":
        return media_engine.connection_status(ROOT)
    if action == "media.connection-update":
        return media_engine.write_connection_status(ROOT, payload.get("patch") or {}, payload.get("profile_id"))
    if action == "media.reconcile":
        return media_engine.mark_reconciled(
            ROOT,
            payload["job_id"],
            provider_submission=payload.get("provider_submission"),
            resume_state=payload.get("resume_state") or "generating",
        )
    if action == "media.resume-auth":
        return media_engine.resume_auth_jobs(ROOT)
    if action == "observability.usage":
        import server
        rows = []
        for worker, info in server.worker_registry().items():
            settings = server.worker_settings(info)
            rows.append({
                "worker": worker,
                "provider": info.get("provider"),
                "ready": None,
                "cooldown_seconds": server.cooldown_left(worker),
                "model": settings.get("model"),
                "effort": settings.get("effort"),
                "running_jobs": [item["id"] for item in server.running_jobs(worker)],
            })
        return observability.usage_snapshot(
            ROOT,
            rows,
            payload.get("project_path"),
        )
    if action == "memory.list":
        return project_memory.list_entries(
            ROOT, payload["project_path"], payload.get("kind"), payload.get("status", "active"),
            payload.get("tag"), payload.get("limit", 100),
        )
    if action == "memory.search":
        return project_memory.search(
            ROOT, payload["project_path"], payload["query"], payload.get("kinds"), payload.get("tags"),
            payload.get("status", "active"), payload.get("limit", 50),
        )
    if action == "memory.get":
        return project_memory.get(ROOT, payload["project_path"], payload["memory_id"])
    if action == "memory.add":
        return project_memory.add(
            ROOT, payload["project_path"], payload["kind"], payload["title"], payload["content"],
            payload.get("tags"), payload.get("importance", "normal"),
            payload.get("source_job_id"), payload.get("source_graph_id"),
        )
    if action == "memory.update":
        patch = {
            key: payload[key]
            for key in ("title", "content", "tags", "importance", "kind")
            if key in payload
        }
        return project_memory.update(ROOT, payload["project_path"], payload["memory_id"], **patch)
    if action == "memory.archive":
        return project_memory.archive(
            ROOT, payload["project_path"], payload["memory_id"], payload.get("reason"),
        )
    if action == "memory.context":
        return project_memory.context_pack(
            ROOT, payload["project_path"], payload.get("query"), payload.get("kinds"),
            payload.get("tags"), payload.get("max_chars", 8000), payload.get("limit", 40),
        )
    if action == "chatgpt.workspace.configure":
        # ``permissions`` can keep or lower the user-only switches (full_access,
        # outside_workspace, destructive_without_confirmation) but never raise
        # them. Raising one needs the separate ``access`` object together with
        # ``user_confirmed: true``, which only the desktop settings UI sends
        # after its confirmation dialog; the MCP chatgpt_control
        # workspace_configure path forwards ``permissions`` only.
        service = workspace_tools.WorkspaceToolService(ROOT)
        access = payload.get("access")
        user_confirmed = payload.get("user_confirmed") is True
        if access is not None and not str(payload.get("workspace") or "").strip():
            return service.set_access(
                access,
                token=_bridge_token(payload),
                actor="desktop-user",
                user_confirmed=user_confirmed,
            )
        return service.configure(
            payload.get("workspace"),
            payload.get("permissions"),
            token=_bridge_token(payload),
            actor="desktop-user" if access is not None else "chatgpt-normal",
            access=access,
            user_confirmed=user_confirmed,
        )
    if action == "chatgpt.workspace.status":
        return workspace_tools.WorkspaceToolService(ROOT).status(
            token=_bridge_token(payload),
        )
    if action == "chatgpt.tool.execute":
        return workspace_tools.WorkspaceToolService(ROOT).execute(
            payload.get("tool"),
            payload.get("args"),
            token=_bridge_token(payload),
            actor="chatgpt-normal",
            confirm=payload.get("confirm") is True,
        )
    if action == "chatgpt.tool.execute-in-workspace":
        return workspace_tools.WorkspaceToolService(ROOT).execute_in_workspace(
            payload.get("workspace"),
            payload.get("tool"),
            payload.get("args"),
            permissions=payload.get("permissions"),
            token=_bridge_token(payload),
            actor="chatgpt-normal",
            confirm=payload.get("confirm") is True,
            # Web-chat jobs delete workspace files into TEAMYRA's trash
            # without asking (ChatGPT could not remove files it replaced).
            recoverable_deletes=True,
        )
    if action == "chatgpt.process.authorize":
        return workspace_tools.WorkspaceToolService(ROOT).authorize_process(
            payload.get("workspace"),
            payload.get("command"),
            payload.get("cwd") or ".",
            permissions=payload.get("permissions"),
            token=_bridge_token(payload),
            actor=str(payload.get("actor") or "chatgpt-normal")[:100],
            confirm=payload.get("confirm") is True,
        )
    if action == "chatgpt.workspace.save-staged-file":
        return workspace_tools.WorkspaceToolService(ROOT).save_staged_file(
            payload.get("workspace"),
            payload.get("path"),
            payload.get("staged"),
            permissions=payload.get("permissions"),
            token=_bridge_token(payload),
            actor="chatgpt-normal",
        )
    if action == "worktree.list":
        return worktree_manager.list_managed(WORKTREES)
    if action == "worktree.status":
        return worktree_manager.status(WORKTREES, payload["worktree_id"])
    if action == "worktree.diff":
        return worktree_manager.diff(
            WORKTREES,
            payload["worktree_id"],
            payload.get("max_chars", 80000),
        )
    if action == "worktree.create":
        project_path = payload.get("project_path")
        if not project_path:
            raise ValueError("project_path is required")
        return worktree_manager.create(
            project_path,
            WORKTREES,
            payload.get("label") or "task",
            payload.get("base_ref") or "HEAD",
        )
    if action == "worktree.rebase":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.rebase requires confirm=true")
        return worktree_manager.rebase(WORKTREES, payload["worktree_id"])
    if action == "worktree.conflict.begin":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.conflict.begin requires confirm=true")
        return worktree_manager.begin_rebase_resolution(WORKTREES, payload["worktree_id"])
    if action == "worktree.conflict.detail":
        return worktree_manager.conflict_detail(
            WORKTREES, payload["worktree_id"], payload["path"], payload.get("max_chars", 300000),
        )
    if action == "worktree.conflict.resolve":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.conflict.resolve requires confirm=true")
        return worktree_manager.resolve_conflict(
            WORKTREES, payload["worktree_id"], payload["path"],
            payload.get("strategy", "manual"), payload.get("content"),
        )
    if action == "worktree.conflict.continue":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.conflict.continue requires confirm=true")
        return worktree_manager.continue_rebase_resolution(WORKTREES, payload["worktree_id"])
    if action == "worktree.conflict.abort":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.conflict.abort requires confirm=true")
        return worktree_manager.abort_rebase_resolution(WORKTREES, payload["worktree_id"])
    if action == "worktree.merge":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.merge requires confirm=true")
        return worktree_manager.merge(WORKTREES, payload["worktree_id"])
    if action == "worktree.discard":
        if payload.get("confirm") is not True:
            raise ValueError("worktree.discard requires confirm=true")
        return worktree_manager.discard(
            WORKTREES,
            payload["worktree_id"],
            payload.get("force", False),
        )
    raise ValueError(f"unsupported desktop core action: {action}")


SERVE_THREADS = 48


def serve():
    """Answer desktop calls over stdin/stdout, one JSON object per line:
    {"id", "action", "payload", "env"} in, {"id", "ok", "result"|"error"} out.

    TEAMYRA Desktop used to start a new Python process for every call. Its
    media tabs ask for work every few seconds and its web-chat tabs check
    their workspace, so several processes started each second even with no
    work. One process now answers them all, several at a time; the desktop
    falls back to a process per call if this one is not running.
    """
    import concurrent.futures
    import threading

    # The desktop writes UTF-8. A piped stdin on Windows reads cp1252 with
    # surrogateescape: every non-ASCII character arrived garbled, and bytes
    # cp1252 lacks (0x9D in "”") became lone surrogates that broke
    # terminal.run with "surrogates not allowed" (ISS-20261107-170009).
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    try:  # OpenCode's free models as workers (profiles/opencode/<model>), once
        import worker_registry
        worker_registry.seed_opencode_profiles(ROOT)
    except Exception as exc:
        print("OpenCode profiles not seeded:", exc, file=sys.stderr, flush=True)
    out = sys.stdout
    # A stray print in an action must never corrupt the reply stream.
    sys.stdout = sys.stderr
    write_lock = threading.Lock()

    def reply(message):
        line = json.dumps(message, ensure_ascii=False)
        with write_lock:
            out.write(line + "\n")
            out.flush()

    def run(request):
        request_id = request.get("id")
        token = _REQUEST_ENV.set(request.get("env") if isinstance(request.get("env"), dict) else {})
        try:
            result = handle(str(request.get("action") or ""), request.get("payload"))
            reply({"id": request_id, "ok": True, "result": result})
        except BaseException as exc:  # SystemExit from an action must not end the server
            reply({"id": request_id, "ok": False, "error": str(exc) or exc.__class__.__name__})
        finally:
            _REQUEST_ENV.reset(token)

    with concurrent.futures.ThreadPoolExecutor(max_workers=SERVE_THREADS, thread_name_prefix="desktop-api") as pool:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                continue
            if not isinstance(request, dict):
                continue
            pool.submit(run, request)


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: desktop_api.py <action> [json_payload] | --serve")
    if sys.argv[1] == "--serve":
        return serve()
    action = sys.argv[1]
    payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    try:
        result = handle(action, payload)
        response = {"ok": True, "result": result}
    except Exception as exc:
        response = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(response, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
