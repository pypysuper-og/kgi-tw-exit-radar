"""One calibrated time base for the live market session. Never sets the OS clock."""
import asyncio
from dataclasses import dataclass
from ipaddress import ip_address
from itertools import combinations
import secrets
import socket
from statistics import median
import struct
import sys
import time


SOURCES = ('time.stdtime.gov.tw', 'time.cloudflare.com', 'ntp.nict.jp', 'time.nist.gov')
POLL_SECONDS = 30 * 60
RETRY_SECONDS = 5 * 60
HOLD_SECONDS = 2 * 60 * 60
MAX_OFFSET = 60.0
MAX_SPREAD = .250
MAX_RTT = .500
NTP_EPOCH = 2_208_988_800
ERA = 1 << 32


@dataclass(frozen=True)
class Sample:
    source: str
    # UTC Unix seconds at monotonic zero. A later OS time adjustment is not added again.
    origin: float
    rtt: float
    peer: str = ''


class Refused(ValueError):
    """Stop asking a server which explicitly declines service."""


def decode(host, reply, nonce, sent, received, local, *, peer=''):
    if len(reply) < 48 or reply[24:32] != nonce:
        raise ValueError('unmatched reply')
    header, stratum = reply[:2]
    if header & 7 != 4 or (header >> 3) & 7 not in (3, 4):
        raise ValueError('unexpected server mode or version')
    if stratum == 0:
        raise Refused('server refused query')
    if header >> 6 == 3 or stratum > 15:
        raise ValueError('server unsynchronized')
    delay, dispersion = struct.unpack('!iI', reply[4:12])
    if abs(delay) / 131072 + dispersion / 65536 > 1:
        raise ValueError('server time uncertainty too large')
    rtt = received - sent
    if not 0 <= rtt <= MAX_RTT:
        raise ValueError('unreliable round trip')
    t2, t3 = struct.unpack('!QQ', reply[32:48])
    if not t2 or not t3:
        raise ValueError('missing server timestamps')

    def unix(t):
        stamp = t / ERA - NTP_EPOCH
        return stamp + round((local - stamp) / ERA) * ERA

    inbound, outbound = unix(t2), unix(t3)
    if not 0 <= outbound - inbound <= rtt + .002:
        raise ValueError('invalid processing time')
    # The two midpoints give the NTP offset without trusting the wall clock during I/O.
    return Sample(host, (inbound + outbound - sent - received) / 2, rtt, peer)


async def probe(host):
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        addresses = await loop.getaddrinfo(host, 123, type=socket.SOCK_DGRAM)
        addresses = [entry for entry in addresses if ip_address(entry[4][0]).is_global]
        if not addresses:
            raise OSError('no time service address')
        family, kind, protocol, _, address = addresses[0]
        with socket.socket(family, kind, protocol) as sock:
            sock.setblocking(False)
            await loop.sock_connect(sock, address)
            nonce = secrets.token_bytes(8)
            request = b'\x23' + bytes(39) + nonce
            sent = time.monotonic()
            await loop.sock_sendall(sock, request)
            reply = await loop.sock_recv(sock, 512)
            return decode(host, reply, nonce, sent, time.monotonic(), time.time(), peer=address[0])


def consensus(samples):
    # Only count each operator once. No single host, split vote or ambiguous chain.
    sources = {s.source: s for s in samples}
    values = sorted({s.peer or s.source: s.origin for s in sources.values()}.values())
    for size in range(len(values), max(1, len(values) // 2), -1):
        groups = [g for g in combinations(values, size) if g[-1] - g[0] <= MAX_SPREAD]
        if groups:
            return (median(groups[0]), size) if len(groups) == 1 else None
    return None


@dataclass(frozen=True)
class Fix:
    origin: float
    checked: float
    sources: int
    adjustment: float = 0

    def instant(self, tick):
        # Move smoothly between good observations. Each refresh spans at most 250 ms.
        return self.origin + tick - self.adjustment * max(0., 1 - (tick - self.checked) / 30)


def _sleep_bias():
    """Measure accumulated Windows sleep time independently of clock adjustments."""
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        kernel = ctypes.windll.kernel32
        uptime = kernel['GetTickCount64']
        uptime.restype = ctypes.c_uint64
        awake = ctypes.c_uint64()
        if kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake)):
            return uptime() / 1000 - awake.value / 10_000_000
    except (AttributeError, ImportError, OSError):
        pass
    return None


class MarketClock:
    """The event loop owns polling. SDK callbacks only read the last immutable fix."""
    def __init__(self, *, query=probe, monotonic=time.monotonic, wall=time.time):
        self.query, self.monotonic, self.wall = query, monotonic, wall
        self.fix = None
        self.issue = 'checking'
        self.refused = set()
        self.first_check = asyncio.Event()
        self._requested = asyncio.Event()
        self._polling = False
        self._next_extra_check = 0.
        self._last_resume_check = None
        self._last_sleep_bias = None

    async def refresh(self):
        hosts = [h for h in SOURCES if h not in self.refused]
        replies = await asyncio.gather(*(self.query(h) for h in hosts), return_exceptions=True)
        self.refused.update(h for h, r in zip(hosts, replies) if isinstance(r, Refused))
        good = [r for r in replies if isinstance(r, Sample)]
        match = consensus(good)
        if not match:
            self.issue = 'disagreement' if len(good) >= 2 else 'unavailable'
            return
        origin, count = match
        tick = self.monotonic()
        if abs(origin + tick - self.wall()) > MAX_OFFSET:
            self.issue = 'out_of_range'
            return
        previous = self.fix
        adjustment = 0.
        if previous and 0 <= tick - previous.checked < HOLD_SECONDS:
            adjustment = origin + tick - previous.instant(tick)
            if abs(adjustment) > MAX_SPREAD:
                self.issue = 'disagreement'
                return
        self.fix = Fix(origin, tick, count, adjustment)
        self.issue = None

    def request_check(self, *, resumed=False):
        # Only a confirmed wake can bypass a pending retry or the pool-wide cooldown.
        tick = self.monotonic()
        if not resumed and (self._polling or self.issue or tick < self._next_extra_check):
            return
        self._next_extra_check = tick + RETRY_SECONDS
        self._requested.set()

    def check_resume(self):
        # Piggyback on the existing feed loop, without another background timer.
        tick = self.monotonic()
        if self._last_resume_check is None or tick - self._last_resume_check < 1:
            return
        bias = _sleep_bias()
        if bias is not None and self._last_sleep_bias is not None:
            if bias - self._last_sleep_bias > .25:  # Allow for Windows timer granularity.
                self.request_check(resumed=True)
        elif tick - self._last_resume_check >= 5:
            # A long stall alone is weaker evidence. Respect the normal retry limits.
            self.request_check()
        self._last_sleep_bias, self._last_resume_check = bias, tick

    async def run(self, connected=None):
        while connected is None or connected():
            self._requested.clear()
            self._last_sleep_bias, self._last_resume_check = _sleep_bias(), self.monotonic()
            self._polling = True
            try:
                await self.refresh()
            finally:
                self._polling = False
                self.first_check.set()
            try:
                async with asyncio.timeout(RETRY_SECONDS if self.issue else POLL_SECONDS):
                    await self._requested.wait()
            except TimeoutError:
                pass

    def now(self, local):
        fix = self.fix
        if fix is None:
            return local
        tick = self.monotonic()
        if not 0 <= tick - fix.checked < HOLD_SECONDS:
            return local
        return local.fromtimestamp(fix.instant(tick), local.tzinfo)

    def status(self):
        fix = self.fix
        tick = self.monotonic()
        age = tick - fix.checked if fix else None
        current = fix and 0 <= age < HOLD_SECONDS
        state = ('holdover' if self.issue else 'synced') if current else ('expired' if fix else self.issue)
        return dict(state=state, issue=self.issue, sources=fix.sources if fix else 0,
                    age_seconds=int(age) if age is not None else None,
                    correction_seconds=round(fix.instant(tick) - self.wall(), 3) if current else None)
