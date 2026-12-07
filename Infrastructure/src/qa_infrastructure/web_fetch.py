"""Fetch public HTML while binding each request to a validated DNS address."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx

from qa_contracts.errors import ErrorDetail, ProviderUnavailable, ValidationFailed

_MAX_HTML = 4 * 1024 * 1024
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


def canonical_url(raw: str) -> httpx.URL:
    try:
        url = httpx.URL(raw.strip()).copy_with(fragment=None)
    except httpx.InvalidURL as exc:
        raise ValidationFailed([ErrorDetail(field="url", reason="invalid HTTP URL")]) from exc
    if (
        url.scheme not in {"http", "https"} or not url.host
        or url.userinfo or "%" in url.host or len(str(url)) > 4096
    ):
        raise ValidationFailed([
            ErrorDetail(field="url", reason="use a public HTTP(S) URL without credentials"),
        ])
    return url


async def _public_addresses(url: httpx.URL) -> list[str]:
    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            url.raw_host.decode("ascii"), port, type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ProviderUnavailable("web address could not be resolved") from exc
    ips = list(dict.fromkeys(row[4][0] for row in addresses))
    parsed = [ipaddress.ip_address(address) for address in ips]
    if not parsed or any(
        not address.is_global or address.is_multicast or address.is_reserved for address in parsed
    ):
        raise ValidationFailed([
            ErrorDetail(field="url", reason="web import can only reach public addresses"),
        ])
    return ips


async def fetch_public_html(url: httpx.URL) -> tuple[httpx.URL, bytes]:
    try:
        async with (
            asyncio.timeout(25),
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=8,
                limits=httpx.Limits(max_keepalive_connections=0),
            ) as client,
        ):
            for _ in range(6):
                addresses = await _public_addresses(url)
                for index, address in enumerate(addresses):
                    target = url.copy_with(host=address)
                    try:
                        async with client.stream(
                            "GET", target,
                            headers={
                                "Host": url.netloc.decode("ascii"),
                                "Accept": "text/html, application/xhtml+xml",
                                "Accept-Encoding": "identity",
                            },
                            extensions={"sni_hostname": url.raw_host.decode("ascii")},
                        ) as response:
                            if response.status_code in _REDIRECTS:
                                location = response.headers.get("location")
                                if not location:
                                    raise ProviderUnavailable("web redirect omitted its location")
                                url = canonical_url(str(url.join(location)))
                                break
                            response.raise_for_status()
                            mime = response.headers.get("content-type", "").split(";")[0].strip()
                            if mime.lower() not in {"text/html", "application/xhtml+xml"}:
                                raise ProviderUnavailable("web import requires an HTML response")
                            if response.headers.get("content-encoding", "identity") != "identity":
                                raise ProviderUnavailable(
                                    "web server ignored the identity encoding"
                                )
                            data = bytearray()
                            async for part in response.aiter_raw():
                                if len(data) + len(part) > _MAX_HTML:
                                    raise ProviderUnavailable("web HTML exceeds 4 MiB")
                                data.extend(part)
                            return url, bytes(data)
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if index == len(addresses) - 1:
                            raise
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise ProviderUnavailable("public web page could not be fetched") from exc
    raise ProviderUnavailable("web page exceeded the redirect limit")
