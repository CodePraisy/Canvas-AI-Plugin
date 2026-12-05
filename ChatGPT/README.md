# ChatGPT

ChatGPT connects to the plugin on your computer through OpenAI's
[Secure MCP Tunnel](https://github.com/openai/tunnel-client). The tunnel client makes an outbound connection
to OpenAI and starts the plugin locally, so there are no open ports and no public URL.

Setup: the installer's ChatGPT step, or `python -m canvas_mcp chatgpt-setup`. You need:

1. A tunnel id from <https://platform.openai.com/settings/organization/tunnels>
2. An API key from <https://platform.openai.com/settings/organization/api-keys>. It's stored in your keychain.

Setup downloads OpenAI's `tunnel-client` from its GitHub releases, verifies the SHA-256 checksum, and saves it
to `~/.canvas_mcp/bin`. It also puts a **Start Canvas for ChatGPT** launcher on your Desktop.

In ChatGPT, turn on *Developer mode* (*Settings > Apps & Connectors > Advanced*). Then go to
<https://chatgpt.com/plugins> and choose *+ > Add custom MCP server*. Set *Connection: Tunnel*, pick your tunnel,
and set *Authentication: none*.

If you said yes to running it in the background, it starts hidden at login (Windows Startup folder, macOS LaunchAgent,
Linux autostart), restarts itself if it stops, and logs to `~/.canvas_mcp/chatgpt-connector.log`. Turn that on or off
with `python -m canvas_mcp chatgpt-autostart on|off`. Otherwise keep the launcher window open while you use ChatGPT.
Starting it twice is harmless: a second copy sees the first and exits. Status page: <http://127.0.0.1:8765/ui>.
