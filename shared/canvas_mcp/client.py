"""Thin async wrapper around the Canvas REST API: auth, pagination, retries, errors."""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx

from .config import NotSignedIn, get_auth, load_settings

_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="([^"]+)"')


class CanvasError(Exception):
    def __init__(self, status: int, message: str, url: str = ""):
        self.status = status
        self.url = url
        super().__init__(f"Canvas API error {status}: {message}" + (f" ({url})" if url else ""))


def _explain(status: int, body: str) -> str:
    hints = {
        401: "unauthorized: the token is invalid/expired, or your account may not view this resource",
        403: "forbidden: Canvas or your institution does not allow your account to access this",
        404: "not found (or hidden from students)",
        422: "unprocessable: Canvas rejected the parameters",
    }
    short = body[:500].strip()
    return f"{hints.get(status, 'request failed')} | {short}"


class Canvas:
    def __init__(self) -> None:
        s = load_settings()
        self.base = s["base_url"]
        self.host = urlparse(self.base).netloc
        self._client: httpx.AsyncClient | None = None
        self._sem = asyncio.Semaphore(8)
        self._cache: dict[tuple, tuple[float, Any]] = {}  # short-lived GET cache: repeat questions are instant

    CACHE_TTL = 120.0

    def _cached(self, key: tuple) -> Any:
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < self.CACHE_TTL:
            return hit[1]
        return None

    def _store(self, key: tuple, value: Any) -> Any:
        if len(self._cache) > 500:
            self._cache.clear()
        self._cache[key] = (time.monotonic(), value)
        return value

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            if not self.base:
                raise CanvasError(0, "Canvas isn't set up yet. Run the installer again (or: python -m canvas_mcp setup).")
            try:
                mode, cred = get_auth()
            except NotSignedIn as e:
                from .login import launch_login_window
                launch_login_window()
                raise CanvasError(401, str(e)) from None
            self.mode = mode
            headers = {"Accept": "application/json+canvas-string-ids, application/json"}
            cookies = httpx.Cookies()
            if mode == "token":
                headers["Authorization"] = f"Bearer {cred}"
            else:  # browser session: cookies scoped to the Canvas host only
                for k, v in cred.items():
                    cookies.set(k, v, domain=self.host)
                self.csrf = unquote(cred.get("_csrf_token", ""))
            self._client = httpx.AsyncClient(
                headers=headers, cookies=cookies,
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,  # httpx drops Authorization on cross-host redirects; cookies are host-scoped
            )
        return self._client

    def _auth_expired(self) -> None:
        """Session cookie rejected: forget it, open the sign-in window, and tell the caller."""
        self._client = None
        if getattr(self, "mode", "") == "session":
            from .login import launch_login_window
            opened = launch_login_window()
            raise CanvasError(401, "Canvas sign-in expired. " + (
                "A sign-in window was opened on the user's computer; ask them to sign in, then retry."
                if opened else "Ask the user to finish signing in in the Canvas window on their computer, then retry."))

    # ---------- URL helpers ----------
    def api_url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            if urlparse(path).netloc != self.host:
                raise ValueError("Only URLs on your Canvas host can be called with the Canvas token.")
            return path
        path = "/" + path.lstrip("/")
        if not path.startswith("/api/"):
            path = "/api/v1" + path
        return self.base + path

    def is_canvas_url(self, url: str) -> bool:
        p = urlparse(url)
        return p.netloc == self.host or (not p.netloc and url.startswith("/"))

    # ---------- core request ----------
    async def request(self, method: str, url: str, *, retries: int = 3, **kw) -> httpx.Response:
        if not url.startswith("http"):
            url = self.api_url(url)
        if urlparse(url).netloc != self.host:
            raise ValueError("Refusing to send Canvas credentials to a non-Canvas host")
        delay = 0.5
        for attempt in range(retries + 1):
            async with self._sem:
                try:
                    if method != "GET" and getattr(self, "csrf", ""):
                        kw.setdefault("headers", {})["X-CSRF-Token"] = self.csrf
                    r = await self.client.request(method, url, **kw)
                except (httpx.TransportError,) as e:
                    if attempt == retries:
                        raise CanvasError(0, f"network error: {e}", url)
                    await asyncio.sleep(delay)
                    delay *= 2
                    continue
            rate_limited = r.status_code == 429 or (r.status_code == 403 and "rate limit" in r.text.lower())
            if (rate_limited or r.status_code >= 500) and attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 401 and getattr(self, "mode", "") == "session" and                     ("user authorization required" in r.text.lower() or "invalid access token" in r.text.lower()):
                self._auth_expired()
            if r.status_code >= 400:
                raise CanvasError(r.status_code, _explain(r.status_code, r.text), url)
            return r
        raise CanvasError(0, "exhausted retries", url)

    async def get(self, path: str, params: Any = None) -> Any:
        key = ("one", path, tuple(_params(params)))
        hit = self._cached(key)
        if hit is not None:
            return hit
        r = await self.request("GET", path, params=_params(params))
        return self._store(key, _json_or_text(r))

    async def get_all(self, path: str, params: Any = None, max_items: int | None = None) -> Any:
        """GET following Canvas `Link: rel="next"` pagination. Returns a list (or the object if not a list)."""
        params = _params(params)
        if not any(k == "per_page" for k, _ in params):
            params.append(("per_page", "100"))
        key = ("all", path, tuple(params), max_items)
        hit = self._cached(key)
        if hit is not None:
            return hit
        r = await self.request("GET", path, params=params)
        data = _json_or_text(r)
        if not isinstance(data, list):
            return self._store(key, data)
        out = list(data)
        nxt = _next_link(r)
        while nxt and (max_items is None or len(out) < max_items):
            r = await self.request("GET", nxt)
            out.extend(_json_or_text(r) or [])
            nxt = _next_link(r)
        return self._store(key, out[:max_items] if max_items else out)

    async def post(self, path: str, data: Any = None, json: Any = None) -> Any:
        self._cache.clear()  # anything may have changed
        r = await self.request("POST", path, data=data, json=json, retries=0)
        return _json_or_text(r)

    async def download(self, url: str) -> tuple[bytes, str]:
        """Download bytes from a Canvas file URL (auth only sent to Canvas host)."""
        if self.is_canvas_url(url):
            r = await self.request("GET", url if url.startswith("http") else urljoin(self.base, url))
        else:
            r = await self.fetch_external(url)
        return r.content, r.headers.get("content-type", "")

    async def fetch_external(self, url: str) -> httpx.Response:
        """Unauthenticated GET for public non-Canvas links."""
        async with httpx.AsyncClient(follow_redirects=True, timeout=45.0, headers={"User-Agent": "canvas-mcp/1.0"}) as c:
            r = await c.get(url)
            if r.status_code >= 400:
                raise CanvasError(r.status_code, _explain(r.status_code, r.text), url)
            return r

    async def aclose(self) -> None:
        if self._client:
            await self._client.aclose()


def _params(params: Any) -> list[tuple[str, str]]:
    """Accept dict (values may be lists -> repeated keys, Canvas 'include[]' style) or list of pairs."""
    if not params:
        return []
    if isinstance(params, list):
        return [(str(k), str(v)) for k, v in params]
    out: list[tuple[str, str]] = []
    for k, v in params.items():
        if isinstance(v, (list, tuple)):
            key = k if k.endswith("[]") else k + "[]"
            out.extend((key, _s(x)) for x in v)
        elif v is not None:
            out.append((k, _s(v)))
    return out


def _s(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _next_link(r: httpx.Response) -> str | None:
    for url, rel in _LINK_RE.findall(r.headers.get("link", "")):
        if rel == "next":
            return url
    return None


def _json_or_text(r: httpx.Response) -> Any:
    if not r.content:
        return None
    ct = r.headers.get("content-type", "")
    if "json" in ct:
        txt = r.text
        if txt.startswith("while(1);"):
            txt = txt[len("while(1);"):]
        import json

        return json.loads(txt)
    return r.text
