import gzip
import json
import os
import re
import socket
import urllib.request
from ipaddress import IPv4Address, ip_address
from urllib.parse import urlsplit


def with_scheme(url: str) -> str:
    url = url.strip()
    # urlsplit reads the host of "example.org:8080/p" as a scheme.
    if urlsplit(url).scheme and not re.match(r"[^/?#:]+:\d+(?:[/?#]|$)", url):
        return url
    return "https:" + url if url.startswith("//") else "https://" + url


def public_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("only HTTP and HTTPS URLs are allowed")
    if any(ord(char) < 32 for char in url):
        raise ValueError("control character in URL")
    host = parts.hostname
    if not host or "\\" in parts.netloc or "%" in host or parts.port == 0:
        raise ValueError("invalid host or port")
    try:
        addresses = [ip_address(host)]
    except ValueError:
        host = host.encode("idna").decode("ascii").rstrip(".")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", host):
            raise ValueError("invalid hostname")
        if re.fullmatch(r"(?:0[xX][\da-fA-F]+|\d+)(?:\.(?:0[xX][\da-fA-F]+|\d+)){0,3}", host):
            addresses = [IPv4Address(socket.inet_aton(host))]
        else:
            answers = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            addresses = [ip_address(answer[4][0]) for answer in answers]
            if not addresses:
                raise ValueError("hostname did not resolve")
    for address in addresses:
        address = getattr(address, "ipv4_mapped", None) or address
        if not address.is_global or address.is_multicast or address.is_reserved or (address.version == 6 and address.is_site_local):
            raise ValueError(f"non-public address {address}")
    return url


class PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, public_url(newurl))


def key(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set; run `scrappy setup` to add it")
    return value


USER_AGENT = "scrappy/0.2 (+https://github.com/CandyButcher27/scrappy)"


def request(url: str, body=None, headers=None, timeout: float = 120, *, public=False):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})}
    )
    open_url = urllib.request.build_opener(PublicRedirect).open if public else urllib.request.urlopen
    with open_url(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, r.headers, gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw


def request_json(url: str, body=None, headers=None, timeout: float = 120):
    return json.loads(request(url, body, headers, timeout)[2])
