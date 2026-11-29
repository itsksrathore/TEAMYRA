"""Durable media-generation primitives for TEAMYRA.

The Python core owns provider-agnostic media jobs, asset metadata, routing intent,
filesystem organization, cancellation and restart reconciliation. Browser-specific
Google Flow/Flow Music automation stays in Electron.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

MEDIA_TYPES = {
    "image", "video", "music", "background_music", "instrumental", "song", "sound_effect", "text"
}
VISUAL_TYPES = {"image", "video", "sound_effect"}
MUSIC_TYPES = {"music", "background_music", "instrumental", "song"}
TRANSFORM_OPERATIONS = {
    "image_edit", "image_variation", "video_extend", "video_edit", "video_to_video",
    "music_remix", "music_extend", "music_replace_section",
}
JOB_STATES = {
    "queued", "preparing", "waiting_for_browser", "submitting", "generating",
    "processing", "downloading", "extracting_audio", "organizing", "completed",
    "failed", "cancelled", "needs_user_auth", "rate_limited",
    # A TEAMYRA helper agent has taken the job over (see media_support).
    "assisted",
}
TERMINAL_STATES = {"completed", "failed", "cancelled"}
ASSET_PREFIX = {
    "image": "IMG",
    "video": "VID",
    "music": "MUS",
    "background_music": "MUS",
    "instrumental": "MUS",
    "song": "MUS",
    "sound_effect": "SFX",
    # A Gemini answer (plain chat, Deep Research report, Canvas) saved as Markdown.
    "text": "DOC",
}
ASSET_FOLDER = {
    "image": "Images",
    "video": "Videos",
    "music": "Music",
    "background_music": "Music",
    "instrumental": "Music",
    "song": "Music",
    "sound_effect": "Sound Effects",
    "text": "Documents",
}
DEFAULT_EXTENSION = {
    "image": ".png",
    "video": ".mp4",
    "music": ".wav",
    "background_music": ".wav",
    "instrumental": ".wav",
    "song": ".wav",
    "sound_effect": ".wav",
    "text": ".md",
}
SAFE_FORMATS = {
    "image": {"png", "jpg", "jpeg", "webp"},
    "video": {"mp4", "webm"},
    "music": {"wav", "mp3", "m4a"},
    "background_music": {"wav", "mp3", "m4a"},
    "instrumental": {"wav", "mp3", "m4a"},
    "song": {"wav", "mp3", "m4a"},
    "sound_effect": {"wav", "mp3", "m4a"},
    "text": {"md", "txt"},
}
RUNTIME_IN_PROGRESS = {
    "preparing", "waiting_for_browser", "submitting", "generating", "processing",
    "downloading", "extracting_audio", "organizing",
}
MAX_PROMPT = 24000
MAX_REFERENCES = 24
MAX_HISTORY = 120
MAX_AUTO_RECOVERIES = 2
MAX_PARALLEL = 30
MAX_BATCH = 50
MAX_BACKPRESSURE_RELEASES = 8


def _possible_submission(job):
    text = str(job.get("error") or job.get("detail") or "").lower()
    legacy_intent_failure = text.startswith("selector_failure: intent: selector_failure:")
    return bool((job.get("provider_submission") or {}).get("submitted_at")) or job.get("reconcile_required") is True or (
        any(e.get("state") == "submitting" for e in job.get("history", [])) and
        job.get("submission_phase") != "preparing" and not legacy_intent_failure
    )


def recovery_plan(job):
    """Explain safe recovery using durable checkpoints, never a blind Generate retry."""
    failure = job.get("failure") or {}
    text = str(job.get("error") or job.get("detail") or "").lower()
    category = failure.get("category") or next((name for name in (
        "human_verification", "login_required", "credits_exhausted", "policy_refusal",
        "option_unavailable", "rate_limited", "reference_attach_failed", "core_timeout", "selector_failure", "output_mismatch", "result_match_failed", "provider_no_result", "download_failure", "browser_probe_failed",
    ) if name in text), "generation_failure")
    # TEAMYRA Core did not answer the desktop worker in time (busy under a big
    # queue): nothing about Flow, the existing submission can be resumed.
    if category == "generation_failure" and ("core did not answer" in text or "media state is busy" in text):
        category = "core_timeout"
    submission = job.get("provider_submission") or {}
    submitted = bool(submission.get("submitted_at"))
    possible = _possible_submission(job)
    plan = {"category": category, "action": "inspect_failure", "can_recover": False,
            "automatic": False, "submitted": submitted,
            "auto_attempts": int((job.get("recovery") or {}).get("auto_attempts") or 0),
            "max_auto_attempts": MAX_AUTO_RECOVERIES}
    state = job.get("state")
    if job.get("cancel_requested") or state in {"completed", "cancelled"}:
        plan.update(action="none", instruction="This job is finished or cancelled.")
    elif job.get("assisted_by"):
        plan.update(action="wait_for_helper", ticket_id=job["assisted_by"],
                    instruction="A TEAMYRA helper agent is handling this job (ticket " + str(job["assisted_by"]) +
                    "). Do not retry or resubmit it; poll this job or teamyra.media_ticket_status. The result is "
                    "delivered into this job id.")
    elif state not in {"failed", "needs_user_auth", "rate_limited"}:
        plan.update(action="wait", instruction="Poll teamyra.media_status for this job; do not create a replacement.")
    elif state == "needs_user_auth" or category in {"human_verification", "login_required"}:
        plan.update(action="restore_auth", instruction="Ask the user to sign in or finish verification, then call teamyra.media_resume_auth.")
    elif category == "result_match_failed":
        plan.update(action="report_issue", can_recover=submitted, automatic=False,
                    instruction="Flow produced results but TEAMYRA could not attribute them to this job. Do not resubmit or "
                                "reword: credits were already used. Call teamyra.media_report_issue (a helper/maintenance "
                                "delivers it) or teamyra.media_recover to retry matching and download.")
    elif category == "vids_tab_lost":
        plan.update(action="requeue", can_recover=False, automatic=False,
                    instruction="Google Vids lost this unfinished clip when TEAMYRA restarted. Queue the same request again with media_generate or media_batch (engine=vids).")
    elif state == "rate_limited" and category == "rate_limited" and (job.get("request") or {}).get("surface") == "suno":
        until = (job.get("failure") or {}).get("cooldown_until")
        download = (job.get("request") or {}).get("suno_action") == "download"
        plan.update(action="wait", can_recover=False, automatic=True, cooldown_until=until,
                    instruction=("This Suno account reached its download limit. The download waits until the limit resets "
                                 "(the clip exists only in this account) and runs then. Poll the same job; do not resubmit."
                                 if download else
                                 "A Suno account ran out of credits or hit a limit before this song was made. TEAMYRA rests "
                                 "that account and another signed-in Suno account takes the job (or this one once it has "
                                 "rested). Poll the same job; do not resubmit."))
    elif state == "rate_limited" and category == "rate_limited" and (job.get("request") or {}).get("surface") == "gemini":
        until = (job.get("failure") or {}).get("cooldown_until")
        plan.update(action="wait", can_recover=False, automatic=True, cooldown_until=until,
                    instruction="A Google account reached its Gemini usage limit before this job produced anything. "
                                "TEAMYRA rests that account and another signed-in account takes the job (or this one "
                                "once it has rested). Poll the same job; do not resubmit.")
    elif category == "option_unavailable":
        engine_name = "Suno" if (job.get("request") or {}).get("surface") == "suno" else "Gemini"
        plan.update(action="revise_request", can_recover=False, automatic=False,
                    instruction=engine_name + " does not offer the requested model or option in this account (the error lists "
                                "what it offers). Nothing was sent. Queue the request again with an option from that list.")
    elif category == "provider_no_result":
        plan.update(action="revise_request", can_recover=submitted, automatic=False,
                    instruction="Flow accepted the generation but no result appeared and a full project search found none; this is usually a silent moderation refusal. Reword the prompt and queue a new job. teamyra.media_recover only waits for the same submission again.")
    elif category == "output_mismatch":
        plan.update(action="revise_request",
                    instruction="Flow produced media that does not match the requested aspect ratio. Recovery would download the same result again; queue a new job if the output is still needed.")
    elif category in {"credits_exhausted", "policy_refusal"}:
        plan.update(action="add_credits" if category == "credits_exhausted" else "revise_request",
                    instruction="Resolve the provider refusal before requesting another generation.")
    elif possible and not (submitted and submission.get("provider_url")):
        plan.update(action="manual_reconciliation", instruction="Submission is uncertain and lacks provider identity. Inspect the provider; never submit again automatically.")
    else:
        recoverable = category in {"selector_failure", "download_failure", "browser_probe_failed", "browser_failure", "rate_limited",
                                   "reference_attach_failed", "core_timeout"} or (
            category == "generation_failure" and any(word in text for word in ("timed out", "timeout", "acknowledg", "page_transition")))
        if recoverable:
            action = "resume_existing_submission" if submitted else "retry_before_submission"
            plan.update(action=action, can_recover=True,
                        automatic=plan["auto_attempts"] < MAX_AUTO_RECOVERIES,
                        instruction="Call teamyra.media_recover with this job_id; poll the same job. Existing submissions reconcile and download without another Generate click.")
            if category == "reference_attach_failed":
                plan["instruction"] = ("Google Flow did not attach a reference image to the prompt (nothing was submitted). "
                                       "Call teamyra.media_recover with this job_id to try again, or queue the request again "
                                       "without references.")
            elif category == "core_timeout" and not submitted:
                plan["instruction"] = ("TEAMYRA Core answered too slowly before this job was submitted (nothing was spent). "
                                       "Call teamyra.media_recover with this job_id; it is retried automatically too.")
        else:
            plan["instruction"] = "Inspect this failure before recovery; do not create a replacement job blindly."
    if state in {"failed", "needs_user_auth", "rate_limited"} and not job.get("assisted_by"):
        plan["helper"] = ("If you cannot resolve this quickly, call teamyra.media_report_issue with this job id: a "
                          "TEAMYRA helper agent logs it, finishes the work and delivers into this job.")
    return plan


def _helper_view(job, helper_ticket):
    """The job as its own helper sees it: an ordinary stopped job."""
    if helper_ticket and job.get("assisted_by") == helper_ticket:
        view = dict(job)
        view["assisted_by"] = None
        if view.get("state") == "assisted":
            view["state"] = "failed"
        return view
    return job


def recover_job(root, job_id, *, automatic=False, helper_ticket=None):
    """Requeue a stopped job atomically, preserving submission/download identity.

    The helper owning an assisted job (helper_ticket) may recover it; the job
    stays assisted for its reporter until it completes.
    """
    with _state_lock(root):
        job = load_job(root, job_id)
        plan = recovery_plan(_helper_view(job, helper_ticket))
        if not plan["can_recover"] or (automatic and not plan["automatic"]):
            return {"job_id": job_id, "recovered": False, "recovery_plan": plan}
        recovery = dict(job.get("recovery") or {})
        recovery["auto_attempts"] = plan["auto_attempts"] + int(automatic)
        recovery["manual_attempts"] = int(recovery.get("manual_attempts") or 0) + int(not automatic)
        recovery.update(action=plan["action"], reset_browser=True, last_error=job.get("error") or job.get("detail"),
                        last_category=plan["category"], scheduled_at=time.time())
        job["recovery"] = recovery
        submitted = plan["submitted"]
        job["state"] = "waiting_for_browser" if submitted else "queued"
        job["reconcile_required"] = submitted
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["error"] = None
        delay = (5 * 2 ** (recovery["auto_attempts"] - 1)) if automatic else 0
        if plan["category"] == "rate_limited":
            delay = max(delay, 60)
        job["retry_after"] = max(time.time() + delay, float(job.get("retry_after") or 0))
        job.setdefault("history", []).append(_event(job["state"], "Recovery: " + plan["action"]))
        _save_job(root, job)
        return {"job_id": job_id, "recovered": True, "status": job["state"],
                "retry_after": job["retry_after"], "recovery": recovery, "recovery_plan": plan}

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_ASSET_ID_RE = re.compile(r"^TYR-(IMG|VID|MUS|SFX|DOC)-(\d{6,})$")
_JOB_ID_RE = re.compile(r"^media-[A-Za-z0-9._-]{8,96}$")
_BATCH_ID_RE = re.compile(r"^batch-[A-Za-z0-9._-]{8,96}$")


def _media_root(root):
    path = Path(root).resolve() / "media"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _jobs_dir(root):
    path = _media_root(root) / "jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _staging_root(root):
    path = _media_root(root) / "staging"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _assets_file(root):
    return _media_root(root) / "assets.json"


def _connection_file(root):
    return _media_root(root) / "connection.json"


def _lock_file(root):
    return _media_root(root) / ".state.lock"


def _read_json(path, default=None):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value
    except Exception:
        return default


def _replace_with_retry(source, destination):
    error = None
    for attempt in range(25):
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            error = exc
            time.sleep(min(0.02 * (attempt + 1), 0.25))
    if error:
        raise error


def _atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp.write_text(content, encoding="utf-8")
    try:
        _replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _index_file(root):
    return _media_root(root) / ".job-index.json"


def _summarize(job):
    """The fields queue decisions need, shaped like a job so the same helpers
    (_job_profile, _handler, _refs_key...) work on it."""
    request = job.get("request") or {}
    submission = job.get("provider_submission") or {}
    return {
        "job_id": job.get("job_id"), "state": job.get("state"), "batch_id": job.get("batch_id"),
        "created_at": job.get("created_at"), "updated_at": job.get("updated_at"),
        "retry_after": job.get("retry_after"), "cancel_requested": job.get("cancel_requested") is True,
        "reconcile_required": job.get("reconcile_required") is True, "operation": job.get("operation"),
        "source_profile_id": job.get("source_profile_id"), "claimed_profile": job.get("claimed_profile"),
        "claimed_lane": job.get("claimed_lane"), "claimed_at": job.get("claimed_at"),
        "possible_submission": _possible_submission(job),
        "request": {"surface": request.get("surface"), "max_parallel": request.get("max_parallel"),
                    "project_path": request.get("project_path"), "accounts": request.get("accounts"),
                    "gemini_tool": request.get("gemini_tool"), "suno_action": request.get("suno_action")},
        "provider_submission": {key: submission.get(key) for key in (
            "submitted_at", "provider_url", "profile_id", "lane", "result_key") if submission.get(key) is not None},
        "resolved_references": [{"asset_id": item.get("asset_id"), "path": item.get("path")}
                                for item in job.get("resolved_references") or [] if isinstance(item, dict)],
    }


_INDEX_MEMO = {}


def _file_stamp(path):
    try:
        stat = Path(path).stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _job_summaries(root):
    """Summaries of every job, re-reading only files changed since last time.

    Every Flow tab of every account claims from the queue; reading all job
    files (thousands, ~2 s) inside the state lock on each claim kept the lock
    busy and timed claims out. The cache is advisory: a file whose mtime or
    size changed is read again, and a claim re-reads its chosen job in full."""
    folder = _jobs_dir(root)
    cache_path = _index_file(root)
    # The parsed index is kept in memory while its file is unchanged: it holds
    # every job and parsing it on each claim (many tabs, every few seconds)
    # kept the state lock busy long enough to time out media.update-state.
    index_stamp = _file_stamp(cache_path)
    memo = _INDEX_MEMO.get(str(cache_path))
    if memo and index_stamp and memo[0] == index_stamp:
        entries = memo[1]
    else:
        cache = _read_json(cache_path, {})
        entries = cache.get("jobs") if isinstance(cache, dict) and cache.get("version") == 2 else None
        entries = entries if isinstance(entries, dict) else {}
        if index_stamp:
            if len(_INDEX_MEMO) > 16:
                _INDEX_MEMO.clear()
            _INDEX_MEMO[str(cache_path)] = (index_stamp, entries)
    fresh, changed = {}, False
    try:
        listing = list(os.scandir(folder))
    except OSError:
        listing = []
    for entry in listing:
        name = entry.name
        if not (name.startswith("media-") and name.endswith(".json")):
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        stamp = [stat.st_mtime_ns, stat.st_size]
        known = entries.get(name)
        if isinstance(known, dict) and known.get("stamp") == stamp and isinstance(known.get("job"), dict):
            fresh[name] = known
            continue
        job = _read_json(entry.path, None)
        if not isinstance(job, dict):
            continue
        fresh[name] = {"stamp": stamp, "job": _summarize(job)}
        changed = True
    if changed or len(fresh) != len(entries):
        tmp = cache_path.with_name(cache_path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
        try:
            tmp.write_text(json.dumps({"version": 2, "jobs": fresh}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_path)
            stamp = _file_stamp(cache_path)
            if stamp:
                _INDEX_MEMO[str(cache_path)] = (stamp, fresh)
        except OSError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    return [item["job"] for item in fresh.values()]


@contextmanager
def _state_lock(root, timeout=15.0):
    lock = _lock_file(root)
    deadline = time.time() + timeout
    fd = None
    while fd is None:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time()}".encode("ascii", errors="ignore"))
        except (FileExistsError, PermissionError):
            # Windows reports PermissionError while another process is deleting
            # the lock file; both mean "held right now", so wait and retry.
            try:
                age = time.time() - lock.stat().st_mtime
                if age > 30:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                raise TimeoutError("TEAMYRA media state is busy")
            time.sleep(0.03)
    try:
        yield
    finally:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass


def _is_relative_to(path, parent):
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def _validate_project(root, value):
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("project_path is required")
    path = Path(raw).expanduser().resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError("project_path must be an existing directory")
    if path == Path(path.anchor).resolve() or path == Path.home().resolve():
        raise PermissionError("project_path is too broad; choose a project directory")

    root = Path(root).resolve()
    sensitive = [
        root / "profiles", root / "jobs", root / "logs", root / "results",
        root / "worktrees", root / "tasks", root / "memory", root / "backups",
        root / "media", root / ".teamyra-desktop",
        Path.home() / ".ssh", Path.home() / ".gnupg", Path.home() / ".aws",
        Path.home() / ".azure", Path.home() / ".kube", Path.home() / ".docker",
        Path.home() / ".codex", Path.home() / ".claude", Path.home() / ".gemini",
    ]
    for blocked in sensitive:
        try:
            blocked = blocked.resolve()
        except OSError:
            continue
        if path == blocked or _is_relative_to(path, blocked):
            raise PermissionError("TEAMYRA runtime, system, or credential directories cannot be media projects")
    return path


def ensure_project_folders(root, project_path):
    project = _validate_project(root, project_path)
    base = project / "Generated Assets"
    folders = {}
    for name in ("Images", "Videos", "Music", "Sound Effects", "Documents", "References", "Frames", "Characters", "Metadata"):
        item = base / name
        item.mkdir(parents=True, exist_ok=True)
        folders[name] = str(item)
    return {"project_path": str(project), "generated_assets": str(base), "folders": folders}


def slugify(value, fallback="asset", max_length=64):
    text = str(value or "").strip().lower()
    text = _SLUG_RE.sub("_", text).strip("_")
    text = re.sub(r"_+", "_", text)
    return (text[:max_length].strip("_") or fallback)


def _prompt_slug(prompt, media_type):
    words = re.findall(r"[A-Za-z0-9]+", str(prompt or "").lower())
    filtered = [
        word for word in words
        if word not in {"generate", "create", "make", "cinematic", "realistic", "detailed", "a", "an", "the", "with", "and", "for", "of", "to"}
    ]
    return slugify("_".join(filtered[:7]), ASSET_FOLDER[media_type].lower().replace(" ", "_"), 56)


def route_for_type(media_type):
    if media_type in MUSIC_TYPES:
        return "music"
    if media_type in VISUAL_TYPES:
        return "visual"
    if media_type == "text":
        raise ValueError("type=text is a Gemini answer: use engine=gemini")
    raise ValueError(f"unsupported media type: {media_type}")


def _normalize_format(media_type, value):
    raw = str(value or "").strip().lower().lstrip(".")
    if not raw:
        return DEFAULT_EXTENSION[media_type].lstrip(".")
    if raw not in SAFE_FORMATS[media_type]:
        raise ValueError(f"unsupported {media_type} format: {raw}")
    return raw


def _normalize_references(values):
    refs = values or []
    if not isinstance(refs, list):
        raise ValueError("references must be an array")
    if len(refs) > MAX_REFERENCES:
        raise ValueError(f"references supports at most {MAX_REFERENCES} items")
    normalized = []
    for value in refs:
        text = str(value or "").strip()
        if not text:
            continue
        if len(text) > 2048:
            raise ValueError("reference value is too long")
        normalized.append(text)
    return normalized


def google_accounts(root):
    """Every Google Media account: id, name, enabled, last seen sign-in state."""
    import media_guide
    try:
        saved = json.loads((_media_root(root) / "connection.json").read_text(encoding="utf-8"))
    except Exception:
        saved = {}
    return media_guide._flow_accounts(root, saved if isinstance(saved, dict) else {})


def resolve_google_accounts(root, values):
    """Account ids for a job's `accounts` choice (ids or unique names).

    The job runs only in these accounts; each must exist and be enabled."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list) or not values:
        raise ValueError("accounts must be a non-empty array of Google Media account ids or names")
    accounts = google_accounts(root)
    chosen = []
    for value in values:
        text = str(value or "").strip()
        match = [item for item in accounts if item["profile_id"] == text]
        if not match:
            match = [item for item in accounts if item["name"].lower() == text.lower()]
        if not match:
            raise ValueError(f"unknown Google Media account: {text}; known: " +
                             ", ".join(f"{item['profile_id']} ({item['name']})" for item in accounts))
        if len(match) > 1:
            raise ValueError(f"several Google Media accounts are named {text!r}; use an id: " +
                             ", ".join(item["profile_id"] for item in match))
        item = match[0]
        if not item["enabled"]:
            raise ValueError(f"Google Media account {item['profile_id']} ({item['name']}) is disabled; "
                             "enable it with media_accounts first")
        if item["profile_id"] not in chosen:
            chosen.append(item["profile_id"])
    return chosen


def _sfx_prompt(prompt, vocals=False):
    base = str(prompt or "").strip()
    lowered = base.lower()
    positive_voice = re.sub(r"\b(?:no|without)\s+(?:vocals?|voices?|dialogue|speech|spoken dialogue|narration|singing)\b", "", lowered)
    wants_voice = vocals or any(word in positive_voice for word in ("dialogue", "speech", "spoken", "narration", "voice", "vocal", "singing"))
    constraints = ["Generate ONLY a single requested sound effect/audio event.",
                   "No background music.", "No musical score.", "No instruments.",
                   "No melody.", "No soundtrack."]
    if not wants_voice:
        constraints += ["No vocals.", "No singing.", "No spoken dialogue.", "No narration."]
    constraints += [
        "No unrelated ambient sounds unless explicitly requested.",
        "The audio should contain only the requested sound event(s): " + base,
    ]
    return base + "\n\nAUDIO CONSTRAINTS:\n" + "\n".join(constraints)


def normalize_generate_request(root, request):
    if not isinstance(request, dict):
        raise ValueError("media request must be an object")
    media_type = str(request.get("type") or "").strip().lower()
    engine = str(request.get("engine") or "flow").strip().lower()
    import media_suno
    if media_type == "audio":
        # "audio" is Suno's word for a song request; other engines name the kind.
        if not media_suno.is_suno_engine(engine):
            raise ValueError("type=audio is for engine=suno; use music, song or sound_effect")
        media_type = "music"
    if not media_suno.is_suno_engine(engine):
        for key in media_suno.SUNO_KEYS:
            if request.get(key) not in (None, "", {}):
                raise ValueError(f"{key} is only for engine=suno")
    if media_type not in MEDIA_TYPES:
        raise ValueError("type must be image, video, music, background_music, instrumental, song, or sound_effect")
    project = _validate_project(root, request.get("project_path"))
    prompt = str(request.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    if len(prompt) > MAX_PROMPT:
        raise ValueError("prompt is too long")
    if media_suno.is_suno_engine(engine):
        return media_suno.normalize_request(root, request, media_type, project, prompt)
    if engine in {"vids", "google-vids", "google_vids"}:
        return _normalize_vids_request(root, request, media_type, project, prompt)
    if engine in {"gemini", "google-gemini", "google_gemini"}:
        return _normalize_gemini_request(root, request, media_type, project, prompt)
    if engine not in {"flow", "google-flow", "google_flow"}:
        raise ValueError("engine must be flow (Google Flow), vids (Google Vids), gemini (Google Gemini) or suno (Suno)")
    for key in ("gemini_model", "gemini_mode", "gemini_tool", "gemini_thinking"):
        if request.get(key):
            raise ValueError(f"{key} is only for engine=gemini")

    default_model = "Lyria 3.5" if media_type in MUSIC_TYPES else (
        "Gemini Omni Flash" if media_type in {"video", "sound_effect"} else "auto"
    )
    result = {
        "type": media_type,
        "prompt": prompt,
        "provider_prompt": _sfx_prompt(prompt, request.get("vocals") is True) if media_type == "sound_effect" else prompt,
        "project_path": str(project),
        "surface": route_for_type(media_type),
        "aspect_ratio": str(request.get("aspect_ratio") or "").strip()[:32] or None,
        "duration": None,
        "format": _normalize_format(media_type, request.get("format")),
        "references": _normalize_references(request.get("references")),
        "output_count": max(1, min(int(request.get("output_count") or 1), 8)),
        "instrumental": request.get("instrumental") is True or media_type in {"instrumental", "background_music"},
        "vocals": request.get("vocals") is True,
        "lyrics": str(request.get("lyrics") or "").strip()[:MAX_PROMPT] or None,
        "model_preference": str(request.get("model_preference") or default_model).strip()[:120] or default_model,
        "generation_settings": {},
    }
    if request.get("max_parallel") is not None:
        result["max_parallel"] = max(1, min(int(request.get("max_parallel")), MAX_PARALLEL))
    if request.get("accounts"):
        result["accounts"] = resolve_google_accounts(root, request.get("accounts"))
    if request.get("duration") is not None:
        duration = float(request.get("duration"))
        if duration <= 0 or duration > 1800:
            raise ValueError("duration must be greater than 0 and at most 1800 seconds")
        result["duration"] = duration

    for key in ("first_frame", "last_frame", "character_reference", "audio_reference", "video_reference"):
        value = str(request.get(key) or "").strip()
        if value:
            result[key] = value

    defaults = {}
    if media_type == "image":
        defaults = {
            "download_quality": "prefer_4x_then_2x",
            "wait_for_upscale": True,
        }
    elif media_type == "video":
        defaults = {
            "generation_model": "Gemini Omni Flash",
            "generation_resolution": "720p",
            "download_quality": "1080p",
            "wait_for_upscale": True,
        }
    elif media_type == "sound_effect":
        defaults = {
            "generation_model": "Gemini Omni Flash",
            "generation_resolution": "360p",
            "download_quality": "source",
            "wait_for_upscale": False,
            "audio_only": True,
        }
    else:
        defaults = {
            "generation_model": "Lyria 3.5",
        }

    settings = request.get("generation_settings")
    if settings is not None and not isinstance(settings, dict):
        raise ValueError("generation_settings must be an object")
    bounded_settings = {
        str(key)[:80]: value
        for key, value in list((settings or {}).items())[:32]
        if isinstance(value, (str, int, float, bool)) or value is None
    }
    if "download_quality" in request:
        bounded_settings["download_quality"] = request.get("download_quality")
    if "generation_resolution" in request:
        bounded_settings["generation_resolution"] = request.get("generation_resolution")
    if "wait_for_upscale" in request:
        bounded_settings["wait_for_upscale"] = request.get("wait_for_upscale") is True
    if "audio_only" in request:
        bounded_settings["audio_only"] = request.get("audio_only") is True
    defaults.update(bounded_settings)
    if media_type == "video":
        resolution = str(defaults.get("generation_resolution") or "auto").lower()
        if resolution == "auto":
            resolution = "720p"
        if resolution not in {"360p", "720p"}:
            raise ValueError("Flow video generation supports 360p/720p; use generation_resolution=720p and download_quality=1080p for an upscaled download")
        defaults["generation_resolution"] = resolution
        quality = str(defaults.get("download_quality") or "auto").lower()
        if quality == "auto":
            quality = "1080p"
        if quality not in {"source", "1080p"}:
            raise ValueError("Flow video download_quality must be source or 1080p")
        defaults["download_quality"] = quality
        defaults["wait_for_upscale"] = quality != "source"
    elif media_type == "sound_effect":
        # SFX is an inexpensive source video followed by audio extraction.
        # A video-quality override must never upscale its discarded picture.
        defaults.update(generation_resolution="360p", download_quality="source",
                        wait_for_upscale=False, audio_only=True)

    mode = str(request.get("reference_mode") or "auto").strip().lower()
    if mode not in {"auto", "ingredients"}:
        raise ValueError("Omni supports reference_mode=ingredients or auto; exact first/last Frames are unavailable")
    if result.get("last_frame"):
        raise ValueError("Omni does not support last_frame; attach images directly with references as prompt ingredients")
    if result.get("first_frame") and media_type != "video":
        raise ValueError("first_frame compatibility alias requires type=video; use references for image ingredients")
    result["reference_mode"] = "ingredients"
    if result.get("first_frame"):
        result["reference_note"] = "Omni treats first_frame as a prompt image ingredient; it does not guarantee the exact opening frame. Prefer references."
    result["generation_settings"] = defaults
    ensure_project_folders(root, project)
    return result


VIDS_MODES = {"create", "extend", "edit", "animate"}
VIDS_MAX_REFERENCES = 3


def _normalize_vids_request(root, request, media_type, project, prompt):
    """A Google Vids (Omni) clip: create from text and up to 3 images, animate
    one image, extend or edit a video. 3-10 s, 16:9 or 9:16, 720p or 1080p."""
    if media_type != "video":
        raise ValueError("Google Vids makes videos: use type=video with engine=vids")
    mode = str(request.get("vids_mode") or "create").strip().lower()
    if mode not in VIDS_MODES:
        raise ValueError("vids_mode must be create, animate, extend or edit")
    refs = _normalize_references(request.get("references"))
    source = str(request.get("source_video") or "").strip() or None
    if mode in {"extend", "edit"} and not source:
        raise ValueError(f"vids_mode={mode} needs source_video (a video file in the project or a TEAMYRA video asset id)")
    if mode in {"create", "animate"} and source:
        raise ValueError("source_video is only for vids_mode=extend or edit")
    if mode == "extend" and refs:
        raise ValueError("vids_mode=extend takes no reference images")
    if mode == "animate" and len(refs) != 1:
        raise ValueError("vids_mode=animate needs exactly one image in references")
    if len(refs) > VIDS_MAX_REFERENCES:
        raise ValueError(f"Google Vids takes at most {VIDS_MAX_REFERENCES} reference images")
    aspect = str(request.get("aspect_ratio") or "16:9").strip()
    if aspect not in {"16:9", "9:16"}:
        raise ValueError("Google Vids aspect_ratio must be 16:9 or 9:16")
    duration = request.get("duration")
    if duration is not None:
        duration = float(duration)
        if not 3 <= duration <= 10:
            raise ValueError("Google Vids clips are 3 to 10 seconds long")
        duration = int(round(duration))
    settings = request.get("generation_settings") if isinstance(request.get("generation_settings"), dict) else {}
    resolution = str(request.get("generation_resolution") or settings.get("generation_resolution") or "1080p").lower()
    if resolution not in {"720p", "1080p"}:
        raise ValueError("Google Vids generation_resolution must be 720p or 1080p")
    result = {
        "type": "video",
        "prompt": prompt,
        "provider_prompt": prompt,
        "project_path": str(project),
        "surface": "vids",
        "engine": "vids",
        "vids_mode": mode,
        "aspect_ratio": aspect,
        "duration": duration,
        "format": _normalize_format("video", request.get("format")),
        "references": refs,
        "source_video": source,
        "output_count": 1,
        "instrumental": False,
        "vocals": False,
        "lyrics": None,
        "model_preference": "Omni",
        "reference_mode": "ingredients",
        "generation_settings": {"generation_model": "Omni", "generation_resolution": resolution,
                                "download_quality": "source", "wait_for_upscale": False, "engine": "google-vids"},
    }
    if request.get("max_parallel") is not None:
        result["max_parallel"] = max(1, min(int(request.get("max_parallel")), MAX_PARALLEL))
    if request.get("accounts"):
        result["accounts"] = resolve_google_accounts(root, request.get("accounts"))
    ensure_project_folders(root, project)
    return result


GEMINI_MODES = {"chat", "task"}
# Known tools of Gemini's "Upload & tools" menu and the asset each makes. Any
# other tool the menu lists is accepted by name and saves the answer as text.
GEMINI_TOOL_OUTPUT = {"none": "text", "image": "image", "video": "video", "deep_research": "text", "canvas": "text"}
GEMINI_TOOL_ALIASES = {
    "": "none", "chat": "none", "text": "none", "answer": "none",
    "images": "image", "create_image": "image", "create_images": "image", "image_generation": "image", "nano_banana": "image",
    "videos": "video", "create_video": "video", "create_videos": "video", "video_generation": "video", "veo": "video",
    "deepresearch": "deep_research", "research": "deep_research",
}
GEMINI_MAX_REFERENCES = 10
GEMINI_REFERENCE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".pdf", ".txt", ".md", ".markdown", ".csv", ".tsv",
    ".json", ".html", ".htm", ".xml", ".yaml", ".yml", ".rtf", ".doc", ".docx", ".pptx", ".xlsx", ".xls",
    ".py", ".js", ".ts", ".java", ".c", ".cpp", ".cs", ".go", ".rs", ".rb", ".php", ".sql", ".sh",
    ".mp4", ".mov", ".webm",
}
GEMINI_DEFAULT_MODEL = "Auto"


def normalize_gemini_name(value):
    """Case/space/punctuation-insensitive form of a Gemini menu label."""
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _gemini_tool(value):
    raw = str(value or "").strip().lower()
    key = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    key = GEMINI_TOOL_ALIASES.get(key, key)
    if not key:
        return "none"
    if not re.fullmatch(r"[a-z0-9_]{1,40}", key):
        raise ValueError("gemini_tool must be image, video, deep_research, canvas, none or another tool name from "
                         "Gemini's Upload & tools menu")
    return key


def _normalize_gemini_request(root, request, media_type, project, prompt):
    """A Google Gemini job: a chat (or Task) turn with an optional model, tool
    and uploaded files. Images and videos are saved as media; every other
    answer (plain, Deep Research, Canvas) as a Markdown document."""
    tool = _gemini_tool(request.get("gemini_tool"))
    if request.get("gemini_tool") in (None, "") and media_type in {"image", "video"}:
        tool = media_type
    output = GEMINI_TOOL_OUTPUT.get(tool, "text")
    if media_type != output:
        raise ValueError(f"engine=gemini with gemini_tool={tool} makes type={output}; got type={media_type}")
    mode = str(request.get("gemini_mode") or "chat").strip().lower()
    if mode not in GEMINI_MODES:
        raise ValueError("gemini_mode must be chat or task")
    model = re.sub(r"\s+", " ", str(request.get("gemini_model") or GEMINI_DEFAULT_MODEL)).strip()[:60]
    if not normalize_gemini_name(model):
        raise ValueError("gemini_model must name an entry of Gemini's mode picker (e.g. Auto, 4 Hydrogen, 4 Neon, 4 Carbon)")
    # "Thinking level" in Gemini's mode picker; High unless asked otherwise.
    thinking = str(request.get("gemini_thinking") or "high").strip().lower()
    if thinking not in ("low", "medium", "high"):
        raise ValueError("gemini_thinking must be low, medium or high")
    refs = _normalize_references(request.get("references"))
    if len(refs) > GEMINI_MAX_REFERENCES:
        raise ValueError(f"Gemini takes at most {GEMINI_MAX_REFERENCES} uploaded files")
    for key in ("vids_mode", "source_video", "first_frame", "last_frame", "lyrics"):
        if request.get(key):
            raise ValueError(f"{key} is not supported with engine=gemini")
    aspect = str(request.get("aspect_ratio") or "").strip()[:32] or None
    if aspect and output == "text":
        raise ValueError("aspect_ratio applies only to Gemini images and videos")
    settings = {"engine": "google-gemini", "gemini_model": model, "gemini_mode": mode, "gemini_tool": tool,
                "gemini_thinking": thinking,
                "download_quality": "source", "wait_for_upscale": False}
    result = {
        "type": media_type,
        "prompt": prompt,
        "provider_prompt": prompt,
        "project_path": str(project),
        "surface": "gemini",
        "engine": "gemini",
        "gemini_model": model,
        "gemini_thinking": thinking,
        "gemini_mode": mode,
        "gemini_tool": tool,
        "aspect_ratio": aspect,
        "duration": None,
        "format": _normalize_format(media_type, request.get("format")),
        "references": refs,
        "output_count": 1,
        "instrumental": False,
        "vocals": False,
        "lyrics": None,
        "model_preference": model,
        "reference_mode": "ingredients",
        "generation_settings": settings,
    }
    if request.get("max_parallel") is not None:
        result["max_parallel"] = max(1, min(int(request.get("max_parallel")), MAX_PARALLEL))
    if request.get("accounts"):
        result["accounts"] = resolve_google_accounts(root, request.get("accounts"))
    ensure_project_folders(root, project)
    return result


def _cooldowns_file(root):
    return _media_root(root) / "engine-cooldowns.json"


def engine_cooldowns(root, engine=None, now=None):
    """Live per-account engine cooldowns: [{engine, scope, profile_id, until, reason}]."""
    now = time.time() if now is None else now
    data = _read_json(_cooldowns_file(root), {})
    rows = data.get("cooldowns") if isinstance(data, dict) else None
    rows = [item for item in rows or [] if isinstance(item, dict) and float(item.get("until") or 0) > now]
    return [item for item in rows if engine is None or item.get("engine") == engine]


def _cooling_scopes(root, engine, profile, now=None):
    return {item.get("scope") or "all" for item in engine_cooldowns(root, engine, now)
            if _profile_id(item.get("profile_id")) == profile}


def set_engine_cooldown(root, engine, profile_id, seconds, reason=None, scope="all"):
    """Rest one account's engine (or one tool of it) after a usage limit."""
    engine = str(engine or "").strip().lower()
    if engine not in {"gemini", "suno"}:
        raise ValueError("engine cooldowns exist for gemini and suno only")
    if engine == "suno":
        scope = str(scope or "all").strip().lower()
        if scope not in {"all", "generate", "download"}:
            raise ValueError("Suno cooldown scope must be generate, download or all")
    else:
        scope = _gemini_tool(scope) if scope not in (None, "", "all") else "all"
    seconds = max(60.0, min(float(seconds or 3600), 7 * 24 * 3600))
    profile = _profile_id(profile_id)
    now = time.time()
    rows = [item for item in engine_cooldowns(root, None, now)
            if not (item.get("engine") == engine and _profile_id(item.get("profile_id")) == profile
                    and (item.get("scope") or "all") == scope)]
    entry = {"engine": engine, "scope": scope, "profile_id": profile, "until": now + seconds,
             "reason": str(reason or "usage limit")[:400], "since": now}
    rows.append(entry)
    _atomic_write(_cooldowns_file(root), {"version": 1, "cooldowns": rows})
    return entry


def clear_engine_cooldown(root, engine, profile_id=None):
    rows = [item for item in engine_cooldowns(root) if not (
        item.get("engine") == engine and (profile_id is None or _profile_id(item.get("profile_id")) == _profile_id(profile_id)))]
    _atomic_write(_cooldowns_file(root), {"version": 1, "cooldowns": rows})
    return {"cooldowns": rows}


def gemini_limit_handoff(root, job_id, profile_id, *, seconds=3600, reason=None, scope="all"):
    """The account hit a Gemini usage limit on this job: rest that account
    (for this tool, or all of Gemini) and give the job back to the queue so
    another account takes it. Gemini made nothing, so a new send is safe."""
    return engine_limit_handoff(root, "gemini", job_id, profile_id, seconds=seconds, reason=reason, scope=scope,
                                label="Gemini usage limit",
                                note="; the job moves to another account (or waits until this one rests)")


def engine_limit_handoff(root, engine, job_id, profile_id, *, seconds=3600, reason=None, scope="all",
                         label="Usage limit", note="", wait_for_cooldown=False):
    """Rest one account's engine after a limit and return the unfinished job to
    the queue. wait_for_cooldown: the job may only run in this account, so it
    is not retried before the account has rested."""
    with _state_lock(root):
        entry = set_engine_cooldown(root, engine, profile_id, seconds, reason, scope)
        job = load_job(root, job_id)
        if job.get("state") in TERMINAL_STATES:
            return {"job": public_job(job), "cooldown": entry}
        previous = dict(job.get("provider_submission") or {})
        job["state"] = "rate_limited"
        job["detail"] = (label + " in account " + entry["profile_id"] + ": " + entry["reason"] + note)[:1000]
        job["error"] = job["detail"]
        job["failure"] = {"category": "rate_limited", "at": time.time(), "profile_id": entry["profile_id"],
                          "cooldown_until": entry["until"], "scope": entry["scope"]}
        job.setdefault("limited_accounts", [])
        if entry["profile_id"] not in job["limited_accounts"]:
            job["limited_accounts"].append(entry["profile_id"])
        if previous:
            job["previous_submission"] = previous
        job["provider_submission"] = {}
        job["reconcile_required"] = False
        # Nothing was made: the next account starts from scratch (no reconciliation).
        job["submission_phase"] = "preparing"
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["retry_after"] = (entry["until"] + 1) if wait_for_cooldown else time.time() + 2
        job.setdefault("history", []).append(_event("rate_limited", job["detail"]))
        _save_job(root, job)
        return {"job": public_job(job), "cooldown": entry}


def _load_assets(root):
    data = _read_json(_assets_file(root), None)
    if not isinstance(data, dict):
        data = {}
    assets = data.get("assets")
    counters = data.get("counters")
    if not isinstance(assets, dict):
        assets = {}
    if not isinstance(counters, dict):
        counters = {}
    return {"version": 1, "assets": assets, "counters": counters}


def _save_assets(root, data):
    data = dict(data)
    data["version"] = 1
    data["updated_at"] = time.time()
    _atomic_write(_assets_file(root), data)


_ASSET_CACHE = {}


def _assets_snapshot(root):
    """Read-only asset registry, re-read only when assets.json changes.

    Every job status with an asset looked it up by parsing the whole registry
    (thousands of assets, ~0.1 s); listing 2,000 jobs took minutes."""
    path = _assets_file(root)
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    key = str(path.resolve())
    cached = _ASSET_CACHE.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    assets = _load_assets(root)["assets"]
    _ASSET_CACHE[key] = (stamp, assets)
    return assets


def get_asset(root, asset_id):
    asset_id = str(asset_id or "").strip().upper()
    if not _ASSET_ID_RE.fullmatch(asset_id):
        raise ValueError("invalid TEAMYRA asset id")
    asset = _assets_snapshot(root).get(asset_id)
    if not isinstance(asset, dict):
        raise ValueError(f"no such media asset: {asset_id}")
    return dict(asset)


def list_assets(root, project_path=None, asset_id=None, media_type=None, limit=100):
    if asset_id:
        return {"items": [get_asset(root, asset_id)], "count": 1}
    project_norm = str(Path(project_path).expanduser().resolve()).lower() if project_path else None
    media_type = str(media_type or "").strip().lower()
    if media_type and media_type not in MEDIA_TYPES:
        raise ValueError("invalid media type")
    rows = []
    for asset in _assets_snapshot(root).values():
        if not isinstance(asset, dict):
            continue
        if project_norm and str(asset.get("project_path") or "").lower() != project_norm:
            continue
        if media_type and asset.get("type") != media_type:
            continue
        rows.append(asset)
    rows.sort(key=lambda item: float(item.get("created_at") or 0), reverse=True)
    limit = max(1, min(int(limit or 100), 500))
    return {"items": rows[:limit], "count": min(len(rows), limit), "total": len(rows)}


def _resolve_reference(root, project, value):
    text = str(value or "").strip()
    if _ASSET_ID_RE.fullmatch(text.upper()):
        asset = get_asset(root, text.upper())
        path = Path(asset.get("local_path") or "").resolve()
        if not path.exists() or not path.is_file():
            raise ValueError(f"asset file is unavailable: {text}")
        return {
            "kind": "asset",
            "asset_id": asset["asset_id"],
            "path": str(path),
            "provider_asset_id": asset.get("provider_asset_id") or
                ((asset.get("metadata") or {}).get("download_action") or {}).get("result_key"),
            "provider_project_id": asset.get("provider_project_id"),
            "provider_url": asset.get("provider_url"),
            "type": asset.get("type"),
        }

    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = project / candidate
    candidate = candidate.resolve()
    if not _is_relative_to(candidate, project):
        raise PermissionError("reference path is outside project_path")
    if not candidate.exists() or not candidate.is_file():
        raise ValueError(f"reference file does not exist: {text}")
    if candidate.name.lower() in {".env", "auth.json", ".credentials.json", "credentials.json", "secrets.json"}:
        raise PermissionError("credential-like files cannot be used as media references")
    return {"kind": "file", "path": str(candidate)}


def resolve_request_references(root, request):
    project = Path(request["project_path"]).resolve()
    values = [(key, request[key]) for key in
              ("first_frame", "last_frame", "character_reference", "audio_reference", "video_reference")
              if request.get(key)]
    values += [("ingredient", value) for value in request.get("references") or []]
    resolved = []
    seen = {}
    for role, value in values:
        item = _resolve_reference(root, project, value)
        identity = (item.get("asset_id") or "", item["path"])
        if role in {"first_frame", "last_frame"} and (
                item.get("type") not in {None, "image"} or
                Path(item["path"]).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}):
            raise ValueError(role + " must reference an image")
        if identity in seen:
            existing = seen[identity]
            if role != "ingredient" and role not in existing["roles"]:
                existing["roles"].append(role)
            continue
        item["roles"] = [role]
        seen[identity] = item
        resolved.append(item)
    return resolved


def _job_path(root, job_id):
    job_id = str(job_id or "").strip()
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("invalid media job id")
    return _jobs_dir(root) / f"{job_id}.json"


def _new_job_id():
    return "media-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


def _event(state, detail=None):
    item = {"ts": time.time(), "state": state}
    if detail:
        item["detail"] = str(detail)[:1000]
    return item


def _prepare_job(root, request, *, operation=None, source_asset=None):
    normalized = normalize_generate_request(root, request)
    refs = resolve_request_references(root, normalized)
    if normalized.get("surface") == "gemini":
        for item in refs:
            if Path(item["path"]).suffix.lower() not in GEMINI_REFERENCE_SUFFIXES:
                raise ValueError("Gemini cannot upload " + Path(item["path"]).name +
                                 ": use images, PDFs, text/Office/code files or short videos")
    parent_ids =[item["asset_id"] for item in refs if item.get("asset_id")]
    if normalized.get("source_video"):
        source = _resolve_reference(root, Path(normalized["project_path"]).resolve(), normalized["source_video"])
        if Path(source["path"]).suffix.lower() not in {".mp4", ".mov", ".webm", ".m4v"}:
            raise ValueError("source_video must be an MP4, MOV or WebM video")
        normalized["resolved_source"] = source
        if source.get("asset_id") and source["asset_id"] not in parent_ids:
            parent_ids.insert(0, source["asset_id"])
    if source_asset and source_asset.get("asset_id") not in parent_ids:
        parent_ids.insert(0, source_asset["asset_id"])
    return normalized, refs, parent_ids


def create_job(root, request, *, operation=None, source_asset=None, batch_id=None, prepared=None):
    normalized, refs, parent_ids = prepared or _prepare_job(
        root, request, operation=operation, source_asset=source_asset)
    job_id = _new_job_id()
    now = time.time()
    job = {
        "job_id": job_id,
        "batch_id": batch_id,
        "state": "queued",
        "created_at": now,
        "updated_at": now,
        "attempt": 0,
        "cancel_requested": False,
        "claimed_by": None,
        "claimed_at": None,
        "reconcile_required": False,
        "operation": operation,
        # An edit runs in the Google account whose Flow project holds its source.
        "source_profile_id": ((source_asset or {}).get("metadata") or {}).get("google_profile_id") if operation else None,
        "resolved_source": normalized.pop("resolved_source", None),
        "request": normalized,
        "resolved_references": refs,
        "parent_asset_ids": parent_ids,
        "provider": None,
        "provider_surface": {"music": "google-flow-music", "vids": "google-vids", "gemini": "google-gemini", "suno": "suno"}.get(
            normalized["surface"], "google-flow"),
        "provider_submission": {},
        "planned_output": None,
        "asset_id": None,
        "error": None,
        "history": [_event("queued", "Media job created")],
    }
    _atomic_write(_job_path(root, job_id), job)
    return public_job(job)


def _new_batch_id():
    return "batch-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


def create_batch(root, requests, *, max_parallel=None, accounts=None):
    """Queue many independent jobs under one batch id.

    Every request is validated before any job is written, so an invalid entry
    never leaves a partially queued batch behind.
    """
    if not isinstance(requests, list) or not requests:
        raise ValueError("requests must be a non-empty array")
    if len(requests) > MAX_BATCH:
        raise ValueError(f"media_batch accepts at most {MAX_BATCH} requests")
    if max_parallel is not None:
        max_parallel = max(1, min(int(max_parallel), MAX_PARALLEL))
    prepared = []
    for index, item in enumerate(requests):
        if not isinstance(item, dict):
            raise ValueError(f"requests[{index}] must be an object")
        item = dict(item)
        if max_parallel is not None and item.get("max_parallel") is None:
            item["max_parallel"] = max_parallel
        if accounts and not item.get("accounts"):
            item["accounts"] = accounts
        try:
            prepared.append((item, _prepare_job(root, item)))
        except (ValueError, PermissionError) as exc:
            raise type(exc)(f"requests[{index}]: {exc}") from exc
    batch_id = _new_batch_id()
    jobs = [create_job(root, item, batch_id=batch_id, prepared=ready) for item, ready in prepared]
    # Compact per-job rows keep bulk responses small for agents; full detail
    # (settings, recovery plan) is one media_status call away.
    rows = [{key: job.get(key) for key in (
        "job_id", "status", "type", "prompt_preview", "provider_surface", "max_parallel")} for job in jobs]
    settings = [job.get("generation_settings") or {} for job in jobs]
    return {"batch_id": batch_id, "count": len(jobs), "max_parallel": max_parallel,
            "jobs": rows, "generation_settings": settings[0] if all(item == settings[0] for item in settings) else settings,
            "next": "Poll teamyra.media_status with this batch_id; do not resubmit queued jobs."}


def batch_status(root, batch_id):
    batch_id = str(batch_id or "").strip()
    if not _BATCH_ID_RE.fullmatch(batch_id):
        raise ValueError("invalid media batch id")
    rows = []
    ids = [item["job_id"] for item in _job_summaries(root) if item.get("batch_id") == batch_id and item.get("job_id")]
    for job_id in ids:
        job = _read_json(_job_path(root, job_id), None)
        if isinstance(job, dict) and job.get("batch_id") == batch_id:
            item = public_job(job)
            if job.get("asset_id"):
                try:
                    asset = get_asset(root, job["asset_id"])
                    item["asset"] = {"asset_id": asset["asset_id"], "local_path": asset.get("local_path")}
                except Exception:
                    pass
            if job.get("asset_ids"):
                item["assets"] = []
                for asset_id in job["asset_ids"]:
                    try:
                        asset = get_asset(root, asset_id)
                        meta = asset.get("metadata") or {}
                        item["assets"].append({"asset_id": asset_id, "local_path": asset.get("local_path"),
                                               "clip_id": asset.get("provider_asset_id"), "title": meta.get("title"),
                                               "duration": meta.get("duration")})
                    except Exception:
                        pass
            rows.append(item)
    if not rows:
        raise ValueError(f"no such media batch: {batch_id}")
    rows.sort(key=lambda item: float(item.get("created_at") or 0))
    counts = {}
    for item in rows:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    finished = sum(counts.get(state, 0) for state in TERMINAL_STATES)
    return {"batch_id": batch_id, "total": len(rows), "counts": counts,
            "completed": counts.get("completed", 0), "finished": finished,
            "done": finished == len(rows), "jobs": rows}


def create_transform_job(root, request):
    if not isinstance(request, dict):
        raise ValueError("transform request must be an object")
    operation = str(request.get("operation") or "").strip().lower()
    if operation not in TRANSFORM_OPERATIONS:
        raise ValueError("unsupported media transform operation")
    asset = get_asset(root, request.get("asset_id"))
    target_type = {
        "image_edit": "image",
        "image_variation": "image",
        "video_extend": "video",
        "video_edit": "video",
        "video_to_video": "video",
        "music_remix": "music",
        "music_extend": "music",
        "music_replace_section": "music",
    }[operation]
    generate = {
        "type": target_type,
        "prompt": str(request.get("prompt") or f"{operation} {asset['asset_id']}"),
        "project_path": request.get("project_path") or asset.get("project_path"),
        "references": [asset["asset_id"], *(request.get("references") or [])],
        "duration": request.get("duration"),
        "aspect_ratio": request.get("aspect_ratio"),
        "format": request.get("format"),
        "generation_settings": request.get("generation_settings") or {},
    }
    for key in ("first_frame", "last_frame", "character_reference", "audio_reference", "video_reference"):
        if request.get(key):
            generate[key] = request[key]
    for key in ("reference_mode", "download_quality", "generation_resolution", "wait_for_upscale", "audio_only"):
        if key in request:
            generate[key] = request[key]
    if target_type == "music":
        generate["instrumental"] = request.get("instrumental") is True
    return create_job(root, generate, operation=operation, source_asset=asset)


def load_job(root, job_id):
    path = _job_path(root, job_id)
    if not path.exists():
        raise ValueError(f"no such media job: {job_id}")
    job = _read_json(path, None)
    if not isinstance(job, dict):
        raise ValueError(f"media job is corrupt: {job_id}")
    return job


def _save_job(root, job):
    job["updated_at"] = time.time()
    history = job.get("history")
    if isinstance(history, list) and len(history) > MAX_HISTORY:
        job["history"] = history[-MAX_HISTORY:]
    _atomic_write(_job_path(root, job["job_id"]), job)
    return job


def public_job(job):
    result = {
        "job_id": job.get("job_id"),
        "batch_id": job.get("batch_id"),
        "status": job.get("state"),
        "detail": job.get("detail"),
        "type": job.get("request", {}).get("type"),
        "prompt_preview": str(job.get("request", {}).get("prompt") or "")[:160],
        "max_parallel": job.get("request", {}).get("max_parallel"),
        "accounts": job.get("request", {}).get("accounts"),
        "lane": (job.get("provider_submission") or {}).get("lane"),
        "profile_id": _handler(job)[0],
        "handled_by": _handled_by(job),
        "operation": job.get("operation"),
        "project_path": job.get("request", {}).get("project_path"),
        "provider_surface": job.get("provider_surface"),
        "generation_settings": dict(job.get("request", {}).get("generation_settings") or {}),
        "reference_mode": job.get("request", {}).get("reference_mode", "ingredients"),
        "parent_asset_ids": list(job.get("parent_asset_ids") or []),
        "reference_note": job.get("request", {}).get("reference_note"),
        "asset_id": job.get("asset_id"),
        "asset_ids": list(job.get("asset_ids") or []) or None,
        "assisted_by": job.get("assisted_by"),
        "fulfilled_by": job.get("fulfilled_by"),
        "error": job.get("error"),
        "failure": dict(job.get("failure") or {}),
        "recovery": dict(job.get("recovery") or {}),
        "recovery_plan": recovery_plan(job),
        "retry_after": job.get("retry_after"),
        "cancel_requested": job.get("cancel_requested") is True,
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }
    if job.get("asset_id"):
        try:
            result["asset"] = get_asset(Path(job.get("_root")) if job.get("_root") else ".", job["asset_id"])
        except Exception:
            pass
    return result


def job_status(root, job_id=None, limit=30, batch_id=None, compact=False):
    if batch_id and not job_id:
        return batch_status(root, batch_id)
    if job_id:
        job = load_job(root, job_id)
        result = public_job(job)
        if job.get("asset_id"):
            try:
                result["asset"] = get_asset(root, job["asset_id"])
            except Exception:
                pass
        if job.get("asset_ids"):
            result["assets"] = []
            for asset_id in job["asset_ids"]:
                try:
                    result["assets"].append(get_asset(root, asset_id))
                except Exception:
                    pass
        result["history"] = list(job.get("history") or [])[-30:]
        submission = dict(job.get("provider_submission") or {})
        if compact:
            # For agents: baselines hold hundreds of tile keys; the count is enough.
            # The desktop worker reads the full baseline (compact=False) to match results.
            for key in ("baseline_result_keys", "baseline_result_labels"):
                if isinstance(submission.get(key), list):
                    submission[key + "_count"] = len(submission.pop(key))
        result["provider_submission"] = submission
        return result
    # Pick the newest jobs from the index and read only those in full.
    summaries = sorted(_job_summaries(root), key=lambda item: float(item.get("created_at") or 0), reverse=True)
    limit = max(1, min(int(limit or 30), 200))
    rows = []
    for item in summaries[:limit]:
        job = _read_json(_job_path(root, item["job_id"]), None) if item.get("job_id") else None
        if isinstance(job, dict):
            rows.append(public_job(job))
    return {"jobs": rows, "count": len(rows), "total": len(summaries)}


def status_many(root, job_ids):
    """Compact state for many in-flight jobs in one core round trip."""
    if not isinstance(job_ids, list):
        raise ValueError("job_ids must be an array")
    result = {}
    for job_id in job_ids[:MAX_PARALLEL * 2]:
        try:
            job = load_job(root, job_id)
        except ValueError as exc:
            result[str(job_id)] = {"missing": True, "error": str(exc)[:300]}
            continue
        result[job["job_id"]] = {
            "state": job.get("state"),
            "cancel_requested": job.get("cancel_requested") is True,
            "provider_submission": dict(job.get("provider_submission") or {}),
        }
    return {"jobs": result}


_FLOW_PROJECT_RE = re.compile(r"^(https://flow\.google\.com/project/[A-Za-z0-9-]+)")


DEFAULT_PROFILE = "google"


def _profile_id(value):
    value = str(value or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", value) else DEFAULT_PROFILE


def _job_lane(job):
    """Flow tab (lane) a job was submitted from; jobs from before lanes are lane 0."""
    try:
        return max(0, int((job.get("provider_submission") or {}).get("lane") or 0))
    except (TypeError, ValueError):
        return 0


def _job_profile(job):
    """Google account a job was submitted from. Its Flow project, results and
    downloads exist only in that account. Jobs from before several accounts ran
    were all submitted by the default account."""
    return _profile_id((job.get("provider_submission") or {}).get("profile_id"))


def _handler(job):
    """(profile, lane) working on a job: its submitter, else its current claimant."""
    submission = job.get("provider_submission") or {}
    if submission.get("submitted_at") or submission.get("provider_url"):
        return _job_profile(job), _job_lane(job)
    if job.get("claimed_profile") and job.get("state") not in {"queued", "cancelled"}:
        try:
            lane = max(0, int(job.get("claimed_lane") or 0))
        except (TypeError, ValueError):
            lane = 0
        return _profile_id(job["claimed_profile"]), lane
    return None, None


def _handled_by(job):
    profile, lane = _handler(job)
    return f"{profile} tab {lane + 1}" if profile else None


def _refs_key(job):
    refs = job.get("resolved_references") or []
    return "|".join(sorted(str(item.get("asset_id") or item.get("path") or "")
                           for item in refs if isinstance(item, dict)))


def flow_project_for(root, project_path, lane=0, profile_id=None):
    """Most recent Flow project used by jobs of this local project folder.

    Keeping one folder in one Flow project keeps its uploads and results
    together, so reference pickers see them and no empty projects are created.
    Each Google account and each of its Flow tabs (lanes) keeps its own project
    for the folder: another account's project URL only opens a 404.
    """
    try:
        lane = max(0, int(lane or 0))
    except (TypeError, ValueError):
        lane = 0
    profile = _profile_id(profile_id)
    wanted = ""
    if project_path:
        try:
            wanted = str(Path(project_path).expanduser().resolve()).lower()
        except (OSError, ValueError, TypeError):
            return {"provider_url": None, "lane": lane, "profile_id": profile}
    elif lane == 0:
        return {"provider_url": None, "lane": lane, "profile_id": profile}
    # The project holding most of the folder's results wins; recency breaks ties.
    # A project several tabs of the account used (two tabs once raced into one)
    # belongs to the lowest tab only; the others are told to avoid it, since
    # two tabs watching one project confuse result and failure attribution.
    usage = {}
    first_lane = {}
    for job in _job_summaries(root):
        if str((job.get("request") or {}).get("project_path") or "").lower() != wanted:
            continue
        if _job_profile(job) != profile:
            continue
        submission = job.get("provider_submission") or {}
        match = _FLOW_PROJECT_RE.match(str(submission.get("provider_url") or ""))
        if not match:
            continue
        url = match.group(1)
        first_lane[url] = min(first_lane.get(url, _job_lane(job)), _job_lane(job))
        if _job_lane(job) != lane:
            continue
        count, latest = usage.get(url, (0, 0.0))
        usage[url] = (count + 1, max(latest, float(submission.get("submitted_at") or 0)))
    taken = sorted(url for url, owner in first_lane.items() if owner != lane)
    usage = {url: value for url, value in usage.items() if first_lane.get(url) == lane}
    if not usage:
        return {"provider_url": None, "jobs": 0, "lane": lane, "profile_id": profile, "taken": taken}
    url, (count, latest) = max(usage.items(), key=lambda item: item[1])
    return {"provider_url": url, "jobs": count, "submitted_at": latest or None, "lane": lane, "profile_id": profile,
            "taken": taken}


def claimed_result_keys(root, provider_url=None):
    """Result tiles already owned by a job (key -> job id), optionally in one Flow
    project. Durable across desktop restarts, unlike the worker's memory."""
    project = (_FLOW_PROJECT_RE.match(str(provider_url or "")) or [None, None])[1] if provider_url else None
    claimed = {}
    for job in _job_summaries(root):
        if job.get("state") == "cancelled":
            continue
        submission = job.get("provider_submission") or {}
        key = submission.get("result_key")
        if not key:
            continue
        if project and not str(submission.get("provider_url") or "").startswith(project):
            continue
        claimed[str(key)] = job["job_id"]
    return {"claimed": claimed}


def suno_requeue_uncreated(root, job_id, *, reason=None, delay=5.0):
    """A Suno job whose Create never reached Suno (the account's Library lists
    no song for it two minutes after the click; checked by the desktop worker)
    goes back to the queue with its submission cleared, so it runs again
    instead of waiting 15 minutes for clips that do not exist. Suno only."""
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("provider_surface") != "suno" and (job.get("request") or {}).get("engine") != "suno":
            raise ValueError("only Suno jobs can be requeued this way")
        if job.get("state") not in {"generating", "submitting", "preparing", "waiting_for_browser"}:
            raise ValueError(f"media job cannot be requeued from state {job.get('state')}")
        recovery = dict(job.get("recovery") or {})
        count = int(recovery.get("suno_uncreated_requeues") or 0) + 1
        if count > 2:
            raise ValueError("this Suno job was already requeued twice without Suno creating it")
        recovery["suno_uncreated_requeues"] = count
        job["recovery"] = recovery
        job["provider_submission"] = None
        job["submission_phase"] = "preparing"
        job["reconcile_required"] = False
        job["state"] = "queued"
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["retry_after"] = time.time() + max(0.0, min(float(delay or 0), 600.0))
        job.setdefault("history", []).append(_event("queued", reason or "Suno did not create this song; queued again"))
        _save_job(root, job)
        return job


def flow_requeue_refused(root, job_id, *, reason=None, delay=60.0):
    """A Flow job whose tile Flow failed with "unusual activity, please wait"
    (the account was throttled; nothing was made) goes back to the queue with
    its submission cleared, at most 3 times. Checked by the desktop worker.
    A job already failed as provider_no_result (its tile failed so before
    TEAMYRA knew the throttle text) may be requeued the same way."""
    with _state_lock(root):
        job = load_job(root, job_id)
        if (job.get("request") or {}).get("engine") not in (None, "", "flow"):
            raise ValueError("only Google Flow jobs can be requeued this way")
        no_result = job.get("state") == "failed" and "provider_no_result" in str(job.get("error") or "")
        if job.get("state") not in {"generating", "submitting", "waiting_for_browser"} and not no_result:
            raise ValueError(f"media job cannot be requeued from state {job.get('state')}")
        recovery = dict(job.get("recovery") or {})
        count = int(recovery.get("flow_throttle_requeues") or 0) + 1
        if count > 3:
            raise ValueError("this Flow job was already requeued 3 times after throttling")
        recovery["flow_throttle_requeues"] = count
        job["recovery"] = recovery
        job["provider_submission"] = None
        job["submission_phase"] = "preparing"
        job["reconcile_required"] = False
        job["state"] = "queued"
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["retry_after"] = time.time() + max(0.0, min(float(delay or 0), 1800.0))
        job.setdefault("history", []).append(_event("queued", reason or "Google Flow throttled this account; queued again"))
        _save_job(root, job)
        return job


def release_job(root, job_id, *, delay=15.0, reason=None):
    """Return a claimed job to the queue before its paid submission.

    Used for provider backpressure while other generations are still running.
    A job that may have reached Generate is never released for a second click.
    """
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("state") not in {"preparing", "waiting_for_browser", "submitting"}:
            raise ValueError(f"media job cannot be released from state {job.get('state')}")
        if _possible_submission(job) or job.get("submission_phase") not in {None, "preparing"}:
            raise ValueError("media job may have been submitted; it cannot be released for resubmission")
        recovery = dict(job.get("recovery") or {})
        releases = int(recovery.get("backpressure_releases") or 0) + 1
        if releases > MAX_BACKPRESSURE_RELEASES:
            raise ValueError("media job exceeded its provider backpressure retry budget")
        recovery["backpressure_releases"] = releases
        job["recovery"] = recovery
        job["state"] = "queued"
        job["claimed_by"] = None
        job["claimed_at"] = None
        # Keep the explicit pre-click checkpoint so release history never reads
        # as a possible submission.
        if job.get("submission_phase") is None and any(
                e.get("state") == "submitting" for e in job.get("history", [])):
            job["submission_phase"] = "preparing"
        job["attempt"] = max(0, int(job.get("attempt") or 0) - 1)
        job["retry_after"] = time.time() + max(0.0, min(float(delay or 0), 600.0))
        job.setdefault("history", []).append(_event(
            "queued", "Provider is busy; waiting for a free generation slot" + (": " + str(reason)[:300] if reason else "")))
        _save_job(root, job)
        return public_job(job)


def handoff_job(root, job_id, reason=None):
    """Return a claimed, never-submitted job to the queue for another account.

    Used when the claiming account is signed out, challenged or out of credits
    while other accounts can work. Unlike release_job it spends no retry budget:
    the job itself did nothing wrong."""
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("state") not in {"preparing", "waiting_for_browser", "submitting"}:
            raise ValueError(f"media job cannot be handed off from state {job.get('state')}")
        if _possible_submission(job) or job.get("submission_phase") not in {None, "preparing"}:
            raise ValueError("media job may have been submitted; only its own account can finish it")
        job["state"] = "queued"
        # The last detail was the claimant's ("Submitting..."); say why it waits.
        job["detail"] = ("Waiting for a Google account that can take it" +
                         (" (" + str(reason)[:200] + ")" if reason else ""))
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["claimed_profile"] = None
        job["claimed_lane"] = None
        job["attempt"] = max(0, int(job.get("attempt") or 0) - 1)
        if job.get("submission_phase") is None and any(
                e.get("state") == "submitting" for e in job.get("history", [])):
            job["submission_phase"] = "preparing"
        job.setdefault("history", []).append(_event(
            "queued", "Handed to another Google account" + (": " + str(reason)[:300] if reason else "")))
        _save_job(root, job)
        return public_job(job)


def update_job_state(root, job_id, state, detail=None, extra=None):
    state = str(state or "").strip()
    if state not in JOB_STATES:
        raise ValueError(f"invalid media job state: {state}")
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("state") in TERMINAL_STATES and state != job.get("state"):
            raise ValueError(f"media job is already {job.get('state')}")
        job["state"] = state
        if detail:
            job["detail"] = str(detail)[:1000]
        if state == "failed":
            job["error"] = str(detail or "media generation failed")[:2000]
            if job.get("assisted_by"):
                # A helper already owns this job; its reporter keeps waiting.
                job["state"] = "assisted"
        elif state not in {"rate_limited", "needs_user_auth"}:
            job["error"] = None
        if isinstance(extra, dict):
            allowed = {
                "provider", "provider_surface", "provider_submission", "planned_output", "asset_id",
                "retry_after", "capabilities", "reconcile_required", "claimed_by", "claimed_at",
                "attempt", "download", "processing", "result_metadata", "failure", "submission_phase", "recovery",
            }
            for key, value in extra.items():
                if key in allowed:
                    job[key] = value
        job.setdefault("history", []).append(_event(state, detail))
        saved = _save_job(root, job)
    if state == "failed":
        import media_support
        media_support.log_job_failure(root, saved)
    return saved


def assign_helper(root, job_ids, ticket_id):
    """Mark jobs as handled by a helper ticket; stopped jobs wait as 'assisted'."""
    result = []
    for job_id in job_ids:
        with _state_lock(root):
            job = load_job(root, job_id)
            if job.get("state") == "completed":
                result.append({"job_id": job_id, "state": "completed", "note": "already completed"})
                continue
            job["assisted_by"] = ticket_id
            if job.get("state") in {"failed", "needs_user_auth", "rate_limited"}:
                job["state"] = "assisted"
            job.setdefault("history", []).append(_event(job["state"], f"Handed to TEAMYRA helper ticket {ticket_id}"))
            _save_job(root, job)
            result.append({"job_id": job_id, "state": job["state"]})
    return result


def release_helper(root, job_ids, ticket_id, reason):
    """A closed ticket returns its undelivered jobs to ordinary failed state."""
    for job_id in job_ids:
        with _state_lock(root):
            try:
                job = load_job(root, job_id)
            except ValueError:
                continue
            if job.get("assisted_by") != ticket_id or job.get("state") == "completed":
                continue
            job["assisted_by"] = None
            if job.get("state") == "assisted":
                job["state"] = "failed"
                job["error"] = str(reason)[:2000]
            job.setdefault("history", []).append(_event(job["state"], str(reason)[:1000]))
            _save_job(root, job)


def fulfill_job(root, job_id, asset_id, ticket_id):
    """Complete a reporter's job with an asset a helper produced for it."""
    asset = get_asset(root, asset_id)
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("state") == "completed" and job.get("asset_id") and job.get("asset_id") != asset["asset_id"]:
            raise ValueError(f"{job_id} already completed with {job['asset_id']}")
        if asset.get("type") != job["request"].get("type"):
            raise ValueError("delivered asset type does not match the job")
        job["state"] = "completed"
        job["asset_id"] = asset["asset_id"]
        job["error"] = None
        job["reconcile_required"] = False
        job["fulfilled_by"] = {"ticket_id": ticket_id, "asset_id": asset["asset_id"],
                               "job_id": asset.get("job_id"), "at": time.time()}
        job.setdefault("history", []).append(_event(
            "completed", f"Delivered by TEAMYRA helper ticket {ticket_id}: {asset['asset_id']}"))
        return _save_job(root, job)


def append_job_metadata(root, job_id, patch):
    if not isinstance(patch, dict):
        raise ValueError("patch must be an object")
    with _state_lock(root):
        job = load_job(root, job_id)
        allowed = {
            "provider", "provider_surface", "provider_submission", "planned_output",
            "retry_after", "capabilities", "reconcile_required", "download",
            "processing", "result_metadata", "failure", "submission_phase", "recovery",
        }
        for key, value in patch.items():
            if key in allowed:
                job[key] = value
        return _save_job(root, job)


_BATCH_ACTIVE_STATES = {"preparing", "submitting", "generating", "downloading", "extracting_audio", "organizing"}
# A claim whose worker never got the answer (its core call timed out) leaves the
# job in "preparing" with nobody working on it; a worker leaves that state
# within seconds, so after this long it is claimable again.
ORPHANED_CLAIM_SECONDS = 300


def claim_next_job(root, surface, worker, lane=0, lanes=1, refs_key=None, profile_id=None, main=None, resume_only=False):
    """Claim the next job for one Flow tab (lane) of one Google account (profile).

    Every tab of every signed-in account claims from one queue. A batch's
    max_parallel caps its running jobs per account (each account has its own
    Flow concurrency and credits). A job already submitted is resumed only by
    the account and tab whose project holds it. Single jobs run in the main
    account's first tab and edits in the account that made their source; extra
    tabs and accounts take batch work. A tab prefers the batch's jobs that use
    the reference images it has attached already (swapping them is slow).
    resume_only: the account may not take new work (disabled, out of credits,
    paused) but still finishes what it already submitted; no Generate click.
    """
    profile = _profile_id(profile_id)
    if main is None:
        main = profile == DEFAULT_PROFILE
    surface = str(surface or "").strip().lower()
    if surface not in {"visual", "music", "vids", "gemini", "suno"}:
        raise ValueError("surface must be visual, music, vids, gemini or suno")
    try:
        lane = max(0, int(lane or 0))
        lanes = max(1, int(lanes or 1))
    except (TypeError, ValueError):
        lane, lanes = 0, 1
    # Bring the job index up to date before taking the state lock, so the scan
    # inside it finds (almost) nothing to re-read or rewrite.
    _job_summaries(root)
    with _state_lock(root):
        candidates = []
        active = {}
        now = time.time()
        jobs = []
        cooling = None
        for job in _job_summaries(root):
            orphaned = (job.get("state") == "preparing" and not job.get("possible_submission")
                        and now - float(job.get("claimed_at") or 0) > ORPHANED_CLAIM_SECONDS)
            if orphaned:
                job = {**job, "state": "queued", "orphaned": True}
            jobs.append(job)
            if job.get("batch_id") and job.get("state") in _BATCH_ACTIVE_STATES:
                key = (job["batch_id"], _handler(job)[0] or DEFAULT_PROFILE)
                active[key] = active.get(key, 0) + 1
        for job in jobs:
            state = job.get("state")
            if state == "queued":
                eligible = float(job.get("retry_after") or 0) <= now
            elif state == "rate_limited":
                submitted = bool((job.get("provider_submission") or {}).get("submitted_at"))
                retry_after = float(job.get("retry_after") or 0)
                eligible = not submitted and retry_after > 0 and retry_after <= now
            elif state == "waiting_for_browser":
                submitted = bool((job.get("provider_submission") or {}).get("submitted_at"))
                eligible = job.get("reconcile_required") is True and submitted and float(job.get("retry_after") or 0) <= now
            else:
                eligible = False
            if not eligible:
                continue
            if job.get("cancel_requested"):
                continue
            if job.get("request", {}).get("surface") != surface:
                continue
            submitted = bool((job.get("provider_submission") or {}).get("submitted_at"))
            if resume_only and not submitted:
                continue
            # The caller chose the accounts this job may run in.
            wanted = (job.get("request") or {}).get("accounts")
            if not submitted and wanted and profile not in wanted:
                continue
            if surface == "suno" and not submitted:
                # A Suno account resting after a credit/download/rate limit takes
                # no new work of that kind; a download only runs in its own
                # account (accounts=[owner] above), a generation in any.
                action = (job.get("request") or {}).get("suno_action") or "generate"
                if cooling is None:
                    cooling = _cooling_scopes(root, "suno", profile, now)
                if "all" in cooling or action in cooling:
                    continue
                if job.get("batch_id"):
                    limit = (job.get("request") or {}).get("max_parallel")
                    if limit and active.get((job["batch_id"], profile), 0) >= int(limit):
                        continue
                candidates.append(job)
                continue
            if surface == "gemini" and not submitted:
                # An account resting after a Gemini usage limit takes no new
                # Gemini work (of that tool); other accounts take it instead.
                tool = (job.get("request") or {}).get("gemini_tool") or "none"
                if cooling is None:
                    cooling = _cooling_scopes(root, "gemini", profile, now)
                if "all" in cooling or tool in cooling:
                    continue
                # Gemini chats belong to no project: any tab of any account may
                # take a single job too, so one resting account never strands it.
                if job.get("batch_id"):
                    limit = (job.get("request") or {}).get("max_parallel")
                    if limit and active.get((job["batch_id"], profile), 0) >= int(limit):
                        continue
                candidates.append(job)
                continue
            if submitted:
                # Only the submitting account can see, match and download it.
                if _job_profile(job) != profile:
                    continue
                owner = _job_lane(job)
                if owner != lane and owner < lanes:
                    continue
            elif job.get("operation"):
                # An edit needs its source result, which lives in one account.
                if lane > 0 or _profile_id(job.get("source_profile_id")) != profile:
                    continue
            elif not job.get("batch_id"):
                # A single job stays in the folder's main Flow project (of the
                # main account, or of the first account the caller chose).
                if lane > 0 or (not main and not wanted):
                    continue
            else:
                limit = (job.get("request") or {}).get("max_parallel")
                if limit and active.get((job["batch_id"], profile), 0) >= int(limit):
                    continue
            candidates.append(job)
        if not candidates:
            return None
        candidates.sort(key=lambda item: float(item.get("created_at") or 0))
        resumable = [item for item in candidates if (item.get("provider_submission") or {}).get("submitted_at")]
        chosen = resumable[0] if resumable else candidates[0]
        if not resumable and refs_key:
            same_batch = [item for item in candidates if item.get("batch_id") and item.get("batch_id") == chosen.get("batch_id")]
            chosen = next((item for item in same_batch if _refs_key(item) == refs_key), chosen)
        # The index is advisory: claim only if the job file still says what it said.
        job = _read_json(_job_path(root, chosen["job_id"]), None)
        expected = "preparing" if chosen.get("orphaned") else chosen.get("state")
        if not isinstance(job, dict) or job.get("state") != expected or job.get("cancel_requested"):
            return None
        if chosen.get("orphaned"):
            job.setdefault("history", []).append(_event(
                "queued", f"Claim by {job.get('claimed_by')} was never picked up; returned to the queue"))
        job["state"] = "preparing"
        job["claimed_by"] = str(worker or surface)[:120]
        job["claimed_at"] = time.time()
        job["claimed_profile"] = profile
        job["claimed_lane"] = lane
        job["attempt"] = int(job.get("attempt") or 0) + 1
        job.setdefault("history", []).append(_event("preparing", f"Claimed by {job['claimed_by']}"))
        _save_job(root, job)
        return {**job, "refs_key": _refs_key(job)}


def cancel_job(root, job_id):
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("state") in TERMINAL_STATES:
            return public_job(job)
        job["cancel_requested"] = True
        if job.get("state") in {"queued", "preparing", "waiting_for_browser", "rate_limited", "needs_user_auth", "assisted"}:
            job["state"] = "cancelled"
            job.setdefault("history", []).append(_event("cancelled", "Cancellation requested before provider execution"))
        else:
            job.setdefault("history", []).append(_event(job.get("state"), "Cancellation requested"))
        _save_job(root, job)
        return public_job(job)


def cancel_batch(root, batch_id):
    status = batch_status(root, batch_id)
    cancelled = []
    for item in status["jobs"]:
        if item["status"] in TERMINAL_STATES:
            continue
        cancel_job(root, item["job_id"])
        cancelled.append(item["job_id"])
    return {"batch_id": status["batch_id"], "cancel_requested": cancelled, "count": len(cancelled)}


def _next_destination_index(folder):
    highest = 0
    try:
        for item in Path(folder).iterdir():
            match = re.match(r"^(\d{3,6})_", item.name)
            if match:
                highest = max(highest, int(match.group(1)))
    except OSError:
        pass
    return highest + 1


def _reserved_outputs(root, folder, exclude=None):
    """Planned output paths (lowercased) -> index for unfinished jobs in folder."""
    folder_norm = str(Path(folder).resolve()).lower()
    reserved = {}
    for path in _jobs_dir(root).glob("media-*.json"):
        job = _read_json(path, None)
        if not isinstance(job, dict) or job.get("job_id") == exclude:
            continue
        # Failed jobs can be recovered onto their reserved path; completed files exist.
        if job.get("state") in {"completed", "cancelled"}:
            continue
        planned = (job.get("planned_output") or {}).get("path")
        if not planned:
            continue
        planned_path = Path(planned)
        if str(planned_path.parent.resolve()).lower() != folder_norm:
            continue
        match = re.match(r"^(\d{3,6})_", planned_path.name)
        reserved[str(planned_path).lower()] = int(match.group(1)) if match else 0
    return reserved


def prepare_output(root, job_id):
    with _state_lock(root):
        job = load_job(root, job_id)
        if job.get("planned_output"):
            return dict(job["planned_output"])
        request = job["request"]
        folders = ensure_project_folders(root, request["project_path"])["folders"]
        media_type = request["type"]
        ext = "." + _normalize_format(media_type, request.get("format"))
        folder = Path(folders[ASSET_FOLDER[media_type]])
        # Concurrent jobs reserve paths before any file exists; include their
        # reservations so bulk outputs never share an index or a destination.
        reserved = _reserved_outputs(root, folder, exclude=job_id)
        index = max(_next_destination_index(folder), max(reserved.values(), default=0) + 1)
        slug = _prompt_slug(request.get("prompt"), media_type)
        name = f"{index:03d}_{slug}{ext}"
        destination = folder / name
        while destination.exists() or str(destination).lower() in reserved:
            index += 1
            name = f"{index:03d}_{slug}{ext}"
            destination = folder / name
        planned = {
            "path": str(destination),
            "filename": destination.name,
            "format": ext.lstrip("."),
            "staging_dir": str(_staging_root(root) / job_id),
        }
        if media_type == "sound_effect":
            staging = Path(planned["staging_dir"])
            staging.mkdir(parents=True, exist_ok=True)
            planned["temporary_video_path"] = str(staging / "source.mp4")
        job["planned_output"] = planned
        job.setdefault("history", []).append(_event(job.get("state"), "Output path reserved"))
        _save_job(root, job)
        return dict(planned)


def _allocate_asset_id(data, media_type):
    prefix = ASSET_PREFIX[media_type]
    counters = data.setdefault("counters", {})
    current = int(counters.get(prefix) or 0) + 1
    asset_id = f"TYR-{prefix}-{current:06d}"
    while asset_id in data.setdefault("assets", {}):
        current += 1
        asset_id = f"TYR-{prefix}-{current:06d}"
    counters[prefix] = current
    return asset_id


def register_asset(
    root,
    job_id,
    local_path,
    *,
    provider="google-flow",
    provider_asset_id=None,
    provider_project_id=None,
    provider_url=None,
    generation_settings=None,
    metadata=None,
):
    local = Path(local_path).resolve()
    job = load_job(root, job_id)
    project = Path(job["request"]["project_path"]).resolve()
    generated = (project / "Generated Assets").resolve()
    if not _is_relative_to(local, generated):
        raise PermissionError("completed media must be inside the project Generated Assets folder")
    if not local.exists() or not local.is_file() or local.stat().st_size <= 0:
        raise ValueError("completed media file is missing or empty")

    with _state_lock(root):
        # Re-read inside the lock to avoid duplicate IDs on concurrent completion.
        job = load_job(root, job_id)
        if job.get("asset_id"):
            return get_asset(root, job["asset_id"])
        if job.get("cancel_requested") or job.get("state") == "cancelled":
            raise ValueError("cancelled media job cannot register an asset")
        registry = _load_assets(root)
        asset_id = _allocate_asset_id(registry, job["request"]["type"])
        now = time.time()
        asset = {
            "asset_id": asset_id,
            "type": job["request"]["type"],
            "provider": str(provider or job.get("provider_surface") or "google-flow"),
            "prompt": job["request"].get("prompt"),
            "project_path": str(project),
            "local_path": str(local),
            "provider_asset_id": provider_asset_id,
            "provider_project_id": provider_project_id,
            "provider_url": provider_url,
            "parent_asset_ids": list(job.get("parent_asset_ids") or []),
            "created_at": now,
            "generation_settings": generation_settings if isinstance(generation_settings, dict) else job["request"].get("generation_settings") or {},
            "status": "completed",
            "job_id": job_id,
            "metadata": metadata if isinstance(metadata, dict) else {},
        }
        registry["assets"][asset_id] = asset
        import media_suno
        media_suno.link_final(registry, job, asset_id)
        _save_assets(root, registry)
        job["asset_id"] = asset_id
        job["state"] = "completed"
        job["error"] = None
        job["reconcile_required"] = False
        job.setdefault("history", []).append(_event("completed", f"Registered {asset_id}"))
        _save_job(root, job)
        return asset


def cleanup_staging(root, job_id):
    target = _staging_root(root) / str(job_id)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    return {"ok": not target.exists(), "path": str(target)}


def connection_status(root):
    data = _read_json(_connection_file(root), {})
    if not isinstance(data, dict):
        data = {}
    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    return {
        "profiles": {str(key): dict(value) for key, value in profiles.items() if isinstance(value, dict)},
        "provider": "google-media",
        "connected": data.get("connected") is True,
        "needs_user_auth": data.get("needs_user_auth") is True,
        "challenged": data.get("challenged") is True,
        "flow_ready": data.get("flow_ready") is True,
        "music_ready": data.get("music_ready") is True,
        "music_signed_in": data.get("music_signed_in") is True,
        "capabilities": data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {},
        "detail": str(data.get("detail") or "Google Media browser session has not reported status yet"),
        "updated_at": data.get("updated_at"),
    }


def write_connection_status(root, patch, profile_id=None):
    """Record a Google Media connection observation.

    With profile_id it is one account's state (kept under profiles); the top
    level then says whether any account can work, so one signed-out account
    does not report Flow as disconnected while others run."""
    current = _read_json(_connection_file(root), {})
    if not isinstance(current, dict):
        current = {}
    allowed = {
        "connected", "needs_user_auth", "challenged", "flow_ready", "music_ready", "music_signed_in",
        "capabilities", "detail", "flow_url", "music_url",
    }
    if profile_id:
        profiles = current.get("profiles") if isinstance(current.get("profiles"), dict) else {}
        record = dict(profiles.get(_profile_id(profile_id)) or {})
        for key, value in (patch or {}).items():
            if key in allowed and key != "capabilities":
                record[key] = value
        record["updated_at"] = time.time()
        profiles[_profile_id(profile_id)] = record
        current["profiles"] = profiles
        working = [item for item in profiles.values() if item.get("connected") is True and item.get("challenged") is not True]
        patch = {**{key: value for key, value in (patch or {}).items() if key == "capabilities"},
                 "connected": bool(working), "needs_user_auth": not working,
                 "challenged": any(item.get("challenged") is True for item in profiles.values()),
                 "flow_ready": any(item.get("flow_ready") is True for item in working),
                 "music_signed_in": any(item.get("music_signed_in") is True for item in profiles.values()),
                 "music_ready": any(item.get("music_ready") is True for item in profiles.values()),
                 "detail": f"{len(working)} Google Media account(s) connected" if working else record.get("detail")}
    for key, value in (patch or {}).items():
        if key in allowed:
            current[key] = value
    current["provider"] = "google-media"
    current["updated_at"] = time.time()
    _atomic_write(_connection_file(root), current)
    return connection_status(root)


def recover_incomplete_jobs(root, *, worker_alive=False):
    """Requeue (or mark for reconciliation) jobs a dead desktop left mid-flight.

    worker_alive: a desktop is running and owns its in-progress jobs; nothing is
    touched (a core/MCP restart used to requeue jobs the live worker was
    submitting, inviting a second claim and a second paid Generate).
    """
    report = {"requeued": [], "reconcile_required": [], "cancelled": [], "unchanged": [], "errors": [],
              "skipped_live_worker": bool(worker_alive)}
    for path in _jobs_dir(root).glob("media-*.json"):
        try:
            # Most jobs are long finished and nothing changes for them: decide
            # that without the state lock. Taking it for each of thousands of
            # jobs, while desktop tabs keep claiming work, made a core start
            # take 16 s, longer than the wake gateway waits for it.
            job = _read_json(path, None)
            if not _may_recover(job, worker_alive):
                if isinstance(job, dict):
                    report["unchanged"].append(job.get("job_id") or path.stem)
                continue
            with _state_lock(root):
                _recover_one(root, path, report, worker_alive=worker_alive)
        except Exception as exc:
            report["errors"].append({"path": str(path), "error": str(exc)[:1000]})
    return report


def _may_recover(job, worker_alive):
    """Could _recover_one change this job? (It re-reads it under the lock.)"""
    if not isinstance(job, dict):
        return False
    state = job.get("state")
    stale_cancel = state in {"queued", "waiting_for_browser"} or (not worker_alive and state not in TERMINAL_STATES)
    if job.get("cancel_requested") and stale_cancel:
        return True
    return not worker_alive and state in RUNTIME_IN_PROGRESS


def _recover_one(root, path, report, *, worker_alive=False):
    job = _read_json(path, None)
    if not isinstance(job, dict):
        return
    state = job.get("state")
    # A live worker never holds a cancelled job that is queued or waiting.
    stale_cancel = state in {"queued", "waiting_for_browser"} or (not worker_alive and state not in TERMINAL_STATES)
    if job.get("cancel_requested") and stale_cancel:
        # A job cancelled while it ran ends here: no worker claims it again, so
        # requeueing it would leave it waiting forever.
        job["state"] = "cancelled"
        job["claimed_by"] = None
        job["reconcile_required"] = False
        job.setdefault("history", []).append(_event("cancelled", "Cancellation requested before the restart"))
        report["cancelled"].append(job["job_id"])
        _save_job(root, job)
        return
    if worker_alive or state not in RUNTIME_IN_PROGRESS:
        report["unchanged"].append(job.get("job_id") or path.stem)
        return
    submitted = bool((job.get("provider_submission") or {}).get("submitted_at"))
    possible_submission = _possible_submission(job)
    if state in {"preparing", "waiting_for_browser", "submitting"} and not possible_submission:
        job["state"] = "queued"
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["reconcile_required"] = False
        job.setdefault("history", []).append(_event("queued", "Recovered safely before provider submission"))
        report["requeued"].append(job["job_id"])
    else:
        # Never blindly resubmit once submission may have occurred.
        job["state"] = "waiting_for_browser"
        job["reconcile_required"] = True
        job.setdefault("history", []).append(_event(
            "waiting_for_browser",
            "Restart recovery requires provider reconciliation before any resubmission",
        ))
        report["reconcile_required"].append(job["job_id"])
    _save_job(root, job)


def mark_reconciled(root, job_id, *, provider_submission=None, resume_state="generating"):
    if resume_state not in {"generating", "downloading", "processing", "queued", "failed"}:
        raise ValueError("invalid reconciliation state")
    extra = {
        "reconcile_required": False,
        "provider_submission": provider_submission or load_job(root, job_id).get("provider_submission") or {},
    }
    return update_job_state(root, job_id, resume_state, "Provider state reconciled after restart", extra)



def resume_auth_jobs(root):
    """Requeue only auth-blocked jobs that were never submitted to a provider."""
    resumed = []
    preserved = []
    with _state_lock(root):
        for path in _jobs_dir(root).glob("media-*.json"):
            job = _read_json(path, None)
            if not isinstance(job, dict) or job.get("state") != "needs_user_auth":
                continue
            submitted = bool((job.get("provider_submission") or {}).get("submitted_at"))
            possible_submission = _possible_submission(job)
            if possible_submission:
                job["state"] = "waiting_for_browser"
                job["reconcile_required"] = True
                job.setdefault("history", []).append(_event("waiting_for_browser", "Authentication restored; provider reconciliation required"))
                _save_job(root, job)
                preserved.append(job["job_id"])
            else:
                job["state"] = "queued"
                job["claimed_by"] = None
                job["claimed_at"] = None
                job["reconcile_required"] = False
                job.setdefault("history", []).append(_event("queued", "Authentication restored; safe to retry before submission"))
                _save_job(root, job)
                resumed.append(job["job_id"])
    return {"resumed": resumed, "reconcile_required": preserved}


def resume_download_job(root, job_id, helper_ticket=None):
    """Retry reconciliation/download of an identified submission, never generation."""
    with _state_lock(root):
        job = load_job(root, job_id)
        submission = job.get("provider_submission") or {}
        if _helper_view(job, helper_ticket).get("state") not in {"failed", "needs_user_auth", "rate_limited"}:
            raise ValueError("only a stopped submitted job can resume its download")
        if not submission.get("submitted_at") or not submission.get("provider_url"):
            raise ValueError("provider submission identity is required; generation will not be retried")
        job["state"] = "waiting_for_browser"
        job["claimed_by"] = None
        job["claimed_at"] = None
        job["reconcile_required"] = True
        job["error"] = None
        job.setdefault("history", []).append(_event("waiting_for_browser", "Resume submitted result for reconciliation and download only"))
        _save_job(root, job)
        return public_job(job)

def summary(root):
    jobs = job_status(root, None, 200)["jobs"]
    counts = {}
    for job in jobs:
        counts[job.get("status") or "unknown"] = counts.get(job.get("status") or "unknown", 0) + 1
    return {
        "jobs": counts,
        "assets": len(_load_assets(root)["assets"]),
        "connection": connection_status(root),
    }
