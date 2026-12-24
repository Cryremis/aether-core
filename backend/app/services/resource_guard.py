"""Fair resource admission across sessions of a standalone runtime."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass


@dataclass(frozen=True, eq=False)
class Claim:
    platform: int | None
    family: str
    key: str | None
    write: bool

    def conflicts(self, other):
        return (self.platform == other.platform and self.family == other.family
                and (self.key is None or other.key is None or self.key == other.key)
                and (self.write or other.write))


class Admission:
    def __init__(self):
        self.changed = asyncio.Condition()
        self.claims = []

    @asynccontextmanager
    async def hold(self, claim):
        async with self.changed:
            self.claims.append(claim)
            try:
                # Earlier conflicting waiters keep their place, including writers.
                async with asyncio.timeout(30):
                    await self.changed.wait_for(lambda: not any(
                        claim.conflicts(c) for c in self.claims[:self.claims.index(claim)]))
            except BaseException:
                self.claims.remove(claim)
                self.changed.notify_all()
                raise
        try:
            yield
        finally:
            async with self.changed:
                self.claims.remove(claim)
                self.changed.notify_all()


@asynccontextmanager
async def resource_guard(session, descriptor, arguments):
    tags = descriptor.get("tags") or ()
    spec = [t for t in tags if t.startswith("resource:")]
    if not spec:
        yield
        return
    if len(spec) != 1 or spec[0].count(":") != 2:
        raise ValueError("Invalid resource declaration")
    _, family, field = spec[0].split(":")
    value = arguments.get(field) if field != "*" else None
    key = (str(value).strip() or None) if type(value) in (str, int) else None
    claim = Claim(session.platform_id, family, key, "execution:parallel-read" not in tags)
    loop = asyncio.get_running_loop()
    admission = getattr(loop, "_tool_admission", None)
    if admission is None:
        admission = Admission()
        loop._tool_admission = admission
    async with admission.hold(claim):
        yield
