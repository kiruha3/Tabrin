import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256

import httpx


_pools = {}


def _identity(base, headers):
    return base, sha256(headers.get("Authorization", "").encode()).digest()


class _Provider:
    def __init__(self, identity):
        self.identity = identity
        self.transport = httpx.AsyncHTTPTransport(
            trust_env=False, limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=60)
        )
        self.clients = {}
        self.active = 0

    async def check_request(self, request):
        base, _ = self.identity
        if not str(request.url).startswith(base + "/") or _identity(base, request.headers) != self.identity:
            raise RuntimeError("Настройки провайдера изменились")
        request.headers.pop("Cookie", None)

    def client(self, timeout):
        if timeout not in self.clients:
            self.clients[timeout] = httpx.AsyncClient(
                transport=self.transport, timeout=timeout, trust_env=False, follow_redirects=False,
                event_hooks={"request": [self.check_request]}
            )
        return self.clients[timeout]

    async def close(self):
        for client in self.clients.values():
            await client.aclose()


async def startup():
    _pools.setdefault(asyncio.get_running_loop(), {})


async def shutdown():
    pool = _pools.pop(asyncio.get_running_loop(), {})
    await asyncio.gather(*(entry.close() for entry in pool.values()))


@asynccontextmanager
async def client_for(provider, timeout=22):
    if provider not in ("dream", "ollama"):
        raise ValueError("Неизвестный провайдер")
    pool = _pools.get(asyncio.get_running_loop())
    if pool is None:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            yield client
        return

    from .skydrive import connection

    identity = _identity(*connection(provider))
    previous = pool.get(provider)
    if previous is None or previous.identity != identity:
        pool[provider] = _Provider(identity)
    entry = pool[provider]
    entry.active += 1
    try:
        if previous is not None and previous is not entry and not previous.active:
            await previous.close()
        yield entry.client(timeout)
    finally:
        entry.active -= 1
        if not entry.active and pool.get(provider) is not entry:
            await entry.close()
