import os
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scrappy import agent, pages, setup
from scrappy.check import Result
from scrappy.net import with_scheme
from scrappy.platforms import platform_for

URL = "https://example.org"
TEXT = "article " * 40


@pytest.fixture
def calls(monkeypatch):
    calls = []

    def resolve(host, *args, **kwargs):
        if host == "missing.test":
            raise socket.gaierror("unresolved")
        ips = ["8.8.8.8"]
        if host == "private.reddit.com":
            ips.append("::1")
        return [(None, None, None, None, (ip, 0)) for ip in ips]

    def provider(name):
        def run(url):
            calls.append((name, url))
            return Result(url, name, text="", status=200)
        run.__name__ = name
        return run

    methods = {name: provider(name) for name in agent.METHODS}
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(agent, "PAGE_CHAIN", list(methods.values()))
    monkeypatch.setattr(agent, "METHODS", methods)
    monkeypatch.setattr(agent, "fetch_platform", lambda name, url, n: provider(name)(url))
    monkeypatch.setattr(agent, "_robots", lambda start: None)
    return calls


@pytest.mark.parametrize("url", [
    "file:///secret", "ftp://example.org", "data:text/plain,hi", "http://127.1", "http://2130706433",
    "http://0x7f000001", "http://[::ffff:10.0.0.1]", "http://169.254.169.254", "http://100.64.1.1",
    "http://[ff02::1]", "http://224.0.0.1", "https://0.0.0.0", "https://private.reddit.com",
    "https://missing.test", "https://127.0.0.1\\@example.org", "http://[bad",
])
def test_refused_before_all_methods(calls, url):
    for out in (agent.run_fetch(url), agent.run_fetch(url, via="firecrawl"), agent.run_crawl(url)):
        assert not out["ok"] and out["attempts"][0]["error"]
    assert not calls


def test_no_paid(calls):
    agent.run_fetch("reddit.com/r/x", allow_paid=False)
    agent.run_fetch(URL, via="brightdata", allow_paid=False)
    assert not calls
    agent.run_crawl("example.org", allow_paid=False)
    agent.run_fetch("youtu.be/id", allow_paid=False)
    assert calls == [("scrapling_http", URL), ("scrapling_browser", URL), ("youtube", "https://youtu.be/id")]


@pytest.mark.parametrize("status", [404, 410])
def test_gone_stops_fallback(calls, monkeypatch, status):
    monkeypatch.setattr(agent, "chain_for", lambda *_: [
        ("scrapling_http", lambda u: Result(u, "scrapling_http", text="short", status=200)),
        ("scrapling_browser", lambda u: Result(u, "scrapling_browser", status=status)),
        ("firecrawl", agent.METHODS["firecrawl"]),
    ])
    out = agent.run_fetch(URL)
    assert not out["ok"] and len(out["attempts"]) == 2 and not calls


def test_short(calls, monkeypatch):
    monkeypatch.setattr(agent, "chain_for", lambda *_: [
        ("scrapling_http", lambda u: Result(u, "scrapling_http", text="small article", status=200)),
        ("scrapling_browser", lambda u: Result(u, "scrapling_browser", text="small", status=200)),
        ("firecrawl", agent.METHODS["firecrawl"]),
    ])
    out = agent.run_fetch(URL, expect="small")
    assert out["ok"] and out["text"] == "small article" and "expect" in out["warning"]
    assert len(out["attempts"]) == 2 and not calls
    agent.run_fetch(URL, expect="missing")
    assert calls == [("firecrawl", URL)]


def test_short_page_goes_paid_when_the_browser_is_blocked(calls, monkeypatch):
    monkeypatch.setattr(agent, "chain_for", lambda *_: [
        ("scrapling_http", lambda u: Result(u, "scrapling_http", text="Loading", status=200)),
        ("scrapling_browser", lambda u: Result(u, "scrapling_browser", text=TEXT, status=403)),
        ("firecrawl", agent.METHODS["firecrawl"]),
    ])
    agent.run_fetch(URL)
    assert calls == [("firecrawl", URL)]


@pytest.mark.parametrize(("name", "count"), [("scrapling_http", 6), ("firecrawl", 2)])
def test_budget(calls, monkeypatch, name, count):
    links = ["ftp://example.org/file", URL + "/blocked"] + [f"{URL}/{i}" for i in range(20)]

    def method(url):
        calls.append((name, url))
        if url.endswith("/1"):
            raise ValueError("failure")
        return Result(url, name, text=TEXT, status=200, links=links)

    method.__name__ = name
    monkeypatch.setitem(agent.METHODS, name, method)
    monkeypatch.setattr(agent, "PAGE_CHAIN", list(agent.METHODS.values()))
    monkeypatch.setattr(agent, "_robots", lambda start: SimpleNamespace(can_fetch=lambda _, u: not u.endswith("blocked")))
    out = agent.run_crawl(URL, limit=2, delay=0)
    assert out["ok"] and "budget" in out["note"]
    assert [u for n, u in calls if n == name] == [URL] + [f"{URL}/{i}" for i in range(count - 1)]


def test_start_attempts_count(calls):
    out = agent.run_crawl(URL, limit=1)
    assert not out["ok"] and "budget" in out["note"]
    assert len(calls) == 3


def test_platform_and_linkedin():
    assert platform_for(URL + "/?next=https://reddit.com/r/python/") is None
    assert platform_for("https://notreddit.com/youtu.be/x") is None
    assert platform_for("https://reddit.com@example.org/") is None
    assert platform_for("https://a:b@sub.X.com:443/") == "x"
    assert platform_for("https://youtube.com/channel/abc") is None
    assert [n for n, _ in agent.chain_for("https://www.linkedin.com/in/person/")] == [
        "apify_linkedin", "firecrawl", "brightdata"
    ]


@pytest.mark.parametrize("local", [False, True])
def test_env_order(monkeypatch, tmp_path, local):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(setup, "ENV_FILE", tmp_path / "home")
    monkeypatch.setattr(os, "environ", {"EXA_API_KEY": "real"})
    setup.write_env(setup.ENV_FILE, {"APIFY_API_KEY": "home"})
    setup.write_env(tmp_path / ".env", {"APIFY_API_KEY": "local", "EXA_API_KEY": "local", "HTTPS_PROXY": "bad"})
    monkeypatch.setattr(setup, "_from_home", set())
    setup.load_env()
    if local:
        setup.load_env(local=True)
    assert os.environ == {"EXA_API_KEY": "real", "APIFY_API_KEY": "local" if local else "home"}


def test_http_safe_redirects(monkeypatch, calls):
    from scrapling.fetchers import Fetcher

    get = Mock(return_value=SimpleNamespace(url=URL, history=[]))
    monkeypatch.setattr(Fetcher, "get", get)
    monkeypatch.setattr(pages, "_from_scrapling", lambda *args: None)
    pages.scrapling_http(URL)
    assert get.call_args.kwargs["follow_redirects"] == "safe"
    for url in ("http://[::ffff:127.0.0.1]/admin", "http://100.64.0.1/"):
        get.return_value = SimpleNamespace(url=url, history=[])
        with pytest.raises(pages.GuardError):
            pages.scrapling_http(URL)


@pytest.mark.parametrize(("status", "text"), [(200, "Sign in to view this profile"), (404, TEXT)])
def test_linkedin_reaches_every_fallback(calls, monkeypatch, status, text):
    def firecrawl(url):
        return Result(url, "firecrawl", text=text, status=status)

    monkeypatch.setattr(agent, "PAGE_CHAIN", [*agent.PAGE_CHAIN[:2], firecrawl, agent.PAGE_CHAIN[3]])
    out = agent.run_fetch("https://www.linkedin.com/in/person/")
    assert [a["method"] for a in out["attempts"]] == ["apify_linkedin", "firecrawl", "brightdata"]


def test_port_without_scheme():
    assert with_scheme("example.org:8080/p") == "https://example.org:8080/p"
    assert with_scheme("file:/etc/passwd") == "file:/etc/passwd"
    assert platform_for("reddit.com:443/r/x") == "reddit"


def test_browser_guard(monkeypatch, calls):
    from scrapling.fetchers import StealthyFetcher

    page = Mock()
    response = SimpleNamespace(url=URL, history=[])
    monkeypatch.setattr(pages, "_from_scrapling", lambda *args: response)

    def fetch(url, **kwargs):
        try:
            kwargs["page_setup"](page)
        except Exception:
            pass
        return response

    monkeypatch.setattr(StealthyFetcher, "fetch", fetch)
    assert pages.scrapling_browser(URL) is response
    guard = page.route.call_args.args[1]
    for target in ("data:image/png,abc", "blob:https://example.org/id", URL, "http://127.1"):
        route = Mock()
        route.request.url = target
        guard(route)
        assert route.abort.called == (target == "http://127.1")
        assert route.continue_.called != route.abort.called
    response.history = [SimpleNamespace(url="http://127.1")]
    with pytest.raises(ValueError):
        pages.scrapling_browser(URL)
    response.history = []
    response.url = "file:///secret"
    with pytest.raises(ValueError):
        pages.scrapling_browser(URL)
    response.url = URL
    page.route.side_effect = RuntimeError()
    with pytest.raises(ValueError, match="guard"):
        pages.scrapling_browser(URL)
    monkeypatch.setattr(agent, "chain_for", lambda *_: [
        ("scrapling_http", lambda u: Result(u, "scrapling_http", text="short", status=200)),
        ("scrapling_browser", pages.scrapling_browser),
        ("firecrawl", agent.METHODS["firecrawl"]),
    ])
    out = agent.run_fetch(URL)
    assert not out["ok"] and "guard" in out["attempts"][-1]["error"] and not calls
