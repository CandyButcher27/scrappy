import re
import time
from collections import deque
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

from .check import Result, problem
from .net import public_url, request, with_scheme
from .pages import GuardError, brightdata, firecrawl, scrapling_browser, scrapling_http
from .platforms import SEARCHABLE, fetch_platform, normalize, platform_for, social_search
from .search import ENGINES
from .setup import load_env
from .sources import FREE

load_env()

SEARCH_ON = [*FREE, *SEARCHABLE]

PAGE_CHAIN = [scrapling_http, scrapling_browser, firecrawl, brightdata]
METHODS = {f.__name__: f for f in PAGE_CHAIN}
SKIP_EXT = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|ico|css|js|pdf|zip|gz|mp4|mp3|woff2?)(?:\?|$)", re.I)


def chain_for(url: str, limit: int = 20) -> list[tuple[str, callable]]:
    platform = platform_for(url)
    page_chain = [(f.__name__, f) for f in PAGE_CHAIN]
    if not platform:
        return page_chain
    # Platform sites block local fetches outright, so their fallback skips straight to the paid unlockers.
    first = "yt_dlp" if platform == "youtube" else f"apify_{platform}"
    return [(first, lambda u: fetch_platform(platform, u, limit))] + page_chain[2:]


def _paid(name: str) -> bool:
    return name in ("firecrawl", "brightdata") or name.startswith("apify_")


@dataclass
class Budget:
    limit: int
    total: int = 0
    paid: int = 0
    note: str | None = None

    def take(self, name: str) -> bool:
        if self.total >= 3 * self.limit or (_paid(name) and self.paid >= self.limit):
            self.note = "Crawl request budget exhausted"
            return False
        self.total += 1
        self.paid += _paid(name)
        return True


def fetch(url: str, expect: str | None = None, via: str | None = None, limit: int = 20,
          allow_paid: bool = True, budget: Budget | None = None) -> tuple[Result | None, list[dict]]:
    attempts = []
    short = None
    try:
        url = public_url(with_scheme(url))
    except (ValueError, OSError) as e:
        return None, [{"method": "validate", "error": str(e)}]
    for name, method in [(via, METHODS[via])] if via else chain_for(url, limit):
        if _paid(name):
            # A short page is only final when the browser, which runs the scripts, also got a short page.
            if short and attempts[-1]["error"].startswith("too little text"):
                break
            if not allow_paid:
                if not attempts:
                    attempts.append({"method": name, "error": "paid sources disabled"})
                break
        if attempts:
            try:
                public_url(url)
            except (ValueError, OSError) as e:
                attempts.append({"method": "validate", "error": str(e)})
                return None, attempts
        if budget and not budget.take(name):
            break
        try:
            result = method(url)
            reason = problem(result, expect)
        except GuardError as e:
            attempts.append({"method": name, "error": str(e)})
            return None, attempts
        except Exception as e:
            result, reason = None, f"{type(e).__name__}: {e}"
        attempts.append({"method": name, "error": reason})
        if reason is None:
            return result, attempts
        # The owner wants every LinkedIn fallback kept, also after a 404.
        if result and result.status in (404, 410) and platform_for(url) != "linkedin":
            return None, attempts
        if result and not _paid(name) and reason.startswith("too little text") and result.text.strip():
            if not short or len(result.text.strip()) > len(short.text.strip()):
                short = result
    return short, attempts


def run_fetch(url: str, expect: str | None = None, via: str | None = None, limit: int = 20, allow_paid: bool = True) -> dict:
    result, attempts = fetch(url, expect, via, limit, allow_paid)
    out = {"ok": result is not None, "url": url, "attempts": attempts}
    if result:
        out |= {"method": result.method, "title": result.title, "status": result.status, "text": result.text, "data": result.data}
        if problem(result, expect):
            out["warning"] = "Short page. If content is missing, pass expect with text it should contain; paid sources are then tried."
    return out


def run_search(query: str, n: int = 5, on: str | None = None) -> dict:
    if on:
        method = on if on in FREE else f"apify_{on}"
        data = None
        try:
            if on in FREE:
                results = FREE[on](query, n)
            else:
                data = social_search(on, query, n).data
                results = [normalize(i) for i in data]
            reason = None if results else "no results"
        except Exception as e:
            results, reason = [], f"{type(e).__name__}: {e}"
        return {"ok": reason is None, "query": query, "on": on, "method": method, "results": results, "data": data,
                "attempts": [{"method": method, "error": reason}]}
    attempts = []
    for engine in ENGINES:
        try:
            results = engine(query, n)
            reason = None if results else "no results"
        except Exception as e:
            results, reason = [], f"{type(e).__name__}: {e}"
        attempts.append({"method": engine.__name__, "error": reason})
        if reason is None:
            return {"ok": True, "query": query, "method": engine.__name__, "results": results, "attempts": attempts}
    return {"ok": False, "query": query, "method": None, "results": [], "attempts": attempts}


def _robots(start: str) -> RobotFileParser | None:
    parser = RobotFileParser()
    try:
        body = request(public_url(urljoin(start, "/robots.txt")), timeout=15, public=True)[2]
        parser.parse(body.decode("utf-8", errors="replace").splitlines())
    except Exception:
        return None
    return parser


def run_crawl(start: str, limit: int = 20, depth: int = 2, expect: str | None = None, delay: float = 1.0,
              allow_paid: bool = True) -> dict:
    out = {"ok": False, "start": start, "attempts": [], "pages": [], "skipped": []}
    try:
        start = public_url(with_scheme(start))
    except (ValueError, OSError) as e:
        out["attempts"].append({"method": "validate", "error": str(e)})
        return out
    budget = Budget(limit)
    first, attempts = fetch(start, expect, allow_paid=allow_paid, budget=budget)
    if not first:
        out["attempts"] = attempts
        if budget.note:
            out["note"] = budget.note
        return out
    page = lambda r: {"url": r.url, "title": r.title, "text": r.text}  # noqa: E731
    if first.method not in METHODS:
        return {"ok": True, "start": start, "method": first.method, "attempts": attempts, "pages": [page(first)], "skipped": [],
                "note": "platform URLs are not crawled; use fetch with a higher limit"}
    method, host, robots = METHODS[first.method], urlparse(start).netloc, _robots(start)
    pages, skipped = [page(first)], []
    seen, seen_text = {urldefrag(start).url}, {first.text}
    queue = deque((link, 1) for link in first.links)
    while queue and len(pages) < limit:
        url, level = queue.popleft()
        try:
            url = urldefrag(with_scheme(url)).url
            if url in seen or level > depth or urlparse(url).netloc != host or SKIP_EXT.search(url):
                continue
            seen.add(url)
            public_url(url)
        except (ValueError, OSError) as e:
            skipped.append({"url": url, "error": str(e)})
            continue
        if robots and not robots.can_fetch("*", url):
            skipped.append({"url": url, "error": "disallowed by robots.txt"})
            continue
        if not budget.take(first.method):
            break
        time.sleep(delay)
        try:
            result = method(url)
            reason = problem(result)
        except Exception as e:
            result, reason = None, f"{type(e).__name__}: {e}"
        if not reason and result.text in seen_text:
            reason = "duplicate of a page already crawled"
        if reason:
            skipped.append({"url": url, "error": reason})
            continue
        seen_text.add(result.text)
        pages.append(page(result))
        queue.extend((link, level + 1) for link in result.links)
    out = {"ok": True, "start": start, "method": first.method, "attempts": attempts, "pages": pages, "skipped": skipped}
    if budget.note:
        out["note"] = budget.note
    return out
