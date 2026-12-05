# Claude Desktop

The installer adds Canvas to Claude Desktop for you. Afterwards, quit Claude fully (tray or menu-bar icon >
**Quit**) and reopen it. Canvas then appears under the tools/connectors button in a chat.

To register it again, for example after reinstalling Claude, run:

```
~/.canvas_mcp/venv/Scripts/python.exe -m canvas_mcp claude      (Windows)
~/.canvas_mcp/venv/bin/python -m canvas_mcp claude              (Mac / Linux)
```

This writes this entry into `claude_desktop_config.json` (a backup is made first):

```json
"mcpServers": { "canvas": { "command": "<plugin python>", "args": ["-m", "canvas_mcp"] } }
```
