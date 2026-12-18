"""链接预览：抓取消息里的网址，提取标题/描述/正文摘要，供审核判断网站是否有害。

安全约束：
- 只做一次只读 GET，不执行 JS、不提交表单；
- 限制超时、响应体大小、重定向次数；
- 拒绝解析到内网 / 回环 / 链路本地等非公网地址的主机（防 SSRF）。
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urlunparse

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 8.0
DEFAULT_MAX_CHARS = 600
DEFAULT_MAX_BYTES = 512 * 1024
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_CACHE_TTL = 600.0
ERROR_CACHE_TTL = 60.0
MAX_URLS_PER_MESSAGE = 10

_TLD_LIST = (
    "com|cn|net|org|xyz|top|vip|cc|io|ai|me|site|online|shop|link|club|app|dev|info|pro|"
    "icu|cyou|buzz|fun|live|store|tech|cloud|asia|tv|co|gov|edu|biz|mobi|la|tk|ml|ga|cf|gq|"
    "work|wang|xin|art|bar|ren|kim|ink|red|pw|sh|so|page|website|space|host|press|wiki"
)
URL_RE = re.compile(r"https?://[^\s<>\"'`\u4e00-\u9fff]+", re.IGNORECASE)
BARE_URL_RE = re.compile(
    r"(?<![A-Za-z0-9@._/:\-])(?:(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+"
    r"(?:" + _TLD_LIST + r"))(?::\d{1,5})?(?:/[^\s<>\"'`]*)?",
    re.IGNORECASE,
)
_TRAILING_CHARS = ".,;:!?)]}>\"'，。；：！？）】》」』、…（【《「『"

_WS_RE = re.compile(r"\s+")
_ZW_RE = re.compile("[\u200b-\u200d\ufeff]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _strip_trailing(text: str) -> str:
    s = str(text or "").strip()
    while s and s[-1] in _TRAILING_CHARS:
        ch = s[-1]
        if ch == ")" and s.count("(") >= s.count(")"):
            break
        s = s[:-1]
    return s


def normalize_url(raw: str) -> str:
    """归一化 URL：补协议、host 小写、去 fragment/userinfo/默认端口。失败返回空串。"""
    text = _strip_trailing(str(raw or "").strip().strip("<>\"'`"))
    if not text:
        return ""
    # 常见混淆写法：把域名里的点写成中文句号
    text = text.replace("。", ".").replace("．", ".")
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text):
        text = "http://" + text
    try:
        parts = urlparse(text)
    except Exception:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    host = (parts.hostname or "").lower().strip(".")
    if not host or " " in host:
        return ""
    netloc = host
    try:
        port = parts.port
    except ValueError:
        return ""
    if port and port not in (80, 443):
        netloc = f"{host}:{port}"
    path = parts.path or "/"
    return urlunparse((scheme, netloc, path, "", parts.query, ""))


def extract_urls(text: str, limit: int = 2) -> list[str]:
    """从消息文本中提取 URL（http/https 链接与裸域名），按出现顺序去重，最多 limit 个。"""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 2
    if not text or limit <= 0:
        return []
    found: list[tuple[int, str]] = []
    spans: list[tuple[int, int]] = []
    for match in URL_RE.finditer(text):
        url = normalize_url(match.group(0))
        spans.append((match.start(), match.end()))
        if url:
            found.append((match.start(), url))
    for match in BARE_URL_RE.finditer(text):
        if any(start <= match.start() < end for start, end in spans):
            continue
        url = normalize_url(match.group(0))
        if url:
            found.append((match.start(), url))
    found.sort(key=lambda item: item[0])
    result: list[str] = []
    seen: set[str] = set()
    for _, url in found:
        key = url.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(url)
        if len(result) >= limit:
            break
    return result


class _PageParser(HTMLParser):
    """轻量 HTML 解析：取 title、meta 描述、可见正文。"""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "canvas", "template"}
    _BLOCK_TAGS = {
        "br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
        "section", "article", "header", "footer", "td", "th", "blockquote",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        tag = (tag or "").lower()
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
            return
        if tag == "meta":
            kv = {str(k).lower(): str(v or "") for k, v in attrs}
            name = (kv.get("name") or kv.get("property") or "").lower().strip()
            content = kv.get("content") or ""
            if name and content and name not in self.meta:
                self.meta[name] = content
            return
        if tag in self._BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag):
        tag = (tag or "").lower()
        if tag in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            self.text_parts.append(data)


def _clean_text(value: str, limit: int) -> str:
    s = _ZW_RE.sub("", str(value or ""))
    s = _CTRL_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s[: max(0, int(limit))]


def parse_html(html_text: str, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    parser = _PageParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception:
        pass
    title = (
        parser.meta.get("og:title")
        or "".join(parser.title_parts)
        or parser.meta.get("twitter:title")
        or ""
    )
    description = (
        parser.meta.get("og:description")
        or parser.meta.get("description")
        or parser.meta.get("twitter:description")
        or ""
    )
    return {
        "title": _clean_text(title, 200),
        "description": _clean_text(description, 300),
        "text": _clean_text("".join(parser.text_parts), max_chars),
    }


def _decode_body(raw: bytes, content_type_header: str) -> str:
    candidates: list[str] = []
    match = re.search(r"charset=([\w\-]+)", content_type_header or "", re.IGNORECASE)
    if match:
        candidates.append(match.group(1))
    head = raw[:4096].decode("ascii", "ignore")
    match2 = re.search(r"charset\s*=\s*[\"']?([\w\-]+)", head, re.IGNORECASE)
    if match2:
        candidates.append(match2.group(1))
    candidates += ["utf-8", "gb18030"]
    seen: set[str] = set()
    for enc in candidates:
        key = enc.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            return raw.decode(key)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _ip_is_global(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip_text).strip().strip("[]"))
    except ValueError:
        return False
    return bool(addr.is_global)


async def host_allowed(host: str) -> bool:
    """只允许解析到公网地址的主机名/IP；拦截 localhost、内网、链路本地等。"""
    host = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(host)
        return _ip_is_global(host)
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, None, type=socket.SOCK_STREAM
        )
    except Exception:
        return False
    if not infos:
        return False
    return all(_ip_is_global(info[4][0]) for info in infos if info and len(info) >= 5)


class LinkPreviewer:
    """抓取链接并生成预览（带缓存）。"""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_chars: int = DEFAULT_MAX_CHARS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        cache_ttl: float = DEFAULT_CACHE_TTL,
    ) -> None:
        self.timeout = float(timeout)
        self.max_chars = int(max_chars)
        self.max_bytes = int(max_bytes)
        self.max_redirects = int(max_redirects)
        self.cache_ttl = float(cache_ttl)
        self._cache: dict[str, tuple[float, dict]] = {}

    @staticmethod
    def extract_urls(text: str, limit: int = 2) -> list[str]:
        return extract_urls(text, limit=limit)

    async def preview(
        self, url: str, *, timeout: float | None = None, max_chars: int | None = None
    ) -> dict:
        key = normalize_url(url)
        if not key:
            return {"url": str(url or "")[:300], "status": "error", "error": "invalid_url"}
        now = time.time()
        hit = self._cache.get(key)
        if hit:
            ttl = self.cache_ttl if hit[1].get("status") == "ok" else ERROR_CACHE_TTL
            if now - hit[0] < ttl:
                return hit[1]
        tmo = float(timeout or self.timeout)
        chars = int(max_chars or self.max_chars)
        try:
            result = await asyncio.wait_for(self._fetch(key, tmo, chars), timeout=tmo + 2.0)
        except asyncio.TimeoutError:
            result = {"url": key, "status": "error", "error": "timeout"}
        except Exception as exc:  # 抓取失败不影响审核
            result = {
                "url": key,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}"[:160],
            }
        self._remember(key, result)
        return result

    def _remember(self, key: str, result: dict) -> None:
        now = time.time()
        if len(self._cache) > 2000:
            self._cache = {
                k: v
                for k, v in self._cache.items()
                if now - v[0] < max(self.cache_ttl, ERROR_CACHE_TTL)
            }
            if len(self._cache) > 2000:
                for stale in list(self._cache.keys())[:500]:
                    self._cache.pop(stale, None)
        self._cache[key] = (now, result)

    async def _fetch(self, url: str, timeout: float, max_chars: int) -> dict:
        try:
            import aiohttp  # type: ignore
        except ImportError:
            return {"url": url, "status": "error", "error": "aiohttp_missing"}
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
        }
        current = url
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            for _ in range(self.max_redirects + 1):
                parsed = urlparse(current)
                if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                    return {
                        "url": url,
                        "final_url": current,
                        "status": "error",
                        "error": "invalid_url",
                    }
                if not await host_allowed(parsed.hostname):
                    return {
                        "url": url,
                        "final_url": current,
                        "status": "error",
                        "error": "blocked_host",
                    }
                async with session.get(current, headers=headers, allow_redirects=False) as resp:
                    status = int(resp.status)
                    if status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location")
                        if not location:
                            return {
                                "url": url,
                                "final_url": current,
                                "status": "error",
                                "error": f"http_{status}",
                            }
                        current = urljoin(current, location)
                        continue
                    if status >= 400:
                        return {
                            "url": url,
                            "final_url": current,
                            "status": "error",
                            "error": f"http_{status}",
                        }
                    ctype_header = resp.headers.get("Content-Type") or ""
                    ctype = ctype_header.split(";")[0].strip().lower()
                    if ctype and not (
                        ctype.startswith("text/") or ctype in ("application/xhtml+xml", "application/xml")
                    ):
                        return {
                            "url": url,
                            "final_url": current,
                            "status": "error",
                            "error": f"unsupported_type:{ctype}",
                        }
                    raw = await resp.content.read(self.max_bytes)
                    text = _decode_body(raw, ctype_header)
                    out: dict = {"url": url, "final_url": current, "status": "ok"}
                    if ctype.startswith("text/plain") or ctype in ("application/xml",):
                        out.update(
                            {"title": "", "description": "", "text": _clean_text(text, max_chars)}
                        )
                    else:
                        out.update(parse_html(text, max_chars))
                    return out
        return {
            "url": url,
            "final_url": current,
            "status": "error",
            "error": "too_many_redirects",
        }
