"""Gradescope access (no official API): reads your own Gradescope pages with your signed-in session.

Reads are plain GETs. The one write (submitting files) follows the same rule as Canvas writes:
verify -> confirmation dialog on this computer -> submit -> re-check.
"""
from __future__ import annotations

import json
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from .config import get_secret
from .extract import extract_links, html_to_text

BASE = "https://www.gradescope.com"
HOST = "www.gradescope.com"


class GSError(Exception):
    pass


class Gradescope:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raw = get_secret("gradescope_session")
            if not raw:
                self._expired()
            cookies = httpx.Cookies()
            for k, v in json.loads(raw).items():
                cookies.set(k, v, domain=HOST)
            self._client = httpx.AsyncClient(cookies=cookies, follow_redirects=True,
                                             timeout=httpx.Timeout(25, connect=10),
                                             headers={"User-Agent": "Mozilla/5.0 canvas-mcp (personal use)",
                                                      "Accept": "text/html,application/xhtml+xml"})
        return self._client

    def _expired(self):
        self._client = None
        from .login import launch_login_window

        opened = launch_login_window("gradescope")
        raise GSError("Not signed in to Gradescope (or the session expired). " + (
            "A Gradescope sign-in window was opened on the user's computer; ask them to sign in, then retry."
            if opened else "Ask the user to finish signing in in the Gradescope window on their computer, then retry."))

    async def get(self, path: str) -> httpx.Response:
        url = path if path.startswith("http") else BASE + "/" + path.lstrip("/")
        if httpx.URL(url).host != HOST:
            raise GSError("Only www.gradescope.com URLs are allowed.")
        r = await self.client.get(url)
        if "/login" in str(r.url) or r.status_code == 401:
            self._expired()
        if r.status_code >= 400:
            raise GSError(f"Gradescope returned {r.status_code} for {url}")
        return r

    async def soup(self, path: str) -> BeautifulSoup:
        return BeautifulSoup((await self.get(path)).text, "html.parser")

    async def aclose(self):
        if self._client:
            await self._client.aclose()


# ---------------- parsing ----------------
def react_props(soup: BeautifulSoup) -> list[dict]:
    out = []
    for el in soup.find_all(attrs={"data-react-props": True}):
        try:
            out.append({"component": el.get("data-react-class"), "props": json.loads(el["data-react-props"])})
        except (json.JSONDecodeError, TypeError):
            pass
    return out


def parse_courses(soup: BeautifulSoup) -> list[dict]:
    courses = []
    for a in soup.find_all("a", class_="courseBox", href=True):
        m = re.search(r"/courses/(\d+)", a["href"])
        if not m:
            continue
        g = lambda c: (a.find(class_=c).get_text(" ", strip=True) if a.find(class_=c) else None)  # noqa: E731
        term = a.find_previous(class_="courseList--term")
        role = a.find_previous(class_="pageHeading")
        courses.append({"id": m.group(1), "short_name": g("courseBox--shortname"), "name": g("courseBox--name"),
                        "term": term.get_text(" ", strip=True) if term else None,
                        "assignments": g("courseBox--assignments"),
                        "section": role.get_text(" ", strip=True) if role else None})
    return courses


def parse_assignments(soup: BeautifulSoup, course_id: str) -> list[dict]:
    rows = []
    table = soup.find("table", id=re.compile("assignments")) or soup
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        if not cells or tr.find_parent("thead"):
            continue
        first = cells[0]
        a = first.find("a", href=True)
        btn = first.find("button", attrs={"data-assignment-id": True})
        name = first.get_text(" ", strip=True)
        aid = sid = None
        if a:
            m = re.search(r"/assignments/(\d+)(?:/submissions/(\d+))?", a["href"])
            if m:
                aid, sid = m.group(1), m.group(2)
        if btn:
            aid = aid or btn["data-assignment-id"]
        if not aid:
            continue
        status = tr.find(class_=re.compile("submissionStatus"))
        stxt = status.get_text(" ", strip=True) if status else ""
        sm = re.search(r"(-?\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", stxt or tr.get_text(" ", strip=True))
        rows.append({
            "assignment_id": aid, "name": name, "submission_id": sid,
            "score": float(sm.group(1)) if sm else None, "max_score": float(sm.group(2)) if sm else None,
            "status": status.get_text(" ", strip=True) if status else (cells[1].get_text(" ", strip=True) if len(cells) > 1 else None),
            "release_date": next((t.get("datetime") for t in tr.find_all("time") if "releaseDate" in " ".join(t.get("class", []))), None),
            "due_dates": [t.get("datetime") for t in tr.find_all("time") if "dueDate" in " ".join(t.get("class", []))],
            "can_submit": bool(btn), "template_url": btn.get("data-template-url") if btn else None,
            "url": f"{BASE}/courses/{course_id}/assignments/{aid}" + (f"/submissions/{sid}" if sid else ""),
        })
    return rows


def page_text(soup: BeautifulSoup, max_props_chars: int = 8000, max_text: int = 20000) -> dict:
    main = soup.find("main") or soup.find(id="main-content") or soup.body or soup
    props = react_props(soup)
    pj = json.dumps(props, ensure_ascii=False, default=str)
    return {"title": soup.title.get_text(strip=True) if soup.title else None,
            "text": html_to_text(str(main))[:max_text],
            "links": [l for l in extract_links(str(main)) if not l.startswith("#")][:100],
            "react_data": (props if len(pj) <= max_props_chars else pj[:max_props_chars] + "...[truncated]") or None}


def viewer_props(soup: BeautifulSoup) -> dict | None:
    el = soup.find(attrs={"data-react-class": "AssignmentSubmissionViewer"})
    try:
        return json.loads(el["data-react-props"]) if el else None
    except (json.JSONDecodeError, KeyError):
        return None


def _num(v):
    try:
        f = float(v)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return v


def summarize_submission(p: dict) -> dict:
    """Compact view of a graded submission: per-question score, applied rubric items and comments."""
    a, sub = p.get("assignment") or {}, p.get("assignment_submission") or {}
    qsub = {q.get("question_id"): q for q in p.get("question_submissions") or []}
    rub: dict = {}
    for r in p.get("rubric_items") or []:
        if r.get("present"):
            rub.setdefault(r.get("question_id"), []).append(f"{r.get('description')} ({_num(r.get('weight'))})")

    def key(q):
        return [int(x) if x.isdigit() else 0 for x in str(q.get("full_index") or "0").split(".")]
    lines = []
    for q in sorted(p.get("questions") or [], key=key):
        qs = qsub.get(q.get("id")) or {}
        head = f"{q.get('full_index')} {q.get('title') or ''}".strip()
        if q.get("type") == "QuestionGroup":
            lines.append(f"{head} (/{_num(q.get('weight'))})")
            continue
        sc = qs.get("score")
        line = f"  {head}: {_num(sc) if sc is not None else '-'}/{_num(q.get('weight'))}"
        if rub.get(q.get("id")):
            line += " | rubric: " + "; ".join(rub[q["id"]])
        notes = [e.get("comments") for e in qs.get("evaluations") or [] if e.get("comments")]
        notes += [x.get("content") for x in qs.get("annotations") or [] if x.get("content")]
        if notes:
            line += " | comments: " + " / ".join(str(n)[:300] for n in notes)
        lines.append(line)
    return {"assignment": a.get("title"), "score": f"{_num(sub.get('score'))}/{_num(a.get('total_points'))}"
            if sub.get("score") is not None else f"ungraded (out of {_num(a.get('total_points'))})",
            "late": sub.get("lateness_in_words"), "regrade_requests": len(p.get("regrade_requests") or []) or None,
            "questions": "\n".join(lines) or None}


async def assignment_files(gs: "Gradescope", course_id: str, assignment_id: str) -> tuple[str, list[dict]]:
    """(assignment title, [{kind, name, url}]) for the files you can get from a Gradescope assignment:
    the assignment/template PDF, your submitted files, and the graded copy."""
    soup = await gs.soup(f"/courses/{course_id}")
    row = {r["assignment_id"]: r for r in parse_assignments(soup, course_id)}.get(str(assignment_id))
    if not row:
        raise GSError("Assignment not found on your Gradescope course page.")
    title, out = row["name"], []
    tpl = row.get("template_url")
    page = None
    if not tpl or row.get("submission_id"):
        page = await gs.get(row["url"])
        m = re.search(r'data-template-url="([^"]+)"', page.text)
        tpl = tpl or (m and m.group(1).replace("&amp;", "&"))
    if tpl:
        out.append({"kind": "assignment", "name": f"{title}.pdf", "url": tpl})
    if row.get("submission_id") and page is not None:
        p = viewer_props(BeautifulSoup(page.text, "html.parser")) or {}
        if (p.get("pdf_attachment") or {}).get("url"):
            out.append({"kind": "submission", "name": f"{title} - my submission.pdf", "url": p["pdf_attachment"]["url"]})
        for tf in p.get("text_files") or []:
            u = (tf.get("file") or {}).get("url") if isinstance(tf.get("file"), dict) else tf.get("url")
            if u:
                out.append({"kind": "submission", "name": tf.get("filename") or Path(urlparse(u).path).name, "url": u})
        if (p.get("assignment_submission") or {}).get("score") is not None:
            out.append({"kind": "graded", "name": f"{title} - graded.pdf",
                        "url": BASE + (p.get("paths") or {}).get("graded_pdf_path", row["url"] + ".pdf")})
    return title, out


async def fetch_file(gs: "Gradescope", url: str) -> bytes:
    host = httpx.URL(url).host
    if host == HOST:
        return (await gs.get(url)).content
    if host.endswith(".amazonaws.com"):  # Gradescope's signed file links; no cookies sent
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60, connect=10)) as c:
            r = await c.get(url)
            if r.status_code >= 400:
                raise GSError(f"File link returned {r.status_code}; it may have expired, retry.")
            return r.content
    raise GSError("Only Gradescope file links are allowed.")


def _past(iso: str | None) -> bool:
    if not iso:
        return False
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")) < datetime.now(timezone.utc)
    except ValueError:
        return False


# ---------------- submit (gated) ----------------
async def submit(gs: Gradescope, course_id: str, assignment_id: str, file_paths: list[str],
                 allow_resubmit: bool) -> dict:
    from .writes import Refused, _check_paths, _fmt_time, confirm

    soup = await gs.soup(f"/courses/{course_id}")
    course_title = (soup.title.get_text(strip=True) if soup.title else course_id).replace(" | Gradescope", "")
    rows = {r["assignment_id"]: r for r in parse_assignments(soup, course_id)}
    row = rows.get(str(assignment_id))
    if not row:
        raise Refused("Assignment not found on your Gradescope course page.")
    name = row["name"]
    if re.search(r"\b(quiz|exam|midterm|final exam|test)\b", name, re.I):
        raise Refused(f"'{name}' looks like a quiz/exam. Automated quiz or exam submission is not supported.")
    dues = row["due_dates"]
    if dues and _past(dues[-1]):
        raise Refused(f"Submissions closed at {_fmt_time(dues[-1])}.")
    already = bool(row["submission_id"]) or (row["status"] or "").lower() not in ("", "no submission")
    if already and not allow_resubmit:
        raise Refused(f"You already submitted '{name}' (status: {row['status']}). Ask the user; only if they want "
                      "to resubmit, call again with allow_resubmit=true.")
    files = _check_paths(file_paths)
    late = bool(dues) and _past(dues[0])
    lines = ["SUBMIT ON GRADESCOPE ON YOUR BEHALF", "", f"Course: {course_title}", f"Assignment: {name}",
             f"Due: {_fmt_time(dues[0]) if dues else 'none'}" + (f"   Late due: {_fmt_time(dues[1])}" if len(dues) > 1 else ""),
             f"Current status: {row['status']}", "", "Files:",
             *[f"  - {f.name}  ({f.stat().st_size / 1e6:.2f} MB)  [{f.parent}]" for f in files]]
    if late:
        lines += ["", "WARNING: past the regular due date; this will be LATE."]
    if already:
        lines += ["", "WARNING: RESUBMISSION. This replaces your active Gradescope submission."]
    await confirm("Submit to Gradescope", lines)

    token_el = soup.find("meta", {"name": "csrf-token"})
    if not token_el:
        raise Refused("Could not read Gradescope's security token; nothing was submitted.")
    data = {"utf8": "✓", "authenticity_token": token_el["content"], "submission[method]": "upload"}
    up = [("submission[files][]", (f.name, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream"))
          for f in files]
    r = await gs.client.post(f"{BASE}/courses/{course_id}/assignments/{assignment_id}/submissions", data=data,
                             files=up, headers={"Referer": f"{BASE}/courses/{course_id}", "X-CSRF-Token": token_el["content"]})
    final = str(r.url)
    m = re.search(r"/submissions/(\d+)", final)
    after = {x["assignment_id"]: x for x in parse_assignments(await gs.soup(f"/courses/{course_id}"), course_id)}.get(str(assignment_id), {})
    ok = bool(m) and r.status_code < 400
    result = {"result": "SUBMITTED and verified on Gradescope" if ok else
              "Gradescope did not confirm the submission (it may be a PDF assignment that needs page selection, "
              "or submissions are closed). Check the assignment page.",
              "assignment": name, "submission_url": final, "status_now": after.get("status"),
              "http_status": r.status_code}
    if ok and "select_pages" in final:
        result["next_step"] = "Gradescope needs you to match pages to questions: open submission_url in your browser."
    return result
