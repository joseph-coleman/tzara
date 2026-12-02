# Copyright (C) 2026 Joseph E. Coleman
# This file is part of Tzara, licensed under the GNU Affero General
# Public License v3.0 or later. See LICENSE.txt.
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Guarded fetch of a public web page, for the editor's smart paste.

The server container shares a docker network with redis, postgres and the
jupyter servers, so a pasted URL must not reach them. Every hop (the URL and
each redirect) is resolved and refused unless ALL of its addresses are public.

The connected peer address is checked again before the response is read. That
check runs after the request was sent: a DNS-rebinding host can still receive
one GET, but its response is never read or returned. It is skipped when the
transport reports no peer (test transports).

Bounded on every axis: http/https only, no credentials in the URL, a redirect
cap, a wall-clock timeout, a byte cap, and HTML/plain-text responses only.
Proxy environment variables are ignored: a proxy would be the peer we verify,
not the destination.

The pure helpers (bare_url, markdown_link, is_junk_title, is_public_ip,
extract_page) are top-level so app/.test can exercise them without a network.
"""

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

MAX_BYTES = 1_000_000
TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 5
# Page text handed to the summarizer; the head of an article carries its point.
MAX_TEXT_CHARS = 12_000
_USER_AGENT = "Mozilla/5.0 (compatible; TzaraPaste/1.0)"
_HTML_TYPES = ("text/html", "application/xhtml+xml", "text/plain")


class FetchError(Exception):
    """A fetch that was refused or failed; the message is safe to show the user."""


@dataclass(frozen=True)
class Page:
    url: str      # final URL, after redirects
    title: str
    text: str


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

_BARE_URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)


def bare_url(text: str) -> str | None:
    """The URL when `text` is nothing but one http(s) URL (surrounding whitespace
    aside), else None."""
    t = (text or "").strip()
    return t if _BARE_URL_RE.match(t) else None


def markdown_link(title: str, url: str) -> str:
    """`[title](url)` safe to drop into a document: brackets in the title are
    escaped and the characters that would end the destination early are
    percent-encoded."""
    label = re.sub(r"\s+", " ", title or "").strip() or url
    label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    dest = (url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
               .replace("<", "%3C").replace(">", "%3E"))
    return f"[{label}]({dest})"


# Titles a bot-check or error page serves in place of the real one. Matched as a
# prefix so a real title that merely mentions one of these words isn't caught.
_JUNK_TITLE_PREFIXES = (
    "just a moment", "attention required", "access denied", "access to this page",
    "are you a robot", "robot or human", "verify you are human",
    "verifying you are human", "checking your browser", "security check",
    "ddos protection", "request blocked", "please enable javascript",
    "enable javascript", "403 forbidden", "error 403", "error 404",
    "404 not found", "page not found", "too many requests",
)


def is_junk_title(title: str) -> bool:
    """True for the title of a bot-check, block or error page, whose text is not
    the page the user meant."""
    t = re.sub(r"\s+", " ", title or "").strip().lower()
    return bool(t) and t.startswith(_JUNK_TITLE_PREFIXES)


def is_public_ip(ip: str) -> bool:
    """True only for a globally routable unicast address. Private, loopback,
    link-local, CGNAT, reserved, multicast and unspecified ranges are all refused;
    an IPv4-mapped IPv6 address is judged as the IPv4 address it wraps."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe",
              "nav", "footer", "aside", "form", "button"}
_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "section", "article", "main",
               "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "ul", "ol"}


class _PageParser(HTMLParser):
    """Title plus readable text. Prefers the <article>/<main> text when there is
    a substantial amount; navigation, footers and scripts are dropped."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.og_title = ""
        self._in_title = False
        self._skip = 0
        self._main = 0
        self._all: list[str] = []
        self._article: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            a = {k: (v or "") for k, v in attrs}
            if a.get("property", "").lower() == "og:title" and not self.og_title:
                self.og_title = a.get("content", "")
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in ("article", "main"):
            self._main += 1
        if tag in _BLOCK_TAGS:
            self._emit("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in ("article", "main") and self._main:
            self._main -= 1
        if tag in _BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        else:
            self._emit(data)

    def _emit(self, s):
        if self._skip:
            return
        self._all.append(s)
        if self._main:
            self._article.append(s)

    @staticmethod
    def _tidy(parts: list[str]) -> str:
        text = "".join(parts)
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r" ?\n ?", "\n", text)
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    def result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", self.og_title or self.title).strip()
        article = self._tidy(self._article)
        text = article if len(article) >= 200 else self._tidy(self._all)
        return title, text[:MAX_TEXT_CHARS]


def extract_page(markup: str) -> tuple[str, str]:
    """(title, readable text) from an HTML document. Plain text passes through."""
    parser = _PageParser()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:
        pass  # malformed markup: keep whatever was collected
    return parser.result()


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


async def _resolve(host: str, port: int) -> list[str]:
    """Every address `host` resolves to. A seam for tests."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise FetchError(f"Could not resolve {host}.") from None
    return [i[4][0] for i in infos]


async def _check_destination(url: str) -> None:
    """Raise FetchError unless `url` is http(s), credential-free, and resolves
    only to public addresses."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise FetchError("Only http and https URLs can be fetched.")
    if parts.username or parts.password:
        raise FetchError("URLs with embedded credentials are not fetched.")
    host = parts.hostname
    if not host:
        raise FetchError("The URL has no host.")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    ips = await _resolve(host, port)
    if not ips or not all(is_public_ip(ip) for ip in ips):
        raise FetchError("That address is not a public web host.")


def _peer_ip(response: httpx.Response) -> str | None:
    stream = response.extensions.get("network_stream")
    addr = stream.get_extra_info("server_addr") if stream else None
    return addr[0] if addr else None


async def fetch_page(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> Page:
    """Fetch `url` and return its title and readable text. Raises FetchError,
    including for a bot-check or error page.
    `transport` replaces the network in tests."""
    async with httpx.AsyncClient(
        transport=transport, follow_redirects=False, trust_env=False,
        timeout=httpx.Timeout(TIMEOUT_SECONDS),
        headers={"User-Agent": _USER_AGENT, "Accept": "text/html,text/plain;q=0.8"},
    ) as client:
        try:
            return await asyncio.wait_for(_follow(client, url), TIMEOUT_SECONDS * 2)
        except asyncio.TimeoutError:
            raise FetchError("The page took too long to respond.") from None
        except httpx.HTTPError as e:
            raise FetchError(f"The page could not be fetched ({type(e).__name__}).") from None


async def _follow(client: httpx.AsyncClient, url: str) -> Page:
    for _ in range(MAX_REDIRECTS + 1):
        await _check_destination(url)
        async with client.stream("GET", url) as resp:
            peer = _peer_ip(resp)
            if peer is not None and not is_public_ip(peer):
                raise FetchError("That address is not a public web host.")

            if resp.is_redirect:
                location = resp.headers.get("location")
                if not location:
                    raise FetchError("The page redirected without a destination.")
                url = urljoin(url, location)
                continue
            if resp.status_code >= 400:
                raise FetchError(f"The page returned HTTP {resp.status_code}.")

            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype not in _HTML_TYPES:
                raise FetchError(f"Not a web page ({ctype or 'unknown type'}).")

            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    break   # the head of a long page is enough for title + summary
            try:
                markup = bytes(body[:MAX_BYTES]).decode(resp.encoding or "utf-8", "replace")
            except LookupError:   # a server naming a charset Python doesn't know
                markup = bytes(body[:MAX_BYTES]).decode("utf-8", "replace")
            title, text = (("", markup[:MAX_TEXT_CHARS].strip())
                           if ctype == "text/plain" else extract_page(markup))
            if is_junk_title(title):
                raise FetchError("The site answered with a bot-check or error page, "
                                 "so it can't be read.")
            return Page(url=url, title=title, text=text)
    raise FetchError("Too many redirects.")
