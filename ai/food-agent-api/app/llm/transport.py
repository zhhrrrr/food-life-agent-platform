"""Shared provider connection pools; system proxies require explicit opt-in."""
import asyncio
from functools import lru_cache
from threading import Lock
from weakref import WeakKeyDictionary

import httpx


_async_clients: WeakKeyDictionary = WeakKeyDictionary()
_async_clients_lock = Lock()


@lru_cache(maxsize=2)
def provider_http_client(trust_env: bool) -> httpx.Client:
    return httpx.Client(trust_env=trust_env)


def provider_async_client(trust_env: bool) -> httpx.AsyncClient:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _sync_model_async_client(trust_env)
    with _async_clients_lock:
        clients = _async_clients.setdefault(loop, {})
        if trust_env not in clients:
            clients[trust_env] = httpx.AsyncClient(
                trust_env=trust_env,
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            )
        return clients[trust_env]


@lru_cache(maxsize=2)
def _sync_model_async_client(trust_env: bool) -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=trust_env)


async def close_provider_clients() -> None:
    with _async_clients_lock:
        clients = _async_clients.pop(asyncio.get_running_loop(), {})
    await asyncio.gather(*(client.aclose() for client in clients.values()))
