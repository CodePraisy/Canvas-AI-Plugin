"""Canvas LMS + Gradescope MCP server (shared by the Claude and ChatGPT integrations).

Reads: anything the student account can GET through the official Canvas REST API, plus Gradescope pages.
Writes: a few specific actions, each gated by a Yes/No dialog on the user's computer (see writes.py).
Output is deliberately compact (tables, pruned JSON, excerpts) to keep token use low.
"""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import functools
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from mcp.server.mcpserver import Image, MCPServer
from mcp_types import ToolAnnotations

from . import gradescope as gsmod
from . import writes
from .client import Canvas, CanvasError
from .config import CONFIG_DIR, get_secret, load_settings
from .downloads import FILE_LINK_RE, Downloader, safe
from .extract import extract_links, extract_text, html_to_text, kind_of

logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("canvas_mcp")

MAX_CHARS = 30_000
TOOL_TIMEOUT = 100  # ChatGPT gives a tool call 120 s; answer (even partially) before that
HTML_FIELDS = {"description", "body", "message", "syllabus_body", "public_description", "comment"}
BLOCKED_GET = re.compile(r"quiz_submissions/[^/]+/questions|/quiz_submission_questions", re.I)
NOISE = {"uuid", "lti_context_id", "secure_params", "sis_course_id", "sis_user_id", "sis_import_id", "integration_id",
         "blueprint", "blueprint_restrictions", "blueprint_restrictions_by_object_type", "storage_quota_mb",
         "storage_quota_used_mb", "homeroom_course", "course_color", "friendly_name", "calendar", "time_zone",
         "template", "is_public", "is_public_to_auth_users", "public_syllabus", "public_syllabus_to_auth",
         "restrict_enrollments_to_course_dates", "grade_passback_setting", "grading_standard_id", "license",
         "locale", "root_account_id", "account_id", "enrollment_term_id", "avatar_url", "avatar_image_url",
         "thumbnail_url", "preview_url", "media_entry_id", "verifier", "anonymous_id", "grader_id", "preview_url",
         "secure_params", "lti_id", "context_module_tag_id", "anonymize_students", "graders_anonymous_to_graders",
         "grader_comments_visible_to_graders", "grader_names_visible_to_final_grader", "moderated_grading",
         "intra_group_peer_reviews", "post_manually", "anonymous_grading", "anonymous_peer_reviews",
         "automatic_peer_reviews", "peer_reviews", "final_grader_id", "grader_count", "workflow_state_ui",
         "hide_in_gradebook", "important_dates", "is_quiz_lti_assignment", "frozen_attributes", "ignore",
         "ignore_permanently", "submissions_download_url", "max_name_length", "can_duplicate",
         "only_visible_to_overrides", "visible_to_everyone", "in_closed_grading_period", "graded_submissions_exist",
         "has_submitted_submissions", "due_date_required", "has_overrides", "omit_from_final_grade_ui",
         "annotatable_attachment_id", "submission_comments_url"}
NOISE_RE = re.compile(r"^(lti_|sis_|require_lockdown|anonymous_|grader_|grade_group|peer_review|moderat)")

settings = load_settings()
_school = f" ({settings['school']})" if settings.get("school") else ""

INSTRUCTIONS = f"""\
The signed-in student's Canvas LMS{_school} and Gradescope. Fetch what you need yourself; never ask the user to
download or upload anything manually. Start with list_courses; any other Canvas read: canvas_get (path relative
to /api/v1, auto-paginated). Empty/false fields are omitted; times are the user's local time.
File contents: read_file (Canvas file id, gradescope:<course>:<assignment>, or a downloaded path). Links in
content: read_url. Save to disk: download (Canvas files/courses, Gradescope assignment PDFs and submissions).
Many classes collect work and post grades on Gradescope. get_deadlines, get_assignment, get_grades and
grade_report already include the matching Gradescope status (GS column/field). Never call work missing or
unsubmitted without checking it; if a note says Gradescope was NOT checked, say so.
To-dos: open_tasks (only unfinished work). Periodic checks: whats_new (only changes since the last check).
To do an assignment: assignment_brief, write the work, save_draft, then submit (the user still confirms).
"What's my grade": call grade_report, compute the weighted grade yourself from the syllabus policy, show the
breakdown and assumptions. Writes (submit_assignment, gradescope_submit, upload_file, send_message,
post_discussion_reply) only when the user asked: they pop up a Yes/No dialog on the user's computer. Never
resubmit unless asked. Quizzes/exams can't be done.
"""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

@contextlib.asynccontextmanager
async def _lifespan(app):
    task = asyncio.create_task(_prewarm())
    try:
        yield {}
    finally:
        task.cancel()


async def _prewarm() -> None:
    """Fetch slow-changing data in the background right after start, so the first question is fast."""
    from . import login

    login.SUPPRESS = True  # never pop a sign-in window just because the app started
    try:
        await asyncio.sleep(0.5)
        cids = await _current_course_ids()
        await asyncio.gather(*(_course_assignments(c) for c in cids), *(_gs_for_canvas_course(c) for c in cids),
                             return_exceptions=True)
    except Exception:  # noqa: BLE001  (not signed in yet, offline, ...): the real call will report it
        pass
    finally:
        login.SUPPRESS = False


mcp = MCPServer("canvas", instructions=INSTRUCTIONS, lifespan=_lifespan)
canvas = Canvas()
downloader = Downloader(canvas, Path(settings["download_dir"]))
recipient_names: dict[str, str] = {}
gs = gsmod.Gradescope()


def tool(ann: ToolAnnotations = READ, timeout: float | None = TOOL_TIMEOUT):
    """Register a tool that never raises (errors come back as text) and, for reads, answers within `timeout`."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                coro = fn(*args, **kwargs)
                return await (asyncio.wait_for(coro, timeout) if timeout else coro)
            except asyncio.TimeoutError:
                return (f"TIMEOUT: took over {timeout}s. Narrow it (one course, a search term, fewer items) "
                        "and retry; repeated calls are faster because results are cached.")
            except (CanvasError, gsmod.GSError, ValueError, OSError) as e:
                return f"ERROR: {e}"
            except Exception as e:  # noqa: BLE001
                log.exception("tool %s failed", fn.__name__)
                return f"ERROR: {type(e).__name__}: {e}"
        return mcp.tool(annotations=ann, structured_output=False)(wrapper)
    return deco


# ---------------- formatting helpers ----------------
def _prune(obj: Any, html_as_text: bool = True) -> Any:
    """Drop empty/false/noise fields, turn HTML into text (+ *_links)."""
    if isinstance(obj, list):
        return [_prune(x, html_as_text) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        if k in NOISE or NOISE_RE.match(k) or v is None or v is False or v == "" or v == [] or v == {}:
            continue
        if html_as_text and k in HTML_FIELDS and isinstance(v, str) and "<" in v:
            out[k] = html_to_text(v)
            links = extract_links(v)
            if links:
                out[k + "_links"] = links[:40]
            continue
        v = _prune(v, html_as_text)
        if v not in ({}, []):
            out[k] = v
    return out


def _clip(obj: Any, n: int = 800) -> Any:
    """Shorten long strings inside list results (fetch the single item for its full text)."""
    if isinstance(obj, list):
        return [_clip(x, n) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, (list, dict)) and len(json.dumps(v, default=str)) > 2 * n:
                out[k] = f"[{len(v)} entries omitted: fetch the item itself]"
            elif not k.endswith("_links"):
                out[k] = _clip(v, n)
        return out
    if isinstance(obj, str) and len(obj) > n:
        return obj[:n] + f"...[+{len(obj) - n} chars: fetch the item itself]"
    return obj


def _out(obj: Any, note: str = "", limit: int = MAX_CHARS) -> str:
    txt = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(txt) > limit:
        txt = txt[:limit] + f"\n[TRUNCATED {len(txt) - limit} chars: narrow the request (params, fields, max_items, " \
                            "query) for the rest]"
    return f"{note}\n{txt}" if note else txt


def _tbl(cols: list[str], rows: list[list]) -> str:
    """Compact table: header line, then one ' | '-joined line per row."""
    def cell(v):
        return "" if v is None or v is False else str(v).replace("\n", " ").replace("|", "/")
    return "\n".join([" | ".join(cols)] + [" | ".join(cell(v) for v in r) for r in rows])


def _parse_dt(v: str | None) -> datetime | None:
    if not v:
        return None
    v = v.strip().replace("Z", "+00:00")
    for cand in (v, re.sub(r"\s([+-]\d{2})(\d{2})$", r"\1:\2", v)):
        try:
            d = datetime.fromisoformat(cand)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _t(v: str | None) -> str | None:
    """ISO time -> short local time, e.g. 'Fri Dec 11 23:59' (year added when not this year)."""
    d = _parse_dt(v)
    if not d:
        return v
    d = d.astimezone()
    return d.strftime("%a %b %d %H:%M" + (" %Y" if d.year != datetime.now().year else ""))


def _num(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _shrink_image(data: bytes, filename: str) -> tuple[bytes, str]:
    import pymupdf

    try:
        doc = pymupdf.open(stream=data, filetype=Path(filename).suffix.lstrip(".") or "png")
        page = doc[0]
        w, h = page.rect.width, page.rect.height
        scale = min(1.0, 1280 / max(w, h)) if max(w, h) else 1.0
        if len(data) < 600_000 and scale >= 1.0:
            return data, Path(filename).suffix.lstrip(".").lower().replace("jpg", "jpeg") or "png"
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale))
        return pix.tobytes("png"), "png"
    except Exception:  # noqa: BLE001
        return data, "png"


TEXT_CACHE = CONFIG_DIR / "cache" / "text"


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file + rename, so Claude's and ChatGPT's server processes never see half-written files."""
    import os
    import uuid

    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


async def _file_text(meta: dict) -> tuple[str, list[bytes]]:
    """(text, images) of a Canvas file. Text is cached on disk by file id + size + modified time, so a file is
    downloaded and parsed once; files with images are re-read when their images are needed."""
    import hashlib

    key = hashlib.sha1(f"{meta.get('id')}|{meta.get('size')}|{meta.get('updated_at') or meta.get('modified_at')}"
                       .encode()).hexdigest()
    path = TEXT_CACHE / f"{key}.txt"
    if path.exists():
        return path.read_text(encoding="utf-8"), []
    data, ctype = await canvas.download(meta["url"])
    text, images = await asyncio.to_thread(extract_text, data, meta.get("display_name") or str(meta.get("id")),
                                           meta.get("content-type") or ctype)
    if not images:
        try:
            TEXT_CACHE.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, text)
        except OSError:
            pass
    return text, images


def _excerpt(text: str, keywords: re.Pattern, limit: int, context: int = 2) -> str:
    """Lines matching `keywords` plus `context` lines around them, up to `limit` chars."""
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    keep = set()
    for i, ln in enumerate(lines):
        if keywords.search(ln):
            keep.update(range(max(0, i - context), min(len(lines), i + context + 1)))
    out, last = [], -2
    for i in sorted(keep):
        if i != last + 1:
            out.append("...")
        out.append(lines[i])
        last = i
    txt = "\n".join(out)
    return txt[:limit] + ("..." if len(txt) > limit else "")


# ---------------- Canvas helpers ----------------
async def _all_courses(include_past: bool = True) -> list[dict]:
    params = {"include": ["term", "total_scores", "teachers", "concluded"],
              "state": ["available", "completed"] + (["unpublished"] if include_past else [])}
    variants = [{}] + ([{"enrollment_state": "completed"}, {"enrollment_state": "invited_or_pending"}] if include_past else [])

    async def one(v):
        try:
            return await canvas.get_all("/courses", {**params, **v})
        except CanvasError:
            if v == {}:
                raise
            return []
    seen: dict[str, dict] = {}
    for batch in await asyncio.gather(*(one(v) for v in variants)):
        for c in batch:
            if isinstance(c, dict) and c.get("id"):
                seen.setdefault(str(c["id"]), c)
    return list(seen.values())


_index: dict[str, Any] = {"courses": None, "t": 0.0}


async def _course_index() -> dict[str, dict]:
    if _index["courses"] is None or time.time() - _index["t"] > 600:
        _index["courses"] = {str(c["id"]): c for c in await _all_courses(True)}
        _index["t"] = time.time()
    return _index["courses"]


def _is_current(c: dict) -> bool:
    return c.get("workflow_state") == "available" and not c.get("concluded")


def _state(c: dict) -> str:
    start = _parse_dt(c.get("start_at") or (c.get("term") or {}).get("start_at"))
    if (start and start > datetime.now(timezone.utc)) or (c.get("workflow_state") == "unpublished" and not c.get("concluded")):
        return "upcoming"
    return "current" if _is_current(c) else "past"


async def _file_meta(file_id: str, course_id: str | None = None) -> dict:
    if course_id:
        try:
            return await canvas.get(f"/courses/{course_id}/files/{file_id}")
        except CanvasError:
            pass
    return await canvas.get(f"/files/{file_id}")


def _canvas_web_to_api(url: str) -> str | None:
    """Map a Canvas web URL (/courses/1/pages/x) to its API equivalent."""
    p = urlparse(url)
    path = unquote(p.path)
    if path.startswith("/api/"):
        return path + (f"?{p.query}" if p.query else "")
    m = re.match(r"^/(courses|groups|users)/(\d+)(/.*)?$", path)
    if not m:
        return None
    rest = (m.group(3) or "").rstrip("/")
    rest = rest.replace("/wiki/", "/pages/").replace("/wiki", "/front_page")
    if rest == "/assignments/syllabus":
        return f"/api/v1/courses/{m.group(2)}?include[]=syllabus_body"
    if rest.startswith("/modules/items/") or rest == "/modules":
        return f"/api/v1/courses/{m.group(2)}/modules?include[]=items"
    return f"/api/v1/{m.group(1)}/{m.group(2)}{rest}"


def _sub_status(s: dict) -> str:
    if not s:
        return ""
    if s.get("excused"):
        return "excused"
    bits = []
    if s.get("missing"):
        bits.append("MISSING")
    if s.get("late"):
        bits.append("late")
    st = s.get("workflow_state")
    if st == "graded" or s.get("score") is not None:
        bits.append("graded")
    elif st in ("submitted", "pending_review") or s.get("submitted_at"):
        bits.append("submitted")
    elif not bits:
        bits.append("not submitted")
    return ",".join(bits)


# ---------------- Gradescope cross-check (used automatically by Canvas tools) ----------------
_gs_cache: dict[str, Any] = {"courses": None, "t": 0.0, "assign": {}}
_gs_lock = asyncio.Lock()
_STOP = {"the", "a", "an", "of", "and", "for", "to", "on", "in", "assignment", "hw", "homework"}


def _gs_connected() -> bool:
    try:
        return bool(get_secret("gradescope_session"))
    except Exception:  # noqa: BLE001
        return False


def _course_keys(*texts: str | None) -> set[str]:
    keys = set()
    for t in texts:
        for dept, num in re.findall(r"\b([A-Za-z]{2,5})[\s_\-]*(\d{3,4}[A-Za-z]?)\b", t or ""):
            keys.add(f"{dept.upper()}{num.upper()}")
    return keys


def _norm_tokens(name: str) -> tuple[set[str], set[str]]:
    toks = set(re.findall(r"[a-z]+|\d+", (name or "").lower().replace("homework", "hw"))) - _STOP
    return {t for t in toks if not t.isdigit()}, {t.lstrip("0") or "0" for t in toks if t.isdigit()}


def _same_item(a: str, b: str) -> bool:
    wa, na = _norm_tokens(a)
    wb, nb = _norm_tokens(b)
    if (na or nb) and na != nb:
        return False  # "Midterm 1" is not "Midterm 2"
    if not wa or not wb:
        return bool(na) and na == nb and not (wa or wb)
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.6


async def _gs_courses() -> list[dict]:
    async with _gs_lock:
        if _gs_cache["courses"] is None or time.time() - _gs_cache["t"] > 300:
            _gs_cache["courses"] = gsmod.parse_courses(await gs.soup("/account"))
            _gs_cache["t"] = time.time()
            _gs_cache["assign"] = {}
    return _gs_cache["courses"]


async def _gs_assignments(gs_course_id: str) -> list[dict]:
    hit = _gs_cache["assign"].get(gs_course_id)
    if hit is None or time.time() - hit[0] > 300:
        hit = (time.time(), gsmod.parse_assignments(await gs.soup(f"/courses/{gs_course_id}"), gs_course_id))
        _gs_cache["assign"][gs_course_id] = hit
    return hit[1]


async def _gs_for_canvas_course(course_id: str) -> tuple[list[dict], str | None]:
    """[{course, assignments}] of the Gradescope course(s) matching a Canvas course, plus a note on failure."""
    if not _gs_connected():
        return [], None
    try:
        c = (await _course_index()).get(str(course_id)) or await canvas.get(f"/courses/{course_id}", {"include": ["term"]})
        keys = _course_keys(c.get("course_code"), c.get("name"))
        matches = [g for g in await _gs_courses() if keys & _course_keys(g.get("short_name"), g.get("name"))]
        years = re.findall(r"\d{4}", (c.get("term") or {}).get("name") or c.get("start_at") or "")
        matches = [g for g in matches if any(y in (g.get("term") or "") for y in years)] or matches
        res = await asyncio.gather(*(_gs_assignments(g["id"]) for g in matches[:2]))
        return [{"course": g, "assignments": a} for g, a in zip(matches[:2], res)], None
    except gsmod.GSError as e:
        return [], f"Gradescope NOT checked ({e}). Don't call anything missing until it is."
    except Exception as e:  # noqa: BLE001
        return [], f"Gradescope NOT checked ({type(e).__name__}: {e})."


def _gs_status(r: dict) -> str:
    if r.get("score") is not None:
        return f"{_num(r['score'])}/{_num(r.get('max_score'))}"
    return r.get("status") or ""


def _gs_match(gsc: list[dict], name: str) -> list[dict]:
    return [r | {"gs_course": g["course"]["id"]} for g in gsc for r in g["assignments"] if _same_item(name, r.get("name") or "")]


# ---------------- generic read access ----------------
@tool()
async def canvas_get(path: str, params: dict[str, Any] | None = None, max_items: int = 200,
                     fields: list[str] | None = None) -> str:
    """GET any Canvas REST endpoint (read-only, auto-paginated). path is relative to /api/v1, e.g.
    "/courses/123/modules"; params: list values become key[] (e.g. {"include": ["items"]}); fields: keep only
    these keys per item. HTML fields come back as text. Common: /users/self/todo, /users/self/upcoming_events,
    /planner/items, /announcements?context_codes[]=course_ID, /conversations, /courses/ID/pages/URL,
    /courses/ID/modules, /courses/ID/discussion_topics, /courses/ID/quizzes, /courses/ID/users, /courses/ID/folders."""
    if BLOCKED_GET.search(path):
        return "ERROR: in-progress quiz/exam question endpoints are blocked by design."
    data = await canvas.get_all(path, params, max_items=max_items)
    if "search/recipients" in path and isinstance(data, list):
        recipient_names.update({str(r["id"]): r["name"] for r in data if r.get("id") and r.get("name")})
    if fields and isinstance(data, (list, dict)):
        keep = set(fields)
        data = [{k: v for k, v in x.items() if k in keep} if isinstance(x, dict) else x for x in data] \
            if isinstance(data, list) else {k: v for k, v in data.items() if k in keep}
    if isinstance(data, list):
        return _out(_clip(_prune(data)), f"[{len(data)} items]")
    return _out(_prune(data))


# ---------------- courses ----------------
@tool()
async def list_courses(include_past: bool = True) -> str:
    """Your Canvas courses (past semesters too): id, code, name, term, current grade/score, current or past."""
    courses = await _all_courses(include_past)
    if include_past:
        _index.update(courses={str(c["id"]): c for c in courses}, t=time.time())
    courses.sort(key=lambda c: ((c.get("term") or {}).get("start_at") or c.get("start_at") or ""), reverse=True)
    rows = []
    for c in courses:
        e = next((x for x in c.get("enrollments") or [] if "student" in (x.get("type") or "").lower()), {})
        rows.append([c["id"], c.get("course_code"), c.get("name"), (c.get("term") or {}).get("name"),
                     e.get("computed_current_grade"), _num(e.get("computed_current_score")),
                     _state(c)])
    return f"[{len(rows)} courses]\n" + _tbl(["id", "code", "name", "term", "grade", "score", "state"], rows)


@tool()
async def course_overview(course_id: str) -> str:
    """A course in one call: details, teachers, grading groups/weights, tabs, upcoming work, syllabus excerpt,
    and every module item (with ids usable by read_file / canvas_get)."""
    async def safe_(coro):
        try:
            return await coro
        except CanvasError as e:
            return f"unavailable ({e.status})"
    course, tabs, modules, groups, upcoming = await asyncio.gather(
        canvas.get(f"/courses/{course_id}", {"include": ["syllabus_body", "term", "teachers", "total_scores"]}),
        safe_(canvas.get_all(f"/courses/{course_id}/tabs")),
        safe_(canvas.get_all(f"/courses/{course_id}/modules", {"include": ["items"]})),
        safe_(canvas.get_all(f"/courses/{course_id}/assignment_groups")),
        safe_(canvas.get_all(f"/courses/{course_id}/assignments", {"bucket": "future", "order_by": "due_at"})))
    e = next((x for x in course.get("enrollments") or [] if "student" in (x.get("type") or "").lower()), {})
    parts = [f"{course.get('name')} ({course.get('course_code')}), {(course.get('term') or {}).get('name')}; "
             f"teachers: {', '.join(t.get('display_name') for t in course.get('teachers') or [])}; "
             f"grade: {e.get('computed_current_grade')} {_num(e.get('computed_current_score'))}"]
    if isinstance(tabs, list):
        parts.append("Tabs: " + ", ".join(t.get("label") for t in tabs if not t.get("hidden")))
    if isinstance(groups, list):
        parts.append("Groups: " + ", ".join(f"{g.get('name')} {_num(g.get('group_weight'))}%" for g in groups))
    if isinstance(upcoming, list) and upcoming:
        parts.append("Upcoming:\n" + _tbl(["id", "name", "due", "pts"], [[a["id"], a.get("name"), _t(a.get("due_at")),
                                                                         _num(a.get("points_possible"))] for a in upcoming[:20]]))
    if course.get("syllabus_body"):
        syl = html_to_text(course["syllabus_body"])
        parts.append("Syllabus:\n" + syl[:5000] + ("\n...[more: read_url /courses/%s/assignments/syllabus]" % course_id
                                                  if len(syl) > 5000 else ""))
    if isinstance(modules, list):
        lines = []
        for m in modules:
            lines.append(f"## {m.get('name')}")
            for i in m.get("items") or []:
                ref = {"File": f"file {i.get('content_id')}", "Page": f"page {i.get('page_url')}",
                       "Assignment": f"assignment {i.get('content_id')}", "Discussion": f"discussion {i.get('content_id')}",
                       "Quiz": f"quiz {i.get('content_id')}", "ExternalUrl": i.get("external_url"),
                       "ExternalTool": "external tool"}.get(i.get("type"), i.get("type"))
                lines.append(f"- {i.get('title')}" + (f" [{ref}]" if ref and i.get("type") != "SubHeader" else ""))
        parts.append("Modules:\n" + "\n".join(lines))
    elif modules:
        parts.append(f"Modules: {modules}")
    return _out("\n\n".join(parts))


# ---------------- assignments, grades, deadlines ----------------
@tool()
async def get_assignment(course_id: str, assignment_id: str) -> str:
    """An assignment: instructions (text + links), rubric, dates, submission rules, your submission (attempts,
    files, score, rubric assessment, comments), and the matching Gradescope status."""
    (a, sub), (gsc, note) = await asyncio.gather(
        asyncio.gather(canvas.get(f"/courses/{course_id}/assignments/{assignment_id}"),
                       canvas.get(f"/courses/{course_id}/assignments/{assignment_id}/submissions/self",
                                  {"include": ["submission_comments", "rubric_assessment"]})),
        _gs_for_canvas_course(course_id))
    out: dict[str, Any] = {
        "name": a.get("name"), "due": _t(a.get("due_at")), "unlock": _t(a.get("unlock_at")), "lock": _t(a.get("lock_at")),
        "points": _num(a.get("points_possible")), "types": a.get("submission_types"),
        "extensions": a.get("allowed_extensions"), "attempts_allowed": a.get("allowed_attempts"),
        "locked": a.get("lock_explanation") if a.get("locked_for_user") else None, "url": a.get("html_url")}
    if a.get("description"):
        out["instructions"] = html_to_text(a["description"])[:15000]
        out["links"] = extract_links(a["description"])[:40]
    if a.get("rubric"):
        out["rubric"] = [f"{r.get('description')} ({_num(r.get('points'))}): " +
                         "; ".join(f"{x.get('description')} {_num(x.get('points'))}" for x in r.get("ratings") or [])
                         for r in a["rubric"]]
    s = {"status": _sub_status(sub), "score": _num(sub.get("score")), "grade": sub.get("grade"),
         "submitted": _t(sub.get("submitted_at")), "attempt": sub.get("attempt"),
         "files": [f"{x.get('display_name')} (file {x.get('id')})" for x in sub.get("attachments") or []],
         "text": html_to_text(sub.get("body"))[:3000] if sub.get("body") else None, "url": sub.get("url"),
         "comments": [f"{c.get('author_name')}: {c.get('comment')}" for c in sub.get("submission_comments") or []]}
    ra = sub.get("rubric_assessment") or {}
    if ra and a.get("rubric"):
        names = {r["id"]: r.get("description") for r in a["rubric"]}
        s["rubric_scores"] = [f"{names.get(k, k)}: {_num(v.get('points'))}" + (f" ({v['comments']})" if v.get("comments") else "")
                              for k, v in ra.items()]
    out["my_submission"] = s
    hits = _gs_match(gsc, a.get("name") or "")
    out["gradescope"] = note or ([{"name": r["name"], "status": _gs_status(r), "due": [_t(d) for d in r["due_dates"]],
                                   "ref": f"gradescope:{r['gs_course']}:{r['assignment_id']}"} for r in hits]
                                 or ("class uses Gradescope; no same-named assignment there" if gsc else None))
    return _out(_prune(out))


def _score(s: dict, a: dict) -> str:
    sc = s.get("score")
    return f"{_num(sc) if sc is not None else '-'}/{_num(a.get('points_possible'))}"


def _group_text(g: dict, gsc: list[dict], detail: bool, now: datetime) -> str:
    """One Canvas assignment group. Condensed: totals + only the items that matter (not full marks, missing,
    late, excused, overdue-ungraded, Gradescope-matched; lowest scores when drop rules exist).
    detail=True: every item."""
    rules = {k: v for k, v in (g.get("rules") or {}).items() if v and k != "never_drop"}
    head = f"{g.get('name')} {_num(g.get('group_weight'))}%" + (f" rules={rules}" if rules else "")
    items = g.get("assignments") or []
    if not items:
        return head + ": no Canvas items (grades may be on Gradescope)"
    if detail:
        rows = [[a["id"], a.get("name"), _score(a.get("submission") or {}, a), _sub_status(a.get("submission") or {}),
                 (_t(a.get("due_at")) or "")[:10], "; ".join(_gs_status(r) for r in _gs_match(gsc, a.get("name") or "")),
                 "omit" if a.get("omit_from_final_grade") else ""] for a in items]
        return f"## {head}\n" + _tbl(["id", "name", "score", "status", "due", "GS", "final"], rows)
    got = pts = 0.0
    graded, upcoming, waiting, omitted, notes, pcts = 0, 0, 0, 0, [], []
    for a in items:
        s = a.get("submission") or {}
        pp = a.get("points_possible") or 0
        sc = s.get("score")
        gs = "; ".join(_gs_status(r) for r in _gs_match(gsc, a.get("name") or ""))
        if a.get("omit_from_final_grade"):
            omitted += 1
        if s.get("excused"):
            notes.append(f"{a['id']} {a.get('name')} excused")
            continue
        if sc is not None:
            graded += 1
            got += sc
            pts += pp
            if pp:
                pcts.append((sc / pp, f"{a['id']} {a.get('name')} {_score(s, a)}"))
            if sc < pp or s.get("late") or gs:
                notes.append(f"{a['id']} {a.get('name')} {_score(s, a)}" + (" late" if s.get("late") else "")
                             + (f" GS:{gs}" if gs else ""))
            continue
        due = _parse_dt(a.get("due_at"))
        if s.get("missing") or (due and due < now and not s.get("submitted_at")):
            notes.append(f"{a['id']} {a.get('name')} -/{_num(pp)} {'MISSING' if s.get('missing') else 'not submitted'}"
                         f" due {(_t(a.get('due_at')) or '')[:10]}" + (f" GS:{gs}" if gs else ""))
        elif due and due < now:
            waiting += 1
            if gs:
                notes.append(f"{a['id']} {a.get('name')} -/{_num(pp)} submitted, ungraded GS:{gs}")
        else:
            upcoming += 1
            if gs:
                notes.append(f"{a['id']} {a.get('name')} upcoming GS:{gs}")
    line = f"{head}: {_num(round(got, 2))}/{_num(round(pts, 2))} pts over {graded} graded"
    if waiting:
        line += f", {waiting} submitted awaiting grade"
    if upcoming:
        line += f", {upcoming} upcoming"
    if omitted:
        line += f", {omitted} marked omit-from-final"
    if rules and pcts:
        low = [x[1] for x in sorted(pcts)[:3]]
        line += " | lowest: " + "; ".join(low)
    if notes:
        more = len(notes) - 12
        line += "\n  " + "\n  ".join(notes[:12]) + (f"\n  +{more} more (detail=true)" if more > 0 else "")
    return line


def _gs_text(gsc: list[dict], detail: bool = False) -> list[str]:
    def due(r):
        return (_t((r["due_dates"] or [None])[0]) or "")[:10]
    if detail:
        return [f"## Gradescope {g['course'].get('short_name')} (gs course {g['course']['id']})\n" +
                _tbl(["id", "name", "score/status", "due", "late due"],
                     [[r["assignment_id"], r["name"], _gs_status(r), due(r),
                       _t(r["due_dates"][1]) if len(r["due_dates"]) > 1 else ""] for r in g["assignments"]])
                for g in gsc]
    return [f"Gradescope {g['course'].get('short_name')} (gs {g['course']['id']}): " +
            "; ".join(f"{r['name']} {_gs_status(r)}" + ("" if r.get("score") is not None or not due(r) else f" due {due(r)}")
                      for r in g["assignments"]) for g in gsc]


@tool()
async def get_grades(course_id: str | None = None, detail: bool = False) -> str:
    """Grades. No course_id: grade in every course. With course_id: per-group totals plus only the notable items
    (not full marks, missing, late, ungraded) and Gradescope scores; detail=true lists every assignment."""
    if not course_id:
        enr, idx = await asyncio.gather(
            canvas.get_all("/users/self/enrollments", {"type": ["StudentEnrollment"], "state": ["active", "completed"]}),
            _course_index())
        rows = [[e.get("course_id"), (idx.get(str(e.get("course_id"))) or {}).get("course_code"),
                 ((idx.get(str(e.get("course_id"))) or {}).get("term") or {}).get("name"),
                 (e.get("grades") or {}).get("current_grade"), _num((e.get("grades") or {}).get("current_score"))]
                for e in enr]
        seen: set = set()
        rows = [r for r in rows if r[1] and not (r[0] in seen or seen.add(r[0]))]
        return _tbl(["course_id", "code", "term", "grade", "score"], rows) + \
            "\n(Canvas scores miss Gradescope grades: use grade_report for the real grade.)"
    groups, (gsc, note) = await asyncio.gather(
        _groups_with_assignments(course_id),
        _gs_for_canvas_course(course_id))
    now = datetime.now(timezone.utc)
    parts = [_group_text(g, gsc, detail, now) for g in groups] + _gs_text(gsc, detail) + ([note] if note else [])
    return _out("\n".join(parts))


@tool()
async def get_deadlines(days_ahead: int = 14, include_past_days: int = 0) -> str:
    """Upcoming work across current courses (Canvas planner + missing submissions + Gradescope-only items),
    each with its Canvas status and the matching Gradescope status (GS column)."""
    now = datetime.now(timezone.utc)
    lo, hi = now - timedelta(days=include_past_days), now + timedelta(days=days_ahead)
    items, missing, idx = await asyncio.gather(
        canvas.get_all("/planner/items", {"start_date": lo.isoformat(), "end_date": hi.isoformat()}),
        canvas.get_all("/users/self/missing_submissions", {"filter": ["submittable"]}),
        _course_index())
    missing = [m for m in missing if _is_current(idx.get(str(m.get("course_id"))) or {})]
    cids = {str(i.get("course_id")) for i in items + missing if i.get("course_id")}
    cids |= {cid for cid, c in idx.items() if _is_current(c)}
    cids = sorted(cids)
    gsres = dict(zip(cids, await asyncio.gather(*(_gs_for_canvas_course(c) for c in cids))))
    notes = sorted({n for _, n in gsres.values() if n})

    def code(cid):
        return (idx.get(str(cid)) or {}).get("course_code") or cid

    def gs_col(cid, name):
        gsc = gsres.get(str(cid), ([], None))[0]
        hits = _gs_match(gsc, name or "")
        return "; ".join(_gs_status(r) for r in hits) or ("-" if gsc else "")
    rows, names = [], []
    for i in sorted(items, key=lambda x: (x.get("plannable") or {}).get("due_at") or x.get("plannable_date") or ""):
        p = i.get("plannable") or {}
        s = i.get("submissions") or {}
        st = ("graded" if s.get("graded") else "submitted" if s.get("submitted") else "MISSING" if s.get("missing")
              else "late" if s.get("late") else "not submitted") if isinstance(s, dict) else ""
        title = p.get("title") or p.get("name")
        names.append(title or "")
        rows.append([_t(p.get("due_at") or i.get("plannable_date")), code(i.get("course_id")), title,
                     i.get("plannable_type"), st, gs_col(i.get("course_id"), title),
                     f"{i.get('course_id')}/{i.get('plannable_id')}"])
    parts = [_tbl(["due", "course", "title", "type", "canvas", "GS", "course/id"], rows) or "No Canvas items."]
    if missing:
        parts.append("Canvas says missing:\n" + _tbl(["due", "course", "name", "GS", "course/id"], [
            [_t(m.get("due_at")), code(m.get("course_id")), m.get("name"), gs_col(m.get("course_id"), m.get("name")),
             f"{m.get('course_id')}/{m.get('id')}"] for m in missing]))
        names += [m.get("name") or "" for m in missing]
    gs_only = []
    for cid, (gsc, _n) in gsres.items():
        for g in gsc:
            for r in g["assignments"]:
                due = _parse_dt((r.get("due_dates") or [None])[0])
                if due and lo <= due <= hi and not any(_same_item(n, r["name"]) for n in names):
                    gs_only.append([_t(r["due_dates"][0]), code(cid), r["name"], _gs_status(r),
                                    _t(r["due_dates"][1]) if len(r["due_dates"]) > 1 else "",
                                    f"gradescope:{g['course']['id']}:{r['assignment_id']}"])
    if gs_only:
        parts.append("Only on Gradescope:\n" + _tbl(["due", "course", "name", "status", "late due", "ref"], sorted(gs_only)))
    parts.append("GS = Gradescope status of the same item: a score or Submitted means it IS turned in, whatever Canvas "
                 "says. '-' = class uses Gradescope but has no item with that name; blank = class has no Gradescope.")
    parts += notes
    return _out("\n\n".join(parts))


@tool()
async def get_discussion(course_id: str, topic_id: str) -> str:
    """A discussion or announcement with its threaded replies."""
    t = await canvas.get(f"/courses/{course_id}/discussion_topics/{topic_id}")
    try:
        view = await canvas.get(f"/courses/{course_id}/discussion_topics/{topic_id}/view")
    except CanvasError as e:
        view = {"error": f"replies unavailable ({e.status}); you may need to post first"}
    names = {str(p["id"]): p.get("display_name") for p in view.get("participants") or []}
    lines: list[str] = []

    def walk(entries, depth=0):
        for x in entries:
            if not x.get("deleted"):
                lines.append(f"{'  ' * depth}- [{x.get('id')}] {names.get(str(x.get('user_id')), '?')} "
                             f"({_t(x.get('created_at'))}): {html_to_text(x.get('message'))}")
                walk(x.get("replies") or [], depth + 1)
    walk(view.get("view") or [])
    head = f"{t.get('title')} by {(t.get('author') or {}).get('display_name')} ({_t(t.get('posted_at'))})\n" \
           f"{html_to_text(t.get('message'))}"
    return _out(head + "\n\nReplies:\n" + ("\n".join(lines) or view.get("error") or "none"))


# ---------------- files ----------------
async def _linked_files(course_id: str) -> list[list]:
    """Files linked from modules, pages, assignments and the syllabus (when the Files tab is hidden)."""
    ids: dict[str, str] = {}
    blobs: list[tuple[str | None, str]] = []

    async def opt(coro, default):
        try:
            return await coro
        except CanvasError:
            return default
    modules, pages, assigns, course = await asyncio.gather(
        opt(canvas.get_all(f"/courses/{course_id}/modules", {"include": ["items"]}), []),
        opt(canvas.get_all(f"/courses/{course_id}/pages"), []),
        opt(canvas.get_all(f"/courses/{course_id}/assignments"), []),
        opt(canvas.get(f"/courses/{course_id}", {"include": ["syllabus_body"]}), {}))
    for m in modules:
        for it in m.get("items") or []:
            if it.get("type") == "File":
                ids[str(it["content_id"])] = f"module: {m.get('name')}"
    bodies = await asyncio.gather(*(opt(canvas.get(f"/courses/{course_id}/pages/{p['url']}"), {}) for p in pages[:60]))
    blobs += [(b.get("body"), f"page: {b.get('title')}") for b in bodies]
    blobs += [(a.get("description"), f"assignment: {a.get('name')}") for a in assigns]
    blobs.append((course.get("syllabus_body"), "syllabus"))
    for html, where in blobs:
        for u in extract_links(html):
            m = FILE_LINK_RE.search(u)
            if m and canvas.is_canvas_url(u):
                ids.setdefault(m.group(2), where)
    metas = await asyncio.gather(*(opt(_file_meta(fid, course_id), {"id": fid}) for fid in ids))
    return [[f.get("id"), f.get("display_name"), where, f.get("size")] for f, where in zip(metas, ids.values())]


@tool()
async def files(course_id: str | None = None, query: str | None = None, include_past: bool = True) -> str:
    """List a course's files (course_id), or search file names (query, >= 2 chars) in one course or all your
    courses + personal files. Ids work with read_file and download."""
    if not course_id and not query:
        return "ERROR: give course_id, query, or both."
    if course_id and not query:
        try:
            folders, fl = await asyncio.gather(canvas.get_all(f"/courses/{course_id}/folders"),
                                               canvas.get_all(f"/courses/{course_id}/files"))
            fpath = {str(f["id"]): (f.get("full_name") or "").removeprefix("course files") or "/" for f in folders}
            by: dict[str, list[str]] = {}
            for f in fl:
                by.setdefault(fpath.get(str(f.get("folder_id"))) or "/", []).append(
                    f"{f['id']} {f.get('display_name')} ({round((f.get('size') or 0) / 1024)}KB)")
            body = "\n".join(f"## {k} ({len(v)})\n" + "\n".join(v) for k, v in sorted(by.items()))
            return _out(f"[{len(fl)} files: id name (size). Too many? use query=]\n" + body)
        except CanvasError as e:
            rows = await _linked_files(course_id)
            return _out(f"Files tab not accessible ({e.status}); files linked from course content:\n" +
                        _tbl(["id", "name", "found in", "bytes"], rows))
    courses = [{"id": course_id, "course_code": course_id}] if course_id else list((await _course_index()).values())
    if not include_past:
        courses = [c for c in courses if _is_current(c)]

    async def one(c):
        try:
            fs = await canvas.get_all(f"/courses/{c['id']}/files", {"search_term": query}, max_items=100)
            return [[f["id"], f.get("display_name"), c.get("course_code"), c["id"], f.get("size")] for f in fs]
        except CanvasError:
            return []

    async def mine():
        try:
            return [[f["id"], f.get("display_name"), "My files", "", f.get("size")]
                    for f in await canvas.get_all("/users/self/files", {"search_term": query}, max_items=100)]
        except CanvasError:
            return []
    res = await asyncio.gather(*(one(c) for c in courses), mine())
    hits = [h for r in res for h in r]
    if course_id and not hits:
        hits = [r[:2] + [course_id, course_id, r[3]] for r in await _linked_files(course_id)
                if query.lower() in (r[1] or "").lower()]
    return _out(f"[{len(hits)} matches]\n" + _tbl(["id", "name", "course", "course_id", "bytes"], hits))


def _gs_ref(ref: str) -> tuple[str, str, str | None]:
    parts = ref.split(":")
    if len(parts) < 3 or parts[0] != "gradescope":
        raise ValueError("Gradescope refs look like gradescope:<course_id>:<assignment_id>[:assignment|submission|graded]")
    return parts[1], parts[2], (parts[3] if len(parts) > 3 else None)


async def _read_bytes(data: bytes, name: str, ctype: str, header: str, start_char: int, max_chars: int) -> list:
    text, images = await asyncio.to_thread(extract_text, data, name, ctype)
    chunk = text[start_char:start_char + max_chars]
    end = start_char + len(chunk)
    head = f"{header}\nchars {start_char}-{end} of {len(text)}" + \
           (f" (more: start_char={end})" if end < len(text) else "") + "\n\n"
    out: list = [head + chunk]
    if start_char == 0:
        for img in images[:3]:
            b, fmt = await asyncio.to_thread(_shrink_image, img, name if kind_of(name) == "image" else "page.png")
            out.append(Image(data=b, format=fmt))
    return out


@tool()
async def read_file(file: str, course_id: str | None = None, start_char: int = 0, max_chars: int = 20000) -> list:
    """Read a file's contents (PDF, Word, PowerPoint, Excel, text/code, notebooks; images are shown). file is a
    Canvas file id, gradescope:<course>:<assignment>[:assignment|submission|graded] (the assignment PDF by
    default), or the path of a file saved by download. Use start_char to page through long documents."""
    file = file.strip()
    if file.startswith("gradescope:"):
        c, a, kind = _gs_ref(file)
        title, fl = await gsmod.assignment_files(gs, c, a)
        pick = [f for f in fl if f["kind"] == kind] if kind else fl
        if not pick:
            return [f"No {kind or ''} file for '{title}'. Available: {[f['kind'] for f in fl] or 'none'}"]
        f = pick[0]
        data = await gsmod.fetch_file(gs, f["url"])
        return await _read_bytes(data, f["name"], "application/pdf" if f["name"].endswith(".pdf") else "",
                                 f"Gradescope {f['kind']}: {f['name']}", start_char, max_chars)
    if not file.isdigit():
        p = Path(file).expanduser()
        root = downloader.root.resolve()
        if not p.is_absolute():
            p = root / p
        p = p.resolve()
        if root not in p.parents or not p.is_file():
            return [f"ERROR: local paths must be files inside the download folder ({root})."]
        return await _read_bytes(await asyncio.to_thread(p.read_bytes), p.name, "", f"Local file: {p}",
                                 start_char, max_chars)
    meta = await _file_meta(file, course_id)
    if meta.get("locked_for_user"):
        return [f"File is locked: {meta.get('lock_explanation')}"]
    if not meta.get("url"):
        return ["This file has no downloadable URL for your account."]
    if (meta.get("size") or 0) > 150_000_000:
        return [f"File is {meta['size'] / 1e6:.0f} MB; too large to read inline. Use download."]
    name = meta.get("display_name") or meta.get("filename") or file
    if kind_of(name, meta.get("content-type") or "") != "image":
        text, images = await _file_text(meta)
        if not images or start_char:
            chunk = text[start_char:start_char + max_chars]
            end = start_char + len(chunk)
            return [f"File: {name} (id {meta['id']}, {meta.get('size')} bytes)\nchars {start_char}-{end} of {len(text)}"
                    + (f" (more: start_char={end})" if end < len(text) else "") + "\n\n" + chunk]
    data, ctype = await canvas.download(meta["url"])
    return await _read_bytes(data, name, meta.get("content-type") or ctype,
                             f"File: {name} (id {meta['id']}, {meta.get('size')} bytes)", start_char, max_chars)


@tool()
async def read_url(url: str, max_chars: int = 20000) -> list:
    """Open a link found in Canvas content. Canvas links (pages, files, assignments, discussions, modules) are
    read through the API with your access; other web links are fetched without your credentials."""
    if url.startswith("/"):
        url = canvas.base + url
    if canvas.is_canvas_url(url):
        m = FILE_LINK_RE.search(urlparse(url).path)
        if m:
            return await read_file.__wrapped__(m.group(2), m.group(1), 0, max_chars)
        api = _canvas_web_to_api(url)
        if not api:
            return [f"Can't map this Canvas URL to an API endpoint: {url}. Try canvas_get."]
        return [_out(_prune(await canvas.get(api)), limit=max_chars)]
    if httpx_host(url) == gsmod.HOST:
        return [_out(_prune(gsmod.page_text(await gs.soup(url), max_text=max_chars)), limit=max_chars)]
    r = await canvas.fetch_external(url)
    ctype = r.headers.get("content-type", "")
    name = Path(urlparse(str(r.url)).path).name or "page.html"
    if "html" in ctype:
        links = "\n".join(extract_links(r.text)[:60])
        return [f"URL: {r.url}\n\n" + html_to_text(r.text)[:max_chars] + ("\n\nLinks:\n" + links if links else "")]
    return await _read_bytes(r.content, name, ctype, f"URL: {r.url}", 0, max_chars)


def httpx_host(url: str) -> str:
    return urlparse(url).netloc.lower()


# ---------------- downloads ----------------
async def _gs_course_name(course_id: str) -> str:
    try:
        g = next((x for x in await _gs_courses() if x["id"] == str(course_id)), None)
        return safe(f"{g.get('short_name') or g.get('name')} ({course_id})") if g else str(course_id)
    except gsmod.GSError:
        return str(course_id)


async def _gs_save(course_id: str, assignment_id: str) -> list[str]:
    title, fl = await gsmod.assignment_files(gs, course_id, assignment_id)
    d = downloader.root / "Gradescope" / await _gs_course_name(course_id)
    d.mkdir(parents=True, exist_ok=True)
    saved = []
    for f in fl:
        p = d / safe(f["name"])
        p.write_bytes(await gsmod.fetch_file(gs, f["url"]))
        saved.append(f"{f['kind']}: {p}")
    return saved or [f"'{title}' has no downloadable files (no assignment PDF or submission)."]


@tool()
async def download(target: str, include_content: bool = True) -> str:
    """Save files to this computer (download folder, already-saved files are skipped). target:
    file:<id> | course:<id> (files + pages/assignments/syllabus as markdown) | all (every course) |
    gradescope:<course>:<assignment> (assignment PDF, your submission, graded copy) | gradescope:<course> (every
    assignment) | status (progress of background jobs). Saved files can be read with read_file(<path>)."""
    target = target.strip()
    if target.startswith("status"):
        jid = target.partition(":")[2]
        jobs = [downloader.jobs[jid]] if jid in downloader.jobs else list(downloader.jobs.values())
        return _out([_prune(j.summary()) for j in jobs] or "No download jobs.")
    if target.startswith("file:"):
        meta = await _file_meta(target.split(":", 1)[1])
        p = await downloader.save_file(None, meta, downloader.root / "_single files")
        return f"Saved to {p}" if p else "File is locked or has no download URL."
    if target.startswith("gradescope:"):
        parts = target.split(":")
        if len(parts) >= 3:
            return "Saved:\n" + "\n".join(await _gs_save(parts[1], parts[2]))
        cid = parts[1]
        rows = await _gs_assignments(cid)

        async def gs_job(j):
            for r in rows:
                try:
                    j.notes.extend(await _gs_save(cid, r["assignment_id"]))
                except Exception as e:  # noqa: BLE001
                    j.errors.append(f"{r['name']}: {e}")
        job = downloader.start(f"gradescope course {cid}", gs_job, downloader.root / "Gradescope")
        return _out(_prune(job.summary()), "Started in background; check with download('status').")
    if target.startswith("course:"):
        cid = target.split(":", 1)[1]
        course = await canvas.get(f"/courses/{cid}", {"include": ["term"]})
        dest = await downloader.course_dir(course)
        job = downloader.start(f"course {course.get('course_code')}",
                               lambda j: downloader.download_course(j, cid, include_content), dest)
        return _out(_prune(job.summary()), "Started in background; check with download('status').")
    if target == "all":
        courses = list((await _course_index()).values())

        async def all_job(j):
            for c in courses:
                j.notes.append(f"course {c.get('course_code')}")
                try:
                    await downloader.download_course(j, str(c["id"]), include_content)
                except CanvasError as e:
                    j.errors.append(f"{c.get('course_code')}: {e}")
        job = downloader.start(f"all ({len(courses)} courses)", all_job, downloader.root)
        return _out(_prune(job.summary()), "Started in background; check with download('status').")
    return "ERROR: target must be file:<id>, course:<id>, all, gradescope:<course>[:<assignment>] or status"


# ---------------- messaging helper (read) ----------------
@tool()
async def search_message_recipients(search: str, course_id: str | None = None) -> str:
    """Find people or groups you can message in Canvas; returns ids for send_message."""
    params = {"search": search, "per_page": 50}
    if course_id:
        params["context"] = f"course_{course_id}"
    res = await canvas.get("/search/recipients", params) or []
    recipient_names.update({str(r["id"]): r["name"] for r in res if r.get("id") and r.get("name")})
    return _tbl(["id", "name", "type", "people"], [[r.get("id"), r.get("name"), r.get("type"), r.get("user_count")]
                                                   for r in res])


# ---------------- Gradescope ----------------
@tool()
async def gradescope_list(course_id: str | None = None) -> str:
    """Gradescope. No course_id: your courses (all terms). With course_id: its assignments with score/status,
    due and late-due dates, and refs for read_file/download/gradescope_submission."""
    if not course_id:
        return _tbl(["id", "code", "name", "term"], [[c["id"], c.get("short_name"), c.get("name"), c.get("term")]
                                                    for c in await _gs_courses()])
    rows = await _gs_assignments(str(course_id))
    return _tbl(["assignment_id", "name", "score/status", "due", "late due", "submission_id", "notes"], [
        [r["assignment_id"], r["name"], _gs_status(r), _t((r["due_dates"] or [None])[0]),
         _t(r["due_dates"][1]) if len(r["due_dates"]) > 1 else "", r.get("submission_id"),
         ", ".join(x for x in ("assignment PDF" if r.get("template_url") else "", "can submit" if r.get("can_submit") else "") if x)]
        for r in rows])


@tool()
async def gradescope_submission(course_id: str, assignment_id: str, submission_id: str | None = None,
                                include_graded_pdf_text: bool = False) -> str:
    """Your Gradescope submission: total and per-question scores, applied rubric items, grader comments,
    available files. Optionally the text of the graded PDF."""
    sid = submission_id or next((r.get("submission_id") for r in await _gs_assignments(str(course_id))
                                 if r["assignment_id"] == str(assignment_id)), None)
    if not sid:
        _, fl = await gsmod.assignment_files(gs, course_id, assignment_id)
        return ("No submission yet." + (f" Assignment PDF: read_file('gradescope:{course_id}:{assignment_id}')."
                                         if any(f["kind"] == "assignment" for f in fl) else ""))
    path = f"/courses/{course_id}/assignments/{assignment_id}/submissions/{sid}"
    props = gsmod.viewer_props(await gs.soup(path))
    out = gsmod.summarize_submission(props) if props else gsmod.page_text(await gs.soup(path), 4000, 12000)
    out["submission_id"] = sid
    out["files"] = f"read_file/download 'gradescope:{course_id}:{assignment_id}[:assignment|submission|graded]'"
    if include_graded_pdf_text:
        try:
            r = await gs.get(f"{path}.pdf")
            txt, _ = await asyncio.to_thread(extract_text, r.content, "graded.pdf", "application/pdf")
            out["graded_pdf_text"] = txt[:20000]
        except gsmod.GSError as e:
            out["graded_pdf_text"] = f"unavailable: {e}"
    return _out(_prune(out))


@tool()
async def gradescope_get(path: str, max_chars: int = 15000) -> str:
    """Any Gradescope page you can see (e.g. "/courses/123/regrade_requests"): readable text, links, page data."""
    return _out(_prune(gsmod.page_text(await gs.soup(path), 6000, max_chars)))


# ---------------- grade report ----------------
_GRADING_WORDS = re.compile(r"grad|weight|%|percent|points?\b|exam|midterm|final|homework|\bhw\b|quiz|project|lab|"
                            r"participation|attendance|drop|lowest|curve|scale|letter|\bA-|\bB\+|extra credit|late|"
                            r"replace|bonus|component|categor", re.I)


@tool()
async def grade_report(course_id: str, detail: bool = False) -> str:
    """Everything needed to compute the user's real grade, condensed: Canvas groups (weight, drop rules, points
    earned/possible, only notable items listed), Gradescope scores, and the syllabus grading policy excerpt.
    YOU apply the policy (weights, drops, curves, cutoffs), merge Gradescope + Canvas without double-counting,
    skip upcoming work unless projecting, and show the breakdown. Canvas's own score is often wrong when grades
    live on Gradescope. Need more? detail=true lists every assignment; read_file/read_url give the full syllabus."""
    async def opt(coro, default):
        try:
            return await coro
        except CanvasError:
            return default
    course, groups, sfiles, spages, (gsc, note) = await asyncio.gather(
        canvas.get(f"/courses/{course_id}", {"include": ["syllabus_body", "term", "total_scores"]}),
        opt(_groups_with_assignments(course_id), None),
        opt(canvas.get_all(f"/courses/{course_id}/files", {"search_term": "syllabus"}, max_items=3), []),
        opt(canvas.get_all(f"/courses/{course_id}/pages", {"search_term": "syllabus"}, max_items=2), []),
        _gs_for_canvas_course(course_id))
    e = next((x for x in course.get("enrollments") or [] if "student" in (x.get("type") or "").lower()), {})
    parts = [f"{course.get('course_code')} {(course.get('term') or {}).get('name')}. Canvas says "
             f"{_num(e.get('computed_current_score'))}% (zeros for missing {_num(e.get('computed_final_score'))}%)"
             f"{'' if course.get('apply_assignment_group_weights') else '; groups NOT weighted in Canvas'}.",
             "Canvas groups (id name score):"]
    now = datetime.now(timezone.utc)
    parts += [_group_text(g, gsc, detail, now) for g in groups] if groups is not None else ["unavailable"]
    parts += _gs_text(gsc, detail)
    if note:
        parts.append(note)
    elif not gsc and _gs_connected():
        parts.append("No matching Gradescope course (gradescope_list if this class uses one).")

    # Syllabus: Canvas syllabus page, then syllabus files/pages, deduplicated, reduced to the grading policy
    syl: list[tuple[str, str]] = []
    if course.get("syllabus_body"):
        syl.append(("syllabus page", html_to_text(course["syllabus_body"])))
    if not sfiles and course.get("syllabus_body"):
        for u in extract_links(course["syllabus_body"])[:20]:
            m = FILE_LINK_RE.search(u)
            if m and canvas.is_canvas_url(u):
                meta = await opt(_file_meta(m.group(2), course_id), None)
                if meta and re.search(r"syllab|policy|info", meta.get("display_name") or "", re.I):
                    sfiles.append(meta)

    async def file_text(f):
        try:
            txt, _ = await _file_text(f)
            return (f"{f['id']} ({f.get('display_name')})", txt)
        except Exception as ex:  # noqa: BLE001
            return (f"file {f.get('display_name')}", f"unreadable: {str(ex)[:120]}")

    async def page_text(p):
        b = await opt(canvas.get(f"/courses/{course_id}/pages/{p['url']}"), {})
        return (f"page {p.get('title')}", html_to_text(b.get("body")))
    syl += await asyncio.gather(*(file_text(f) for f in sfiles[:2] if f.get("url")), *(page_text(p) for p in spages[:2]))
    kept: list[tuple[str, str]] = []
    for src, txt in syl:
        if txt and not any(difflib.SequenceMatcher(None, txt[:3000], k[:3000]).quick_ratio() > 0.85 for _, k in kept):
            kept.append((src, txt))
    budget = (12000 if detail else 3500) // max(1, len(kept))
    for src, txt in kept:
        full = f"read_url /courses/{course_id}/assignments/syllabus" if src == "syllabus page" else "read_file " + src
        parts.append(f"Syllabus grading excerpt ({src}; full: {full}):\n" + _excerpt(txt, _GRADING_WORDS, budget, 1))
    if not kept:
        parts.append("No syllabus found: check course_overview, or ask the user for the grading breakdown.")
    return _out("\n".join(parts))


# ---------------- task management (built for periodic / agent use: small outputs) ----------------
WATCH_FILE = CONFIG_DIR / "watch.json"


async def _current_course_ids() -> list[str]:
    return [cid for cid, c in (await _course_index()).items() if _is_current(c)]


_ASSIGN_Q = """query($id: ID!, $after: String) { course(id: $id) {
  assignmentsConnection(first: 100, after: $after, filter: {gradingPeriodId: null}) { pageInfo { hasNextPage endCursor }
    nodes { _id name dueAt lockAt pointsPossible submissionTypes omitFromFinalGrade assignmentGroupId
      submissionsConnection(filter: {includeUnsubmitted: true}) { nodes { score submittedAt state excused missing late } } } } } }"""


async def _groups_with_assignments(cid: str) -> list[dict]:
    """Assignment groups (weights, rules) with their assignments and your submissions: same shape as
    /assignment_groups?include[]=assignments&include[]=submission, but ~10x faster for big courses."""
    groups, assigns = await asyncio.gather(canvas.get_all(f"/courses/{cid}/assignment_groups"),
                                           _course_assignments(cid))
    if assigns and any(a.get("assignment_group_id") is None for a in assigns):  # REST fallback was used
        return await canvas.get_all(f"/courses/{cid}/assignment_groups", {"include": ["assignments", "submission"]})
    by: dict[str, list] = {}
    for a in assigns:
        by.setdefault(str(a.get("assignment_group_id")), []).append(a)
    return [{**g, "assignments": by.get(str(g["id"]), [])} for g in groups]


async def _course_assignments(cid: str) -> list[dict]:
    """Assignments + your submission for a course, slimmed to what task tools need. Uses GraphQL (only these
    fields, ~5x faster than REST, which returns every description); falls back to REST."""
    key = ("gql-assign", cid)
    hit = canvas._cached(key)
    if hit is not None:
        return hit
    try:
        out, after = [], None
        for _ in range(20):
            r = await canvas.request("POST", canvas.base + "/api/graphql",
                                     json={"query": _ASSIGN_Q, "variables": {"id": cid, "after": after}})
            conn = ((r.json().get("data") or {}).get("course") or {}).get("assignmentsConnection")
            if conn is None:
                raise ValueError("no data")
            for n in conn["nodes"]:
                sub = ((n.get("submissionsConnection") or {}).get("nodes") or [{}])[0] or {}
                out.append({"id": n["_id"], "name": n.get("name"), "due_at": n.get("dueAt"), "lock_at": n.get("lockAt"),
                            "points_possible": n.get("pointsPossible"), "submission_types": n.get("submissionTypes"),
                            "omit_from_final_grade": n.get("omitFromFinalGrade"),
                            "assignment_group_id": n.get("assignmentGroupId"),
                            "submission": {"score": sub.get("score"), "submitted_at": sub.get("submittedAt"),
                                           "workflow_state": sub.get("state"), "excused": sub.get("excused"),
                                           "missing": sub.get("missing"), "late": sub.get("late")}})
            if not conn["pageInfo"]["hasNextPage"]:
                break
            after = conn["pageInfo"]["endCursor"]
        out.sort(key=lambda a: a.get("due_at") or "9999")
    except (CanvasError, ValueError, KeyError, TypeError):
        try:
            out = await canvas.get_all(f"/courses/{cid}/assignments", {"include": ["submission"], "order_by": "due_at"})
        except CanvasError:
            return []
    return canvas._store(key, out)


def _done(s: dict) -> bool:
    return bool(s.get("submitted_at") or s.get("score") is not None or s.get("excused")
                or s.get("workflow_state") in ("submitted", "graded", "pending_review"))


def _gs_done(r: dict) -> bool:
    return r.get("score") is not None or bool(r.get("submission_id")) or \
        (r.get("status") or "").lower() not in ("", "no submission")


@tool()
async def open_tasks(days_ahead: int = 14, overdue_days: int = 7) -> str:
    """Only the work still to do, across current courses: unsubmitted Canvas assignments (already checked
    against Gradescope) and unsubmitted Gradescope-only assignments, soonest first. One line each with refs
    for assignment_brief / submit_assignment / gradescope_submit. overdue_days: how far back overdue work shows."""
    now = datetime.now(timezone.utc)
    hi = now + timedelta(days=days_ahead)
    cids = await _current_course_ids()
    idx = await _course_index()
    per = await asyncio.gather(*(_course_assignments(c) for c in cids))
    gsr = await asyncio.gather(*(_gs_for_canvas_course(c) for c in cids))
    rows, notes = [], sorted({n for _, n in gsr if n})
    for cid, assigns, (gsc, _n) in zip(cids, per, gsr):
        code = idx[cid].get("course_code")
        names = []
        for a in assigns:
            names.append(a.get("name") or "")
            due = _parse_dt(a.get("due_at"))
            if not due or due > hi or due < now - timedelta(days=overdue_days):
                continue
            if _done(a.get("submission") or {}) or "none" in (a.get("submission_types") or []) \
                    or "not_graded" in (a.get("submission_types") or []):
                continue
            lock = _parse_dt(a.get("lock_at"))
            if (a.get("locked_for_user") or (lock and lock < now)) and due < now:
                continue
            hits = _gs_match(gsc, a.get("name") or "")
            if any(_gs_done(r) for r in hits):
                continue
            how = "gradescope" if hits else "external tool" if "external_tool" in (a.get("submission_types") or []) else \
                "/".join(t.replace("online_", "") for t in a.get("submission_types") or [])
            rows.append((due, [_t(a.get("due_at")), code, a.get("name"), _num(a.get("points_possible")),
                               "OVERDUE " + how if due < now else how, f"{cid}/{a['id']}"]))
        for g in gsc:
            for r in g["assignments"]:
                due = _parse_dt((r.get("due_dates") or [None])[-1])
                first = _parse_dt((r.get("due_dates") or [None])[0])
                if not due or not first or first > hi or due < now or _gs_done(r):
                    continue
                if any(_same_item(n, r["name"]) for n in names):
                    continue
                rows.append((first, [_t(r["due_dates"][0]), code, r["name"], _num(r.get("max_score")),
                                     "gradescope" + (" (late ok)" if due != first else ""),
                                     f"gradescope:{g['course']['id']}:{r['assignment_id']}"]))
    rows.sort(key=lambda x: x[0])
    out = _tbl(["due", "course", "name", "pts", "how", "ref"], [r for _, r in rows]) if rows else \
        f"Nothing left to do in the next {days_ahead} days."
    return "\n".join([out] + notes)


def _snapshot_assign(a: dict) -> list:
    s = a.get("submission") or {}
    return [a.get("name"), a.get("due_at"), a.get("points_possible"), s.get("score"), bool(_done(s))]


@tool()
async def whats_new(mark_seen: bool = True) -> str:
    """What changed since the last check (made for periodic checks): new assignments, changed due dates,
    new grades, new announcements, new Gradescope assignments/scores. Only changes are returned; the first run
    saves a baseline. mark_seen=false peeks without updating the baseline."""
    now = datetime.now(timezone.utc)
    try:
        old = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    since = _parse_dt(old.get("last")) or now - timedelta(days=7)
    cids = await _current_course_ids()
    idx = await _course_index()
    per, gsr = await asyncio.gather(asyncio.gather(*(_course_assignments(c) for c in cids)),
                                    asyncio.gather(*(_gs_for_canvas_course(c) for c in cids)))
    try:
        anns = await canvas.get_all("/announcements", {"context_codes": [f"course_{c}" for c in cids],
                                                       "start_date": since.isoformat(), "end_date": now.isoformat()},
                                    max_items=30) if cids else []
    except CanvasError:
        anns = []
    snap = {f"{cid}/{a['id']}": _snapshot_assign(a) for cid, assigns in zip(cids, per) for a in assigns}
    gsnap = {f"{g['course']['id']}/{r['assignment_id']}": [r["name"], _gs_status(r), (r.get("due_dates") or [None])[0]]
             for gsc, _n in gsr for g in gsc for r in g["assignments"]}
    code = {cid: idx[cid].get("course_code") for cid in cids}
    lines: list[str] = []
    if not old:
        lines.append(f"{'Baseline saved' if mark_seen else 'No baseline yet (peek only)'}: tracking {len(snap)} Canvas and {len(gsnap)} Gradescope assignments in "
                     f"{len(cids)} current courses. Future calls report only changes. Use open_tasks for to-dos.")
    else:
        prev, gprev = old.get("assign", {}), old.get("gs", {})
        for k, v in snap.items():
            c = code.get(k.split("/")[0])
            p = prev.get(k)
            if p is None:
                lines.append(f"NEW {c}: {v[0]} due {_t(v[1])} ({_num(v[2])} pts) [{k}]")
                continue
            if p[1] != v[1]:
                lines.append(f"DUE CHANGED {c}: {v[0]} {_t(p[1])} -> {_t(v[1])} [{k}]")
            if p[3] != v[3] and v[3] is not None:
                lines.append(f"GRADED {c}: {v[0]} {_num(v[3])}/{_num(v[2])} [{k}]")
        for k, v in gsnap.items():
            p = gprev.get(k)
            if p is None:
                lines.append(f"NEW on Gradescope: {v[0]} due {_t(v[2])} [gradescope:{k.replace('/', ':')}]")
            elif p[1] != v[1]:
                lines.append(f"GRADESCOPE {v[0]}: {p[1]} -> {v[1]} [gradescope:{k.replace('/', ':')}]")
        seen = set(old.get("ann", []))
        for a in anns:
            if str(a.get("id")) not in seen:
                body = html_to_text(a.get("message"))[:200].replace("\n", " ")
                lines.append(f"ANNOUNCEMENT {code.get((a.get('context_code') or '').removeprefix('course_'), '')}: "
                             f"{a.get('title')}: {body} [{(a.get('context_code') or '').removeprefix('course_')}/"
                             f"{a.get('id')}]")
        if not lines:
            lines.append(f"No changes since {_t(old.get('last'))}.")
    lines += sorted({n for _, n in gsr if n})
    if mark_seen:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write(WATCH_FILE, json.dumps({"last": now.isoformat(), "assign": snap, "gs": gsnap,
                                          "ann": sorted(set(old.get("ann", [])) | {str(a.get("id")) for a in anns})[-500:]}),
                              encoding="utf-8")
    return _out("\n".join(lines))


@tool()
async def assignment_brief(course_id: str, assignment_id: str, max_chars: int = 20000,
                           download_materials: bool = False) -> str:
    """Everything needed to DO an assignment in one call: instructions, rubric, submission requirements
    (types, file extensions, due, attempts, current status incl. Gradescope), and the text of files attached
    or linked in the instructions (and the Gradescope assignment PDF). download_materials=true also saves those
    files to the computer and returns their paths. For a Gradescope-only item use
    read_file('gradescope:<course>:<assignment>') / download('gradescope:<course>:<assignment>')."""
    (a, sub), (gsc, note) = await asyncio.gather(
        asyncio.gather(canvas.get(f"/courses/{course_id}/assignments/{assignment_id}"),
                       canvas.get(f"/courses/{course_id}/assignments/{assignment_id}/submissions/self")),
        _gs_for_canvas_course(course_id))
    hits = _gs_match(gsc, a.get("name") or "")
    types = a.get("submission_types") or []
    left = a.get("allowed_attempts")
    req = [f"# {a.get('name')} ({_num(a.get('points_possible'))} pts)",
           f"Due {_t(a.get('due_at'))}" + (f"; locks {_t(a.get('lock_at'))}" if a.get("lock_at") else "")
           + f"; submit via {'Gradescope' if hits or 'external_tool' in types else ', '.join(types)}"
           + (f"; file types {a.get('allowed_extensions')}" if a.get("allowed_extensions") else "")
           + (f"; attempts {sub.get('attempt') or 0}/{left}" if left and left > 0 else ""),
           f"Status: Canvas {_sub_status(sub) or 'not submitted'}"
           + "".join(f"; Gradescope {_gs_status(r)} [gradescope:{r['gs_course']}:{r['assignment_id']}]" for r in hits)
           + (f"; {note}" if note else "")]
    if a.get("locked_for_user"):
        req.append(f"LOCKED: {a.get('lock_explanation')}")
    if re.search(r"\b(quiz|exam|test)\b", a.get("name") or "", re.I) or a.get("is_quiz_assignment"):
        req.append("This is a quiz/exam: it can't be completed or submitted for the user.")
    body = html_to_text(a.get("description")) if a.get("description") else "(no instructions text)"
    parts = req + ["\n## Instructions", body[:12000]]
    if a.get("rubric"):
        parts.append("\n## Rubric\n" + "\n".join(
            f"- {r.get('description')} ({_num(r.get('points'))}): " +
            "; ".join(f"{x.get('description')} {_num(x.get('points'))}" for x in r.get("ratings") or [])
            for r in a["rubric"]))
    budget = max_chars - sum(len(p) for p in parts)
    fids = []
    for u in extract_links(a.get("description") or ""):
        m = FILE_LINK_RE.search(u)
        if m and canvas.is_canvas_url(u) and m.group(2) not in fids:
            fids.append(m.group(2))

    mat_dir = downloader.root / "Assignments" / safe(f"{a.get('name')} ({course_id}-{assignment_id})")
    saved: list[str] = []

    def keep(name: str, data: bytes) -> None:
        if download_materials:
            mat_dir.mkdir(parents=True, exist_ok=True)
            p = mat_dir / safe(name)
            p.write_bytes(data)
            saved.append(str(p))

    async def ftext(fid):
        try:
            meta = await _file_meta(fid, course_id)
            if download_materials:
                data, _ct = await canvas.download(meta["url"])
                keep(meta.get("display_name") or fid, data)
            txt, _ = await _file_text(meta)
            return f"## File {meta.get('display_name')} (file {fid})", txt
        except Exception as e:  # noqa: BLE001
            return f"## File {fid}", f"unreadable: {str(e)[:100]}"

    async def gstext(r):
        try:
            title, fl = await gsmod.assignment_files(gs, r["gs_course"], r["assignment_id"])
            f = next((x for x in fl if x["kind"] == "assignment"), None)
            if not f:
                return None
            data = await gsmod.fetch_file(gs, f["url"])
            keep(f["name"], data)
            txt, _ = await asyncio.to_thread(extract_text, data, f["name"], "application/pdf")
            return f"## Gradescope assignment PDF (gradescope:{r['gs_course']}:{r['assignment_id']})", txt
        except Exception:  # noqa: BLE001
            return None
    extras = [x for x in await asyncio.gather(*(ftext(f) for f in fids[:4]), *(gstext(r) for r in hits[:1])) if x]
    for head, txt in extras:
        share = max(800, budget // max(1, len(extras)))
        parts.append(f"\n{head}\n{txt[:share]}" + (f"\n...[+{len(txt) - share} chars: read_file for the rest]"
                                                   if len(txt) > share else ""))
    if len(fids) > 4:
        parts.append(f"(+{len(fids) - 4} more linked files: {', '.join(fids[4:])})")
    if saved:
        parts.insert(3, "Saved materials: " + "; ".join(saved))
    return _out("\n".join(parts), limit=max_chars + 2000)


def _md_to_html(text: str) -> str:
    import html as _h
    out = []
    for ln in text.splitlines():
        m = re.match(r"^(#{1,3})\s+(.*)", ln)
        if m:
            out.append(f"<h{len(m.group(1))}>{_h.escape(m.group(2))}</h{len(m.group(1))}>")
        elif ln.strip():
            out.append(f"<p>{_h.escape(ln)}</p>")
    return "".join(out)


def _write_draft(path: Path, content: str) -> None:
    ext = path.suffix.lower()
    if ext == ".docx":
        import docx

        d = docx.Document()
        for ln in content.splitlines():
            m = re.match(r"^(#{1,3})\s+(.*)", ln)
            if m:
                d.add_heading(m.group(2), level=len(m.group(1)))
            else:
                d.add_paragraph(ln)
        d.save(str(path))
    elif ext == ".pdf":
        import pymupdf

        story = pymupdf.Story(_md_to_html(content), user_css="body{font-family:serif;font-size:11pt} p{margin:0 0 6pt 0}")
        writer = pymupdf.DocumentWriter(str(path))
        rect = pymupdf.paper_rect("letter")
        where = rect + (54, 54, -54, -54)
        more = True
        while more:
            dev = writer.begin_page(rect)
            more, _ = story.place(where)
            story.draw(dev)
            writer.end_page()
        writer.close()
    else:
        path.write_text(content, encoding="utf-8")


@tool(ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
async def save_draft(filename: str, content: str) -> str:
    """Save work you wrote for the user as a file on their computer (Downloads/Canvas/Drafts), ready to review
    or to submit with submit_assignment / gradescope_submit (pass the returned path). The extension picks the
    format: .docx, .pdf, .md, .txt, .py, etc. Lines starting with # become headings in .docx/.pdf. Changes
    nothing in Canvas or Gradescope."""
    name = safe(Path(filename).name) or "draft.md"
    if not Path(name).suffix:
        name += ".md"
    d = downloader.root / "Drafts"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    await asyncio.to_thread(_write_draft, p, content)
    return f"Saved {p} ({p.stat().st_size} bytes)"


# ---------------- writes (each gated by an on-screen confirmation) ----------------
async def _write(coro) -> str:
    try:
        return _out(_prune(await coro))
    except writes.Refused as e:
        return f"NOT DONE: {e}"
    except (CanvasError, gsmod.GSError, ValueError, OSError) as e:
        return f"FAILED (may be unchanged; verify before retrying): {e}"


@tool(WRITE, timeout=None)
async def submit_assignment(course_id: str, assignment_id: str, submission_type: str,
                            file_paths: list[str] | None = None, text_body: str | None = None,
                            url: str | None = None, comment: str | None = None,
                            allow_resubmit: bool = False) -> str:
    """Submit an assignment on Canvas, ONLY when the user asked. submission_type: online_upload (file_paths on
    this computer) | online_text_entry (text_body) | online_url (url). Checks the assignment, file types, dates,
    attempts and any existing submission, asks the user in a Yes/No dialog, submits, then verifies.
    Resubmitting needs allow_resubmit=true. Quizzes/exams are refused."""
    return await _write(writes.submit_assignment(canvas, course_id, assignment_id, submission_type, file_paths,
                                                 text_body, url, comment, allow_resubmit))


@tool(WRITE, timeout=None)
async def gradescope_submit(course_id: str, assignment_id: str, file_paths: list[str],
                            allow_resubmit: bool = False) -> str:
    """Submit local files to a Gradescope assignment, ONLY when the user asked. Checks dates and any existing
    submission, asks in a Yes/No dialog, submits, re-checks. Resubmitting needs allow_resubmit=true."""
    res = await _write(gsmod.submit(gs, course_id, assignment_id, file_paths, allow_resubmit))
    _gs_cache["assign"].pop(str(course_id), None)
    return res


@tool(WRITE, timeout=None)
async def upload_file(local_path: str, folder_path: str = "", group_id: str | None = None) -> str:
    """Upload a local file to your personal Canvas files (or a group's with group_id), after a Yes/No dialog.
    To turn in work use submit_assignment."""
    return await _write(writes.upload_file(canvas, local_path, folder_path, group_id))


@tool(WRITE, timeout=None)
async def send_message(recipients: list[str], subject: str, body: str, course_id: str | None = None,
                       group_conversation: bool = False) -> str:
    """Send a Canvas Inbox message as the user (ids from search_message_recipients), after a Yes/No dialog."""
    return await _write(writes.send_message(canvas, recipients, subject, body, course_id, group_conversation,
                                            recipient_names))


@tool(WRITE, timeout=None)
async def post_discussion_reply(course_id: str, topic_id: str, message: str,
                                reply_to_entry_id: str | None = None) -> str:
    """Reply in a course discussion (top level, or to reply_to_entry_id), after a Yes/No dialog."""
    return await _write(writes.post_discussion_reply(canvas, course_id, topic_id, message, reply_to_entry_id))


def run() -> None:
    mcp.run()
