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


class _Pool:
    def __init__(self):
        self.current = {}
        self.retired = set()


async def startup():
    _pools.setdefault(asyncio.get_running_loop(), _Pool())


async def shutdown():
    pool = _pools.pop(asyncio.get_running_loop(), None)
    if pool is not None:
        entries = pool.retired.union(pool.current.values())
        pool.retired.clear()
        await asyncio.gather(*(entry.close() for entry in entries))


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
    previous = pool.current.get(provider)
    if previous is None or previous.identity != identity:
        pool.current[provider] = _Provider(identity)
        if previous is not None:
            pool.retired.add(previous)
    entry = pool.current[provider]
    client = entry.client(timeout)
    entry.active += 1
    try:
        if previous in pool.retired and not previous.active:
            pool.retired.remove(previous)
            await previous.close()
        yield client
    finally:
        entry.active -= 1
        if not entry.active and entry in pool.retired:
            pool.retired.remove(entry)
            await entry.close()
