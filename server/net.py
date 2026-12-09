"""Shared HTTP clients, so food lookups and AI calls reuse open connections instead of reconnecting each time.

A new connection to USDA or Open Food Facts costs a DNS lookup and a TLS handshake (often 100-300 ms) before
the request is even sent. Keeping one client per destination keeps those connections warm between messages.
"""
import asyncio

import httpx

_clients: dict[str, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def client(name: str, **kwargs) -> httpx.AsyncClient:
    """The shared client called `name`, made with `kwargs` the first time.

    Clients belong to the event loop they were made on, so a different loop (the test client starts one per
    request) gets a fresh one.
    """
    loop = asyncio.get_running_loop()
    held = _clients.get(name)
    if held and held[0] is loop and not held[1].is_closed:
        return held[1]
    c = httpx.AsyncClient(**kwargs)
    _clients[name] = (loop, c)
    return c


async def close_all() -> None:
    loop = asyncio.get_running_loop()
    for name, (owner, c) in list(_clients.items()):
        if owner is loop:
            await c.aclose()
        _clients.pop(name, None)
