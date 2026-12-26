#!/usr/bin/python3
"""Prints the text of one public web page as JSON; its address comes on standard input. See docs/web-reader.md.

Whoever names the address and whoever wrote the page may both be hostile: an address is checked after the name
is resolved, the connection goes to the very address that was checked, and every redirect starts from the beginning.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import unicodedata
import zlib
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import quote, urljoin

MAX_URL = 2048
MAX_BYTES = 2_000_000
MAX_TEXT = 40_000
MAX_TITLE = 300
MAX_REDIRECTS = 5
MAX_ADDRESSES = 3
SECONDS = 20
PORTS = {"http": 80, "https": 443}

# Beside what the standard library calls global, which differs between its versions and includes multicast.
NOT_PUBLIC = [ipaddress.ip_network(network) for network in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3",
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")]
# Mapped, translated, link-local, unique local and multicast addresses all lie outside it.
UNICAST_V6 = ipaddress.ip_network("2000::/3")

HTML = {"text/html", "application/xhtml+xml"}
PLAIN = re.compile(r"text/(plain|markdown|x-markdown|json)|application/(json|[a-z0-9.-]+\+json)")
CHARSET = re.compile(r"utf-?8|us-ascii|iso-8859-[0-9]{1,2}|windows-125[0-8]|koi8-[ru]|shift_jis|euc-(jp|kr)|gb2312|gbk|gb18030|big5|utf-16(le|be)?")
# They show nothing, and are no control or format characters.
INVISIBLE = {chr(code) for start, end in ((0x34F, 0x34F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2800, 0x2800), (0x3164, 0x3164),
                                          (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xE0100, 0xE01EF)) for code in range(start, end + 1)}

SKIPPED = {"script", "style", "noscript", "template", "svg", "iframe", "object", "canvas", "nav", "footer", "select", "button"}
LINES = {"address", "article", "aside", "br", "dd", "details", "div", "dt", "fieldset", "figcaption", "figure", "form", "header", "hr", "li", "main",
         "section", "summary", "tr"}
PARAGRAPHS = {"blockquote", "dl", "h1", "h2", "h3", "h4", "h5", "h6", "ol", "p", "pre", "table", "ul"}

# One text for every reason, so that nobody learns which names exist at home.
NO_PUBLIC_ADDRESS = "the name does not lead to a public address"


class Refused(Exception):
    """A page that is not read; its text goes to the caller."""


class Target(NamedTuple):
    scheme: str
    host: str
    port: int
    path: str

    @property
    def site(self) -> str:
        return self.host if self.port == PORTS[self.scheme] else f"{self.host}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.site}{self.path}"


def clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    strange = {letter for letter in set(text) - {"\n", "\t"}
               if unicodedata.category(letter)[0] == "C" or unicodedata.category(letter) in ("Zl", "Zp") or letter in INVISIBLE}
    return text.translate({ord(letter): "\n" if letter.isspace() else None for letter in strange})


def is_public(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.is_global and (address.version == 4 or address in UNICAST_V6) and not any(address in network for network in NOT_PUBLIC)


def parse(url: str) -> Target:
    if len(url.encode("utf-8", "surrogatepass")) > MAX_URL:
        raise Refused(f"the address is longer than {MAX_URL} bytes")
    if clean(url) != url or re.search(r"[\s\\]", url):
        raise Refused("the address holds a space, a backslash or a character that cannot be seen")
    match = re.fullmatch(r"(https?)://([^/?#]+)([^#]*)(?:#.*)?", url, re.IGNORECASE)
    if not match:
        raise Refused("only a complete http or https address can be read")
    scheme, authority = match[1].lower(), match[2]
    if "@" in authority:
        raise Refused("an address with a user name or a password is not read")
    if authority.startswith("["):
        raise Refused("an IPv6 address is not read")
    name, _, port = authority.partition(":")
    port = port or str(PORTS[scheme])
    if not re.fullmatch(r"[0-9]{1,5}", port, re.ASCII) or int(port) not in PORTS.values():
        raise Refused("only the ports 80 and 443 are read")
    try:
        host = name.encode("idna").decode("ascii").lower().removesuffix(".")
    except UnicodeError:
        raise Refused("the host name is malformed") from None
    if not re.fullmatch(r"(?=.{1,253}$)[a-z0-9_][a-z0-9_-]{0,62}(\.[a-z0-9_][a-z0-9_-]{0,62})*", host):
        raise Refused("the host name is malformed")
    # The resolver would take a decimal, hexadecimal, octal or short form of an address as well.
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rpartition(".")[2]):
        if not is_public(host):
            raise Refused(NO_PUBLIC_ADDRESS)
    elif "." not in host:
        raise Refused(NO_PUBLIC_ADDRESS)
    path = match[3] if match[3].startswith("/") else f"/{match[3]}"
    return Target(scheme, host, int(port), quote(path, safe="%/?:@!$&'()*+,;=~[]"))


def resolve(host: str) -> list[str]:
    # The dot at the end keeps the resolver from trying the name inside a search domain.
    return [entry[4][0] for entry in socket.getaddrinfo(f"{host}.", None, type=socket.SOCK_STREAM)]


def connect(address: str, port: int, seconds: float) -> socket.socket:
    link = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        link.settimeout(seconds)
        link.connect((address, port))
    except BaseException:
        link.close()
        raise
    return link


class Page(HTMLParser):
    """Keeps the text of a page, with line breaks where a browser shows them, and leaves out scripts and navigation."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self.skipped, self.depth = "", 0
        self.titled = self.kept = False
        self.fresh = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.skipped:
            self.depth += tag == self.skipped
            return
        self.titled = tag == "title" and not self.title
        if tag in SKIPPED:
            self.skipped, self.depth = tag, 1
            return
        self.line(tag)
        if tag == "pre":
            self.kept = True
        elif tag == "li":
            self.parts.append("- ")
        elif re.fullmatch("h[1-6]", tag):
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag in ("td", "th") and not self.fresh:
            self.parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if self.skipped:
            self.depth -= tag == self.skipped
            if not self.depth:
                self.skipped = ""
            return
        self.titled = False
        self.kept = self.kept and tag != "pre"
        if tag != "br":
            self.line(tag)

    def line(self, tag: str) -> None:
        if tag == "br" or (not self.fresh and tag in LINES | PARAGRAPHS):
            self.parts.append("\n\n" if tag in PARAGRAPHS else "\n")
            self.fresh = True
        elif tag in PARAGRAPHS and self.parts and self.parts[-1] == "\n":
            self.parts[-1] = "\n\n"

    def handle_data(self, data: str) -> None:
        if self.skipped:
            return
        if self.titled:
            self.title += data[:MAX_TITLE * 4]
            return
        if not self.kept:
            data = re.sub(r"\s+", " ", data)
            data = data.lstrip() if self.fresh else data
        if data:
            self.parts.append(data)
            self.fresh = False


def tidy(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in clean(text).split("\n"))).strip("\n")


def decode(data: bytes, content_type: str, html: bool) -> str:
    named = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_-]+)", content_type, re.IGNORECASE)
    if html and not named:
        named = re.search(r"<meta[^>]{0,200}?charset\s*=\s*[\"']?([A-Za-z0-9_-]+)", data[:2048].decode("latin-1"), re.IGNORECASE)
    charset = named[1].lower() if named else "utf-8"
    if not CHARSET.fullmatch(charset) or data.startswith(b"\xef\xbb\xbf"):
        charset = "utf-8"
    charset = {"iso-8859-1": "windows-1252", "us-ascii": "windows-1252"}.get(charset, charset)
    try:
        return data.decode(charset, "replace").removeprefix("\ufeff")
    except LookupError:
        return data.decode("utf-8", "replace")


class Reader:
    def __init__(self, resolve=resolve, connect=connect, context: ssl.SSLContext | None = None, seconds: float = SECONDS):
        self._resolve, self._connect = resolve, connect
        self._context = context or ssl.create_default_context()
        self._seconds = seconds
        self._end = 0.0

    def read(self, url: str) -> dict:
        answer = {"error": f"the page took longer than {self._seconds} seconds"}

        def work() -> None:
            nonlocal answer
            try:
                found = self._page(url)
            except Refused as error:
                found = {"error": str(error)}
            except TimeoutError:
                return
            except Exception as error:  # noqa: BLE001
                found = {"error": f"the page cannot be read ({type(error).__name__})"}
            answer = found

        self._end = time.monotonic() + self._seconds
        # A thread, because neither the resolver nor a server that sends a byte now and then keeps to a timeout.
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(self._seconds)
        return answer

    def _left(self) -> float:
        left = self._end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def _addresses(self, host: str) -> list[str]:
        try:
            found = [host] if is_public(host) else list(dict.fromkeys(self._resolve(host)))
        except (OSError, UnicodeError):
            found = []
        if not found or not all(is_public(address) for address in found):
            raise Refused(NO_PUBLIC_ADDRESS)
        found = [address for address in found if ":" not in address]
        if not found:
            raise Refused("the site has only IPv6 addresses, which are not read")
        return found[:MAX_ADDRESSES]

    def _open(self, target: Target) -> socket.socket:
        for address in self._addresses(target.host):
            link = None
            try:
                link = self._connect(address, target.port, self._left())
                if target.scheme == "http":
                    return link
                link.settimeout(self._left())
                return self._context.wrap_socket(link, server_hostname=target.host)
            except ssl.SSLCertVerificationError:
                link.close()
                raise Refused("the certificate of the site is not valid for it") from None
            except OSError:
                if link:
                    link.close()
        self._left()
        raise Refused("the site does not answer")

    def _page(self, url: str) -> dict:
        target = parse(url)
        asked = target.url
        for _ in range(MAX_REDIRECTS + 1):
            with self._open(target) as link:
                connection = http.client.HTTPConnection(target.host)
                connection.auto_open = 0
                connection.sock = link
                try:
                    link.settimeout(self._left())
                    connection.request("GET", target.path, headers={
                        "Host": target.site, "User-Agent": "Mozilla/5.0 (compatible; page-read/1.0)", "Accept-Encoding": "gzip",
                        "Accept": "text/html,application/xhtml+xml,text/markdown,text/plain,application/json;q=0.9", "Accept-Language": "en",
                        "Connection": "close"})
                    response = connection.getresponse()
                    place = response.headers.get("Location")
                    if response.status not in (301, 302, 303, 307, 308) or place is None:
                        return self._text(asked, target, response)
                except (http.client.HTTPException, zlib.error):
                    raise Refused("the site sends no valid answer") from None
                except TimeoutError:
                    raise
                except OSError:
                    raise Refused("the site ended the connection") from None
            target = self._redirect(target, place)
        raise Refused(f"the page redirects more than {MAX_REDIRECTS} times")

    @staticmethod
    def _redirect(target: Target, place: str) -> Target:
        try:
            place = place.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
        place = place.strip(" \t")
        # urljoin would drop what parse refuses.
        if clean(place) != place or re.search(r"\s", place):
            raise Refused("the page redirects to a malformed address")
        try:
            return parse(urljoin(target.url, place))
        except (Refused, ValueError) as error:
            raise Refused(f"the page redirects to an address that is not read: {error if isinstance(error, Refused) else 'it is malformed'}") from None

    def _body(self, response: http.client.HTTPResponse) -> tuple[bytes, bool]:
        encoding = (response.headers.get("Content-Encoding") or "identity").strip().lower()
        if encoding not in ("identity", "gzip", "x-gzip"):
            raise Refused("the page is packed in a way that is not read")
        unpack = None if encoding == "identity" else zlib.decompressobj(31)
        data, received = bytearray(), 0
        while len(data) <= MAX_BYTES and received <= MAX_BYTES:
            self._left()
            chunk = response.read1(65536)
            received += len(chunk)
            if not chunk:
                return bytes(data), bool(response.length or (unpack and received))
            data += unpack.decompress(chunk, MAX_BYTES + 1 - len(data)) if unpack else chunk
            if unpack and unpack.eof:
                return bytes(data[:MAX_BYTES]), len(data) > MAX_BYTES or bool(unpack.unused_data)
        return bytes(data[:MAX_BYTES]), True

    def _text(self, asked: str, target: Target, response: http.client.HTTPResponse) -> dict:
        header = response.headers.get("Content-Type") or ""
        content_type = header.partition(";")[0].strip().lower()
        html = content_type in HTML
        if not html and not PLAIN.fullmatch(content_type):
            raise Refused("the address leads to something other than HTML, plain text, JSON or Markdown")
        data, truncated = self._body(response)
        text, title = decode(data, header, html), ""
        if html:
            page = Page()
            page.feed(text)
            page.close()
            text, title = "".join(page.parts), page.title
        text = tidy(text)
        return {"url": asked, "final_url": target.url, "title": " ".join(clean(title).split())[:MAX_TITLE], "text": text[:MAX_TEXT],
                "truncated": truncated or len(text) > MAX_TEXT, "content_type": content_type, "status": response.status}


def main() -> None:
    given = sys.stdin.buffer.read(MAX_URL + 2).decode("utf-8", "surrogateescape")
    print(json.dumps(Reader().read(given.removesuffix("\n"))), flush=True)
    # A thread that still waits for a server would keep the process alive.
    os._exit(0)


if __name__ == "__main__":
    main()
