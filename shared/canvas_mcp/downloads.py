"""Bulk downloading (single files, whole courses, everything) as background jobs."""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from pathlib import Path

from .client import Canvas, CanvasError
from .extract import extract_links, html_to_text

FILE_LINK_RE = re.compile(r"/(?:courses/(\d+)/|users/\d+/|groups/\d+/)?files/(\d+)")
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe(name: str, maxlen: int = 120) -> str:
    name = _BAD.sub("_", str(name)).strip().rstrip(".")
    return (name or "untitled")[:maxlen]


class Job:
    def __init__(self, kind: str, dest: Path):
        self.id = uuid.uuid4().hex[:8]
        self.kind = kind
        self.dest = dest
        self.status = "running"
        self.started = time.time()
        self.downloaded = 0
        self.skipped = 0
        self.bytes = 0
        self.notes: list[str] = []
        self.errors: list[str] = []
        self.current = ""
        self.task: asyncio.Task | None = None

    def summary(self) -> dict:
        return {
            "job_id": self.id, "kind": self.kind, "status": self.status, "destination": str(self.dest),
            "files_downloaded": self.downloaded, "files_skipped_existing": self.skipped,
            "megabytes": round(self.bytes / 1e6, 1), "elapsed_s": round(time.time() - self.started),
            "current": self.current, "notes": self.notes[-20:], "errors": self.errors[:40],
            "error_count": len(self.errors),
        }


class Downloader:
    def __init__(self, canvas: Canvas, root: Path):
        self.c = canvas
        self.root = root
        self.jobs: dict[str, Job] = {}

    # ---------- public ----------
    def start(self, kind: str, coro_factory, dest: Path) -> Job:
        job = Job(kind, dest)
        self.jobs[job.id] = job

        async def runner():
            try:
                await coro_factory(job)
                job.status = "done"
            except Exception as e:  # noqa: BLE001
                job.status = "failed"
                job.errors.append(f"fatal: {e}")
            job.current = ""

        job.task = asyncio.get_running_loop().create_task(runner())
        return job

    async def course_dir(self, course: dict) -> Path:
        term = (course.get("term") or {}).get("name") or "No term"
        label = course.get("course_code") or course.get("name") or f"course_{course['id']}"
        return self.root / safe(term) / safe(f"{label} ({course['id']})")

    async def save_file(self, job: Job | None, f: dict, folder: Path) -> Path | None:
        if f.get("locked_for_user") or not f.get("url"):
            if job:
                job.errors.append(f"locked/unavailable: {f.get('display_name')} ({f.get('id')})")
            return None
        name = safe(f.get("display_name") or f.get("filename") or str(f["id"]), 180)
        path = folder / name
        if path.exists() and f.get("size") and path.stat().st_size == f["size"]:
            if job:
                job.skipped += 1
            return path
        folder.mkdir(parents=True, exist_ok=True)
        if job:
            job.current = name
        data, _ = await self.c.download(f["url"])
        path.write_bytes(data)
        if job:
            job.downloaded += 1
            job.bytes += len(data)
        return path

    # ---------- course ----------
    async def download_course(self, job: Job, course_id: str, include_content: bool = True) -> None:
        course = await self.c.get(f"/courses/{course_id}", {"include": ["term", "syllabus_body"]})
        cdir = await self.course_dir(course)
        got: set[str] = set()

        # 1) The Files area (may be hidden from students in some courses)
        try:
            folders = await self.c.get_all(f"/courses/{course_id}/folders")
            fpath = {str(fd["id"]): fd.get("full_name", "") for fd in folders}
            files = await self.c.get_all(f"/courses/{course_id}/files")
            for f in files:
                rel = fpath.get(str(f.get("folder_id")), "course files")
                rel = rel.split("/", 1)[1] if "/" in rel else ""
                sub = cdir.joinpath("files", *[safe(p) for p in rel.split("/") if p])
                await self._try(job, self.save_file(job, f, sub))
                got.add(str(f["id"]))
        except CanvasError as e:
            job.notes.append(f"{course.get('course_code')}: Files tab not accessible ({e.status}); using module/page links instead")

        # 2) Content: syllabus, pages, assignments, announcements, discussions, modules (+ files they link to)
        linked: set[str] = set()
        html_blobs: list[str] = [course.get("syllabus_body") or ""]
        if include_content:
            cont = cdir / "content"
            cont.mkdir(parents=True, exist_ok=True)
            if course.get("syllabus_body"):
                (cont / "syllabus.md").write_text(html_to_text(course["syllabus_body"]), encoding="utf-8")

            pages = await self._safe_list(job, f"/courses/{course_id}/pages")
            for p in pages:
                try:
                    full = await self.c.get(f"/courses/{course_id}/pages/{p['url']}")
                    html_blobs.append(full.get("body") or "")
                    (cont / "pages").mkdir(exist_ok=True)
                    (cont / "pages" / f"{safe(p['title'])}.md").write_text(
                        f"# {p['title']}\n\n{html_to_text(full.get('body'))}", encoding="utf-8")
                except CanvasError as e:
                    job.errors.append(f"page {p.get('title')}: {e}")

            assigns = await self._safe_list(job, f"/courses/{course_id}/assignments", {"include": ["submission"]})
            if assigns:
                (cont / "assignments").mkdir(exist_ok=True)
            for a in assigns:
                html_blobs.append(a.get("description") or "")
                sub = a.get("submission") or {}
                (cont / "assignments" / f"{safe(a['name'])}.md").write_text(
                    f"# {a['name']}\nDue: {a.get('due_at')}\nPoints: {a.get('points_possible')}\n"
                    f"Submission types: {', '.join(a.get('submission_types') or [])}\n"
                    f"My score: {sub.get('score')}  Grade: {sub.get('grade')}  State: {sub.get('workflow_state')}\n"
                    f"URL: {a.get('html_url')}\n\n{html_to_text(a.get('description'))}", encoding="utf-8")

            for kind, params in (("announcements", {"only_announcements": "true"}), ("discussions", {})):
                topics = await self._safe_list(job, f"/courses/{course_id}/discussion_topics", params)
                if topics:
                    lines = []
                    for t in topics:
                        html_blobs.append(t.get("message") or "")
                        lines.append(f"## {t.get('title')}\nPosted: {t.get('posted_at')} by "
                                     f"{(t.get('author') or {}).get('display_name')}\n\n{html_to_text(t.get('message'))}\n")
                    (cont / f"{kind}.md").write_text("\n".join(lines), encoding="utf-8")

            modules = await self._safe_list(job, f"/courses/{course_id}/modules", {"include": ["items"]})
            if modules:
                lines = []
                for m in modules:
                    lines.append(f"## {m.get('name')}")
                    for it in m.get("items") or []:
                        lines.append(f"- [{it.get('type')}] {it.get('title')} {it.get('html_url') or it.get('external_url') or ''}")
                        if it.get("type") == "File" and it.get("content_id"):
                            linked.add(str(it["content_id"]))
                (cont / "modules.md").write_text("\n".join(lines), encoding="utf-8")

        for html in html_blobs:
            for u in extract_links(html):
                m = FILE_LINK_RE.search(u)
                if m and self.c.is_canvas_url(u):
                    linked.add(m.group(2))

        # 3) Files only reachable through modules/pages/syllabus links
        for fid in sorted(linked - got):
            try:
                f = await self.c.get(f"/courses/{course_id}/files/{fid}")
            except CanvasError:
                try:
                    f = await self.c.get(f"/files/{fid}")
                except CanvasError as e:
                    job.errors.append(f"linked file {fid}: {e}")
                    continue
            await self._try(job, self.save_file(job, f, cdir / "files" / "_linked"))

    async def _safe_list(self, job: Job, path: str, params=None) -> list:
        try:
            r = await self.c.get_all(path, params)
            return r if isinstance(r, list) else []
        except CanvasError as e:
            if e.status not in (401, 403, 404):
                job.errors.append(f"{path}: {e}")
            return []

    async def _try(self, job: Job, coro) -> None:
        try:
            await coro
        except Exception as e:  # noqa: BLE001
            job.errors.append(str(e)[:300])
