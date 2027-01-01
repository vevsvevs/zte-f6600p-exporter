# SPDX-License-Identifier: AGPL-3.0-only
"""Transport policy shared by the router's HTTP clients."""
from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network

import requests


_PRIVATE = tuple(IPv4Network(net) for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
_PAGE_LIMIT = 4 * 1024 * 1024


def private_ipv4(address: str) -> str:
    """Only accept literal RFC 1918 addresses, excluding other special-use ranges."""
    try:
        ip = IPv4Address(str(address))
    except ValueError:
        pass
    else:
        if any(ip in network for network in _PRIVATE):
            return str(ip)
    raise ValueError('Enter a private IPv4 address (RFC 1918)')


class RouterResponseError(requests.RequestException):
    """An unexpected router response was discarded."""


def _read_body(response: requests.Response, limit: int) -> bytes:
    if 300 <= response.status_code < 400:
        raise RouterResponseError('Router redirect refused')
    encoding = response.headers.get('Content-Encoding', 'identity').strip().lower()
    if encoding != 'identity':
        raise RouterResponseError('Unexpected HTTP content encoding')
    length = response.headers.get('Content-Length')
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise RouterResponseError('Invalid HTTP content length')
        if int(length) > limit:
            raise RouterResponseError('Router response exceeds size limit')

    body = bytearray()
    for chunk in response.iter_content(chunk_size=min(64 * 1024, limit + 1)):
        if len(chunk) > limit - len(body):
            raise RouterResponseError('Router response exceeds size limit')
        body.extend(chunk)
    return bytes(body)


class RouterSession(requests.Session):
    """Buffer bounded GET/POST responses without using system proxies or redirects."""

    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False
        self.headers['Accept-Encoding'] = 'identity'

    def resolve_redirects(self, *args, **kwargs):
        # Even with allow_redirects=False, requests normally consumes the
        # redirect body to prepare Response.next before returning control.
        return iter(())

    def request(self, method, url, *, max_bytes: int = _PAGE_LIMIT, **kwargs) -> requests.Response:
        if not isinstance(max_bytes, int) or max_bytes < 1:
            raise ValueError('A positive response size limit is required')
        kwargs.update(stream=True, allow_redirects=False)
        try:
            with super().request(method, url, **kwargs) as response:
                # iter_content marks the response consumed. Cache the checked
                # bytes for requests' normal .content, .text and .json() APIs.
                response._content = _read_body(response, max_bytes)
                return response
        except RouterResponseError:
            raise
        # Protocol errors can contain fragments of a response or request URL.
        except requests.Timeout:
            raise requests.Timeout('Router request timed out') from None
        except requests.ConnectionError:
            raise requests.ConnectionError('Connection to the router failed') from None
        except requests.RequestException:
            raise requests.RequestException('Router HTTP request failed') from None
