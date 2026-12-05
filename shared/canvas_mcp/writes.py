"""Write operations, gated by a confirmation the AI cannot answer.

Every write runs: verify against Canvas -> show a native Yes/No dialog on this
computer (Windows, macOS or Linux; default button: No, auto-declines after a timeout) -> perform -> re-read
from Canvas to verify. The dialog is raised by this server process, so the model
cannot click it or skip it; a declined or timed-out dialog aborts the action.
"""
from __future__ import annotations

import asyncio
import html
import mimetypes
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .client import Canvas, CanvasError

CONFIRM_TIMEOUT_S = 90


class Refused(Exception):
    """A safety check failed or the user declined; nothing was changed."""


# ---------------- confirmation gate ----------------
def _messagebox(text: str, title: str) -> int:
    import ctypes

    MB_YESNO, MB_ICONWARNING, MB_DEFBUTTON2 = 0x4, 0x30, 0x100
    MB_SETFOREGROUND, MB_TOPMOST = 0x10000, 0x40000
    fn = ctypes.windll.user32.MessageBoxTimeoutW
    fn.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
    return fn(None, text, title,
              MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST, 0, CONFIRM_TIMEOUT_S * 1000)


_MAC_SCRIPT = ['-e', 'on run argv', '-e',
               'display dialog (item 1 of argv) with title (item 2 of argv) buttons {"No", "Yes"} default button "No" '
               f'cancel button "No" with icon caution giving up after {CONFIRM_TIMEOUT_S}', '-e', 'end run']


def _ask(text: str, title: str) -> str:
    """Native Yes/No dialog. Returns 'yes', 'no', 'timeout' or 'unavailable'."""
    if sys.platform == "win32":
        r = _messagebox(text, title)
        return "yes" if r == 6 else "timeout" if r == 32000 else "no"
    if sys.platform == "darwin":
        p = subprocess.run(["osascript", *_MAC_SCRIPT, text, title], capture_output=True, text=True)
        out = p.stdout or ""
        return "timeout" if "gave up:true" in out else "yes" if "button returned:Yes" in out else "no"
    if shutil.which("zenity"):
        p = subprocess.run(["zenity", "--question", "--no-markup", "--default-cancel", "--width=600",
                            f"--timeout={CONFIRM_TIMEOUT_S}", f"--title={title}", f"--text={text}"])
        return {0: "yes", 5: "timeout"}.get(p.returncode, "no")
    if shutil.which("kdialog"):
        p = subprocess.run(["kdialog", "--title", title, "--warningyesno", text], timeout=CONFIRM_TIMEOUT_S + 5)
        return "yes" if p.returncode == 0 else "no"
    return "unavailable"


async def confirm(title: str, lines: list[str]) -> None:
    """Block until the human clicks Yes in a dialog on this computer. Raises Refused otherwise."""
    text = "\n".join(lines) + (
        f"\n\nClick YES to do this now, NO to cancel.\n(Auto-cancels after {CONFIRM_TIMEOUT_S} s.)")
    mode = os.environ.get("CANVAS_MCP_CONFIRM", "dialog")
    if mode == "deny":  # test mode: always declines, never performs writes
        raise Refused("Declined (CANVAS_MCP_CONFIRM=deny test mode). Nothing was changed.\n\n" + text)
    try:
        res = await asyncio.to_thread(_ask, text, f"Canvas: {title}")
    except (OSError, subprocess.SubprocessError) as e:
        res, text = "unavailable", str(e)
    if res == "yes":
        return
    if res == "unavailable":
        raise Refused("No confirmation dialog is available on this computer (on Linux install zenity), so nothing "
                      "was changed.")
    reason = "timed out" if res == "timeout" else "declined by user"
    raise Refused(f"Not performed: confirmation {reason}. Nothing was changed.")


def _clip(s: str, n: int = 900) -> str:
    s = s or ""
    return s if len(s) <= n else s[:n] + f"... [+{len(s) - n} more chars]"


def _fmt_time(iso: str | None) -> str:
    if not iso:
        return "none"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%a %b %d %Y, %I:%M %p %Z")
    except ValueError:
        return iso


def _past(iso: str | None) -> bool:
    if not iso:
        return False
    return datetime.fromisoformat(iso.replace("Z", "+00:00")) < datetime.now(timezone.utc)


def _text_to_html(text: str) -> str:
    if "<" in text and ">" in text and any(t in text.lower() for t in ("<p", "<br", "<div", "<ul", "<a ")):
        return text  # already HTML
    paras = [p for p in text.replace("\r\n", "\n").split("\n\n")]
    return "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in paras)


# ---------------- file upload (Canvas 3-step flow) ----------------
async def _upload(c: Canvas, endpoint: str, path: Path, extra: dict | None = None) -> dict:
    data = path.read_bytes()
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    step1 = await c.post(endpoint, data={"name": path.name, "size": str(len(data)), "content_type": ctype,
                                         "on_duplicate": "rename", **(extra or {})})
    async with httpx.AsyncClient(timeout=300) as plain:  # upload_url must NOT receive the Canvas token
        r = await plain.post(step1["upload_url"], data=step1.get("upload_params") or {},
                             files={"file": (path.name, data, ctype)}, follow_redirects=False)
    if r.is_redirect:
        r2 = await c.request("GET", r.headers["location"])
        return r2.json()
    if r.status_code >= 400:
        raise CanvasError(r.status_code, f"upload failed: {r.text[:300]}")
    j = r.json()
    if "id" not in j and j.get("location"):
        j = (await c.request("GET", j["location"])).json()
    return j


def _check_paths(paths: list[str]) -> list[Path]:
    out = []
    for p in paths:
        pp = Path(os.path.expandvars(os.path.expanduser(p))).resolve()
        if not pp.is_file():
            raise Refused(f"Local file not found: {pp}")
        if pp.stat().st_size == 0:
            raise Refused(f"Local file is empty: {pp}")
        out.append(pp)
    return out


# ---------------- operations ----------------
async def upload_file(c: Canvas, local_path: str, folder_path: str = "", group_id: str | None = None) -> dict:
    (p,) = _check_paths([local_path])
    if group_id:
        grp = await c.get(f"/groups/{group_id}")
        dest, endpoint = f"Group files of '{grp.get('name')}'", f"/groups/{group_id}/files"
    else:
        dest, endpoint = "My personal Canvas files", "/users/self/files"
    await confirm("Upload file", [
        "UPLOAD FILE TO CANVAS", "",
        f"File: {p.name}  ({p.stat().st_size / 1e6:.2f} MB)", f"From: {p.parent}",
        f"To: {dest}", f"Folder: {folder_path or '(root)'}",
    ])
    f = await _upload(c, endpoint, p, {"parent_folder_path": folder_path} if folder_path else None)
    check = await c.get(f"/files/{f['id']}")
    return {"result": "uploaded and verified", "file_id": check["id"], "name": check.get("display_name"),
            "size": check.get("size"), "folder_id": check.get("folder_id"), "url": check.get("url")}


async def _assignment_state(c: Canvas, course_id: str, assignment_id: str) -> tuple[dict, dict, dict]:
    course = await c.get(f"/courses/{course_id}")
    a = await c.get(f"/courses/{course_id}/assignments/{assignment_id}")
    sub = await c.get(f"/courses/{course_id}/assignments/{assignment_id}/submissions/self",
                      {"include": ["submission_history", "submission_comments"]})
    return course, a, sub


async def submit_assignment(c: Canvas, course_id: str, assignment_id: str, submission_type: str,
                            file_paths: list[str] | None, text_body: str | None, url: str | None,
                            comment: str | None, allow_resubmit: bool) -> dict:
    course, a, sub = await _assignment_state(c, course_id, assignment_id)
    types = a.get("submission_types") or []
    problems: list[str] = []

    if submission_type not in ("online_upload", "online_text_entry", "online_url"):
        raise Refused("submission_type must be online_upload, online_text_entry or online_url.")
    if set(types) & {"online_quiz"} or a.get("is_quiz_assignment") or a.get("quiz_id"):
        raise Refused("This is a quiz/exam. Automated quiz or exam submission is not supported.")
    if submission_type not in types:
        raise Refused(f"This assignment does not accept '{submission_type}'. It accepts: {types or 'nothing online'}.")
    if a.get("locked_for_user"):
        raise Refused(f"Assignment is locked for you: {a.get('lock_explanation') or 'locked'}")
    if a.get("unlock_at") and not _past(a["unlock_at"]):
        raise Refused(f"Assignment not open until {_fmt_time(a['unlock_at'])}.")
    if a.get("lock_at") and _past(a["lock_at"]):
        raise Refused(f"Assignment closed at {_fmt_time(a['lock_at'])}.")

    attempt = sub.get("attempt") or 0
    already = bool(sub.get("submitted_at")) and sub.get("workflow_state") != "unsubmitted"
    allowed = a.get("allowed_attempts")
    if allowed not in (None, -1) and attempt >= allowed:
        raise Refused(f"No attempts left ({attempt}/{allowed} used).")
    if already and not allow_resubmit:
        raise Refused(
            f"You already submitted this (attempt {attempt}, {_fmt_time(sub.get('submitted_at'))}, "
            f"state '{sub.get('workflow_state')}'). A new submission would become attempt {attempt + 1}. "
            "Ask the user; only if they want to resubmit, call again with allow_resubmit=true.")

    files: list[Path] = []
    content_lines: list[str] = []
    if submission_type == "online_upload":
        if not file_paths:
            raise Refused("online_upload needs file_paths.")
        files = _check_paths(file_paths)
        exts = [e.lower().lstrip(".") for e in (a.get("allowed_extensions") or [])]
        for f in files:
            if exts and f.suffix.lower().lstrip(".") not in exts:
                raise Refused(f"{f.name}: extension not allowed. Allowed: {exts}")
            content_lines.append(f"  - {f.name}  ({f.stat().st_size / 1e6:.2f} MB)  [{f.parent}]")
    elif submission_type == "online_text_entry":
        if not (text_body or "").strip():
            raise Refused("online_text_entry needs text_body.")
        content_lines.append(f"  Text ({len(text_body)} chars):\n{_clip(text_body, 700)}")
    else:
        if not url or not url.startswith(("http://", "https://")):
            raise Refused("online_url needs a full http(s) url.")
        content_lines.append(f"  URL: {url}")

    due = a.get("due_at")
    late = _past(due)
    if late:
        problems.append("WARNING: the deadline has passed. This will be marked LATE.")
    if already:
        problems.append(f"WARNING: RESUBMISSION. You already submitted (attempt {attempt}, "
                        f"{_fmt_time(sub.get('submitted_at'))}). This creates attempt {attempt + 1}; "
                        "graders usually see the newest attempt.")

    await confirm("Submit assignment", [
        "SUBMIT ASSIGNMENT ON YOUR BEHALF", "",
        f"Course: {course.get('name')} ({course.get('course_code')})",
        f"Assignment: {a.get('name')}",
        f"Due: {_fmt_time(due)}   Closes: {_fmt_time(a.get('lock_at'))}",
        f"Points: {a.get('points_possible')}   Accepts: {', '.join(types)}"
        + (f"   Extensions: {', '.join(a.get('allowed_extensions') or [])}" if a.get("allowed_extensions") else ""),
        f"Attempts: {attempt} used / {'unlimited' if allowed in (None, -1) else allowed}",
        f"Current status: {sub.get('workflow_state')}" + (f", submitted {_fmt_time(sub.get('submitted_at'))}" if already else ""),
        "", f"Submitting ({submission_type}):", *content_lines,
        *( [f"Comment: {_clip(comment, 300)}"] if comment else [] ),
        *( [""] + problems if problems else [] ),
    ])

    payload: list[tuple[str, str]] = [("submission[submission_type]", submission_type)]
    if submission_type == "online_upload":
        for f in files:
            up = await _upload(c, f"/courses/{course_id}/assignments/{assignment_id}/submissions/self/files", f)
            payload.append(("submission[file_ids][]", str(up["id"])))
    elif submission_type == "online_text_entry":
        payload.append(("submission[body]", _text_to_html(text_body or "")))
    else:
        payload.append(("submission[url]", url or ""))
    if comment:
        payload.append(("comment[text_comment]", comment))
    await c.post(f"/courses/{course_id}/assignments/{assignment_id}/submissions", data=payload)

    _, _, after = await _assignment_state(c, course_id, assignment_id)
    ok = (after.get("attempt") or 0) > attempt and after.get("submitted_at")
    return {
        "result": "SUBMITTED and verified in Canvas" if ok else "Submission sent but verification did not show a new attempt; check Canvas",
        "course": course.get("name"), "assignment": a.get("name"), "attempt": after.get("attempt"),
        "submitted_at": after.get("submitted_at"), "late": after.get("late"), "workflow_state": after.get("workflow_state"),
        "attachments": [x.get("display_name") for x in after.get("attachments") or []],
        "url": after.get("preview_url") or a.get("html_url"),
    }


async def send_message(c: Canvas, recipients: list[str], subject: str, body: str, course_id: str | None,
                       group_conversation: bool, names: dict[str, str]) -> dict:
    if not recipients or not body.strip():
        raise Refused("recipients and body are required.")
    shown = []
    for r in recipients:
        r = str(r)
        label = names.get(r)
        if not label and not r.isdigit():
            label = f"GROUP/CONTEXT '{r}' (may reach many people)"
        shown.append(f"  - {label or 'user id ' + r + ' (name not verified)'}  [{r}]")
    ctx = None
    if course_id:
        course = await c.get(f"/courses/{course_id}")
        ctx = f"Course: {course.get('name')}"
    await confirm("Send message", [
        "SEND CANVAS MESSAGE (INBOX) AS YOU", "",
        f"To ({len(recipients)}):", *shown, *( [ctx] if ctx else [] ),
        f"Mode: {'one group conversation' if group_conversation else 'separate private message to each'}",
        f"Subject: {subject}", "", "Message:", _clip(body, 900),
    ])
    data: list[tuple[str, str]] = [("recipients[]", str(r)) for r in recipients]
    data += [("subject", subject), ("body", body), ("group_conversation", "true" if group_conversation else "false"),
             ("force_new", "true")]
    if course_id:
        data.append(("context_code", f"course_{course_id}"))
    convs = await c.post("/conversations", data=data)
    convs = convs if isinstance(convs, list) else [convs]
    verified = []
    for conv in convs:
        if conv and conv.get("id"):
            v = await c.get(f"/conversations/{conv['id']}")
            verified.append({"conversation_id": v["id"], "subject": v.get("subject"),
                             "participants": [p.get("name") for p in v.get("participants") or []],
                             "last_message": _clip(v.get("last_message") or "", 120)})
    return {"result": "SENT and verified" if verified else "Canvas accepted the request (async delivery); check Inbox",
            "conversations": verified}


async def post_discussion_reply(c: Canvas, course_id: str, topic_id: str, message: str,
                                reply_to_entry_id: str | None) -> dict:
    if not message.strip():
        raise Refused("message is empty.")
    course = await c.get(f"/courses/{course_id}")
    t = await c.get(f"/courses/{course_id}/discussion_topics/{topic_id}")
    if t.get("locked_for_user") or t.get("locked"):
        raise Refused(f"Discussion is locked: {t.get('lock_explanation') or 'locked'}")
    parent_line = "Replying to: the topic itself (new top-level entry)"
    if reply_to_entry_id:
        ents = await c.get(f"/courses/{course_id}/discussion_topics/{topic_id}/entry_list", {"ids": [reply_to_entry_id]})
        if not ents:
            raise Refused(f"Entry {reply_to_entry_id} not found in that topic.")
        e = ents[0]
        parent_line = f"Replying to {e.get('user_name') or 'entry'}: \"{_clip(_strip(e.get('message')), 200)}\""
    lines = ["POST DISCUSSION REPLY AS YOU (visible to the class)", "",
             f"Course: {course.get('name')}", f"Discussion: {t.get('title')}"
             + ("  [ANNOUNCEMENT]" if t.get("is_announcement") else ""),
             f"Due: {_fmt_time((t.get('assignment') or {}).get('due_at'))}" if t.get("assignment") else "Graded: no",
             parent_line, "", "Your post:", _clip(message, 900)]
    await confirm("Post discussion reply", lines)
    base = f"/courses/{course_id}/discussion_topics/{topic_id}/entries"
    path = f"{base}/{reply_to_entry_id}/replies" if reply_to_entry_id else base
    entry = await c.post(path, data={"message": _text_to_html(message)})
    check = await c.get(f"/courses/{course_id}/discussion_topics/{topic_id}/entry_list", {"ids": [entry["id"]]})
    return {"result": "POSTED and verified" if check else "Posted; verification lookup returned nothing",
            "entry_id": entry.get("id"), "created_at": entry.get("created_at"),
            "topic_url": t.get("html_url")}


def _strip(h: str | None) -> str:
    from .extract import html_to_text

    return html_to_text(h)
