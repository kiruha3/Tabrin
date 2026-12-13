import asyncio
from time import monotonic, time

from playwright.async_api import Error as BrowserError


class PagePreview:
    def __init__(self, page):
        self.page = page
        self.session = None
        self.lifecycle = asyncio.Lock()
        self.watchdog = None
        self.last_view = 0
        self.last_publish = 0
        self.invalidated_at = time()
        self.last_start = 0
        self.sequence = 0
        self.latest = None
        self.pointer = None

    @property
    def active(self):
        return self.session is not None

    def invalidate(self):
        self.latest = None
        self.pointer = None
        self.invalidated_at = time()
        self.last_publish = 0

    def mark(self, point):
        viewport = self.page.viewport_size
        if self.active and viewport:
            self.pointer = {'x': point['x'] / viewport['width'], 'y': point['y'] / viewport['height'], 'at': round(time() * 1000)}

    async def accept(self, session, frame):
        try:
            await session.send('Page.screencastFrameAck', {'sessionId': frame['sessionId']})
        except BrowserError:
            return
        if session is not self.session:
            return
        now = monotonic()
        stamp = frame['metadata'].get('timestamp')
        if (stamp is not None and stamp < self.invalidated_at) or now - self.last_publish < .15:
            return
        viewport = self.page.viewport_size
        if not viewport:
            return
        self.sequence += 1
        self.last_publish = now
        self.latest = {'id': self.sequence, 'image': frame['data'], 'url': self.page.url, **viewport}

    async def start(self):
        session = await self.page.context.new_cdp_session(self.page)
        self.session = session

        async def receive(frame):
            await self.accept(session, frame)

        session.on('Page.screencastFrame', receive)
        self.last_start = monotonic()
        try:
            await session.send('Page.startScreencast', {'format': 'jpeg', 'quality': 55,
                                                        'maxWidth': 1200, 'maxHeight': 900, 'everyNthFrame': 1})
        except BrowserError:
            await self.stop()
            raise

    async def stop(self):
        session, self.session = self.session, None
        self.invalidate()
        if session is None:
            return
        try:
            await session.detach()
        except BrowserError:
            pass

    async def set_page(self, page):
        async with self.lifecycle:
            await self.stop()
            self.page = page

    async def expire(self):
        while True:
            await asyncio.sleep(.2)
            async with self.lifecycle:
                if monotonic() - self.last_view >= 3:
                    await self.stop()
                    self.watchdog = None
                    return

    async def read(self, after):
        self.last_view = monotonic()
        if not self.active or (self.latest is None and self.last_view - self.last_start > 1):
            async with self.lifecycle:
                if not self.active or (self.latest is None and monotonic() - self.last_start > 1):
                    await self.stop()
                    await self.start()
                if self.watchdog is None:
                    self.watchdog = asyncio.create_task(self.expire())
        latest = self.latest
        return {'frame': latest if latest and latest['id'] > after else None, 'pointer': self.pointer}

    async def close(self):
        if self.watchdog:
            self.watchdog.cancel()
            await asyncio.gather(self.watchdog, return_exceptions=True)
            self.watchdog = None
        async with self.lifecycle:
            await self.stop()
