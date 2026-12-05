"""End-to-end test against your own account, over stdio exactly as Claude / ChatGPT run the server.

    python shared/smoke_test.py

Writes run in test mode (CANVAS_MCP_CONFIRM=deny): the confirmation gate always declines, so nothing is changed.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import time

from mcp import Client
from mcp.client.stdio import StdioServerParameters

TIMEOUT_S = 100


def text_of(res) -> str:
    return "\n".join(getattr(c, "text", "[image]") for c in res.content)


async def main() -> int:
    params = StdioServerParameters(command=sys.executable, args=["-m", "canvas_mcp"],
                                   env={**os.environ, "CANVAS_MCP_CONFIRM": "deny"})
    fails = 0
    async with Client(params) as cl:
        tools = {t.name for t in (await cl.list_tools()).tools}
        print(f"{len(tools)} tools: {', '.join(sorted(tools))}")

        async def call(name, args, expect_ok=True, show=200):
            nonlocal fails
            t = time.time()
            res = await cl.call_tool(name, args)
            txt = text_of(res)
            bad = res.is_error or bool(re.match(r"(ERROR|TIMEOUT)", txt))
            ok = (not bad) if expect_ok else txt.startswith("NOT DONE")
            fails += not ok
            print(f"[{'ok' if ok else 'FAIL'}] {name}({args}) {time.time() - t:.1f}s {len(txt)} chars: "
                  f"{txt[:show].replace(chr(10), ' / ')}")
            return txt

        courses = await call("list_courses", {})
        current = [ln.split(" | ")[0] for ln in courses.splitlines() if ln.endswith("| current")]
        cid = current[0] if current else courses.splitlines()[2].split(" | ")[0]
        await call("get_deadlines", {})
        await call("open_tasks", {})
        await call("whats_new", {"mark_seen": False})
        await call("get_grades", {})
        await call("get_grades", {"course_id": cid})
        await call("course_overview", {"course_id": cid})
        await call("grade_report", {"course_id": cid})
        files = await call("files", {"course_id": cid})
        await call("files", {"query": "syllabus"})
        fid = next(iter(re.findall(r"^(\d+) ", files, re.M)), None)
        if fid:
            await call("read_file", {"file": fid, "max_chars": 500})
        await call("canvas_get", {"path": "/users/self/todo"})
        await call("read_url", {"url": f"/courses/{cid}/modules"})
        await call("download", {"target": "status"})
        assigns = await call("canvas_get", {"path": f"/courses/{cid}/assignments", "fields": ["id", "name"],
                                            "max_items": 5})
        aid = next(iter(re.findall(r'"id":"?(\d+)', assigns)), None)
        if aid:
            await call("get_assignment", {"course_id": cid, "assignment_id": aid})
            await call("assignment_brief", {"course_id": cid, "assignment_id": aid, "max_chars": 3000})
            await call("submit_assignment", {"course_id": cid, "assignment_id": aid, "submission_type": "online_text_entry",
                                             "text_body": "smoke test"}, expect_ok=False)
        gsl = await call("gradescope_list", {})
        if "Not signed in" not in gsl and gsl.count("\n") >= 1:
            await call("gradescope_list", {"course_id": gsl.splitlines()[1].split(" | ")[0]})
        await call("send_message", {"recipients": ["1"], "subject": "x", "body": "x"}, expect_ok=False)
    print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
