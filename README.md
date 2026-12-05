# Canvas AI Plugin

Connect **Claude** or **ChatGPT** to your **Canvas LMS** and **Gradescope** account. Then ask in plain language:

- "What's due this week?" (Gradescope submissions are checked too, so turned-in work isn't reported as missing)
- "What's my grade in calculus?" (merges Canvas and Gradescope scores with the syllabus grading policy)
- "Summarize the lecture 5 slides", "Download everything from my chemistry course"
- "Download Extended Assignment 2 from Gradescope so we can work on it"
- "Submit my essay.pdf to the Week 3 assignment" (only after you click **Yes** in a pop-up on your computer)
- "Check what's new" on a schedule, then "work on the next open task": the plugin returns only the changes and
  the unfinished work, then everything needed for one assignment, then saves the draft for submitting

It runs on your own computer as an [MCP](https://modelcontextprotocol.io) server and uses the official Canvas API.
Your login stays in your system keychain, and nothing passes through a third-party server.

## Install

**Windows:** download [`Canvas AI Plugin Setup.exe`](../../raw/main/Canvas%20AI%20Plugin%20Setup.exe) and
double-click it. If SmartScreen warns, click *More info > Run anyway* (the app isn't code-signed).

**Mac / Linux** (or Windows without the .exe):

1. Download this repository: **Code > Download ZIP**, then unzip it.
2. Double-click the installer for your computer:

| Computer | Installer |
|---|---|
| Windows | `Install (Windows).cmd` |
| Mac | `Install (Mac).command` (first time: right-click > *Open* > *Open*) |
| Linux | `bash install-linux.sh` |

3. Answer the prompts:
   - **Canvas address**, e.g. `canvas.myschool.edu` or `myschool.instructure.com`.
   - **Sign in.** A browser window opens; log in as usual (SSO and Duo work). It closes by itself.
     If your school allows personal access tokens, you can paste one instead.
   - **Gradescope (optional).** Log in the same way: *School Credentials* and pick your school.
   - **Claude Desktop.** Canvas is added automatically. Quit Claude fully and reopen it.
   - **ChatGPT (optional).** See below.

The installer sets up its own Python in `~/.canvas_mcp` (using [uv](https://docs.astral.sh/uv/)), so you don't
need Python installed. You can delete the unzipped folder afterwards. To update, download the new version and run
the installer again.

## ChatGPT

ChatGPT reaches the plugin on your computer through OpenAI's **Secure MCP Tunnel**: an outbound connection only,
with no open ports and no public URL. You need a ChatGPT plan with **developer mode**.

1. Create a tunnel at <https://platform.openai.com/settings/organization/tunnels> and copy its id (`tunnel_...`).
2. Create an API key at <https://platform.openai.com/settings/organization/api-keys>.
3. Run the installer again and answer **yes** to ChatGPT (or run `python -m canvas_mcp chatgpt-setup` with the
   plugin's Python). Paste the tunnel id and key. The key goes into your keychain, never into a file.
4. In ChatGPT, turn on *Developer mode* (*Settings > Apps & Connectors > Advanced*). Then go to
   <https://chatgpt.com/plugins> and choose *+ > Add custom MCP server*. Set *Connection: Tunnel*, pick your
   tunnel, and set *Authentication: none*.
5. Say **yes** when setup offers to run the connector in the background. It then starts hidden whenever you sign in to
   your computer and restarts itself if it ever stops. (Otherwise use **Start Canvas for ChatGPT** on your Desktop.)
   Your computer must be on. Claude and ChatGPT run separately, so either can be used, restarted or closed without
   affecting the other, and both can be used at the same time.

## What the AI can do

| Tool | What it does |
|---|---|
| `list_courses`, `course_overview` | Courses (past and upcoming too), syllabus, modules, grading groups |
| `get_deadlines` | Upcoming and missing work, each with its Gradescope status |
| `get_grades`, `grade_report` | Scores with weights; `grade_report` adds Gradescope and the syllabus grading policy |
| `get_assignment`, `get_discussion` | Instructions, rubric, your submission, feedback; discussion threads |
| `files`, `read_file`, `read_url` | List and search files; read PDF, Word, PowerPoint, Excel, notebooks, images and links |
| `download` | Save a file, a course, every course, or a Gradescope assignment (PDF, submission, graded copy) |
| `gradescope_list`, `gradescope_submission`, `gradescope_get` | Gradescope courses, assignments, scores, rubric, comments |
| `open_tasks` | Only unfinished work (Canvas and Gradescope), soonest first |
| `whats_new` | Only what changed since the last check: new assignments, due-date changes, grades, announcements |
| `assignment_brief` | Everything needed to do one assignment: instructions, rubric, requirements, attached file text (can also save the files) |
| `save_draft` | Saves the AI's work as .docx, .pdf, .md or code in `Downloads/Canvas/Drafts`, ready to submit |
| `canvas_get` | Any other read-only Canvas API endpoint |
| `submit_assignment`, `gradescope_submit`, `upload_file`, `send_message`, `post_discussion_reply` | Writes, each after your **Yes** |

Downloads go to `~/Downloads/Canvas`. Outputs are compact by default to save tokens. Use `detail=true` on
`grade_report` and `get_grades` for every assignment, or `read_file` for full documents.

**Scheduled or agent use (e.g. ChatGPT tasks):** call `whats_new` periodically (it's tiny when nothing changed),
`open_tasks` for the to-do list, then `assignment_brief`, `save_draft` and `submit_assignment` / `gradescope_submit`.
Submitting still waits for your **Yes** on the computer, so nothing is turned in while you're away.

## Safety

- **Every write needs your click.** Before it submits, uploads or sends anything, the plugin checks the details
  (assignment, file types, deadline, attempts, any existing submission). It then shows a Yes/No dialog on your
  computer that the AI can't answer. **No** is the default, and the dialog cancels itself after 90 seconds.
  The result is checked again afterwards.
- A resubmission is refused unless you asked for one, and the dialog flags it.
- Quizzes and exams can't be taken or submitted, and in-progress quiz question endpoints are blocked.
- Reads only ever send GET requests. Your Canvas login is sent only to your Canvas site, and your Gradescope
  login only to Gradescope.

## Commands

Run these with the plugin's Python: `~/.canvas_mcp/venv/Scripts/python.exe` on Windows, or
`~/.canvas_mcp/venv/bin/python` on Mac and Linux.

```
python -m canvas_mcp check              is the Canvas sign-in working?
python -m canvas_mcp login              sign in to Canvas again
python -m canvas_mcp gradescope-login   sign in to Gradescope again
python -m canvas_mcp claude             re-register with Claude Desktop
python -m canvas_mcp chatgpt-setup      set up ChatGPT
python -m canvas_mcp chatgpt            run the ChatGPT connector (restarts itself if it stops)
python -m canvas_mcp chatgpt-autostart on|off   run it hidden in the background at login
```

When a session expires, the plugin opens the sign-in window by itself and the AI asks you to log in.

## Notes

- Some features are limited by your school. Areas hidden from students, LTI tools (Panopto, publisher sites) and
  quiz contents aren't available. Files hidden in the Files tab are still found through modules, pages and the
  syllabus.
- Gradescope has no public API. The plugin reads your own Gradescope pages with your login, and page changes on
  Gradescope's side can break this.
- Linux: confirmations use `zenity` (install it if it's missing), and logins are stored in the Secret Service
  keyring (GNOME Keyring or KWallet).
- To uninstall, delete `~/.canvas_mcp`, remove `canvas` from Claude Desktop's config, and delete the `canvas-mcp`
  entries from your keychain.
