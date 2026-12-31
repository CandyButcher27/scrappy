import os
from urllib.parse import urljoin

from markdownify import markdownify

from .check import Result
from .net import key, public_url, request, request_json


def _links(base: str, hrefs) -> list[str]:
    return [urljoin(base, h) for h in hrefs if h and not h.startswith(("#", "javascript:", "mailto:", "tel:"))]


def _from_scrapling(url: str, method: str, page) -> Result:
    links = _links(url, page.css("a::attr(href)").getall())
    title = " ".join((page.css("title::text").get() or "").split()) or None
    return Result(url, method, title, page.markdown(), page.status, links=links)


class GuardError(ValueError):
    pass


def _check_hops(urls) -> None:
    try:
        for target in set(urls):
            public_url(target)
    except (ValueError, OSError) as e:
        raise GuardError(str(e)) from e


def scrapling_http(url: str) -> Result:
    from scrapling.fetchers import Fetcher

    page = Fetcher.get(url, impersonate="chrome", follow_redirects="safe")
    # curl's "safe" mode misses IPv4-mapped IPv6 and shared address space.
    _check_hops([hop.url for hop in page.history] + [page.url])
    return _from_scrapling(url, "scrapling_http", page)


def scrapling_browser(url: str) -> Result:
    from scrapling.fetchers import StealthyFetcher

    installed = None
    documents = []

    def guard(route):
        target = route.request.url
        if not target.startswith(("blob:", "data:")):
            try:
                public_url(target)
            except (ValueError, OSError):
                return route.abort()
        return route.continue_()

    def setup(page):
        nonlocal installed
        installed = False

        def record(request):
            if request.resource_type == "document" and request.frame == page.main_frame:
                documents.append(request.url)

        try:
            page.route("**/*", guard)
            page.on("request", record)
            installed = True
        except Exception:
            page.close()
            raise

    try:
        page = StealthyFetcher.fetch(
            url, headless=True, network_idle=True, page_setup=setup, additional_args={"service_workers": "block"}
        )
    except Exception as e:
        if installed is False:
            raise GuardError("browser URL guard was not installed") from e
        raise
    if not installed:
        raise GuardError("browser URL guard was not installed")
    _check_hops(documents + [hop.url for hop in page.history] + [page.url])
    return _from_scrapling(url, "scrapling_browser", page)


def firecrawl(url: str) -> Result:
    data = request_json(
        "https://api.firecrawl.dev/v2/scrape",
        {"url": url, "formats": ["markdown", "links"]},
        {"Authorization": f"Bearer {key('FIRECRAWL_API_KEY')}"},
    )["data"]
    meta = data.get("metadata") or {}
    return Result(url, "firecrawl", meta.get("title"), data.get("markdown") or "", meta.get("statusCode"), links=data.get("links") or [])


def brightdata(url: str) -> Result:
    from scrapling.parser import Selector

    _, headers, body = request(
        "https://api.brightdata.com/request",
        {"zone": os.environ.get("BRIGHT_DATA_ZONE", "web_unlocker1"), "url": url, "format": "raw"},
        {"Authorization": f"Bearer {key('BRIGHT_DATA_API_KEY')}"},
    )
    if headers.get("x-brd-error"):
        raise RuntimeError(f"{headers.get('x-brd-error-code')}: {headers['x-brd-error']}")
    status = int(headers.get("x-brd-status-code") or 0) or None
    html = body.decode("utf-8", errors="replace")
    page = Selector(html)
    return Result(
        url, "brightdata", page.css("title::text").get(), markdownify(html, strip=["script", "style"]), status,
        links=_links(url, page.css("a::attr(href)").getall()),
    )
