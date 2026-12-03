"""Keys for runs and cycles.

A replicate is session + bead + tether, so the same bead name in two sessions is never the same key.
``run_uid`` is a derived string for display and file names only. It is never the sole key.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, order=True)
class RunKey:
    session: str
    bead: str
    tether: str
    run: str

    @property
    def run_uid(self) -> str:
        return f"{self.session}/{self.bead}/{self.tether}/{self.run}"

    @property
    def replicate(self) -> tuple[str, str, str]:
        """The DFS replicate key: session, bead, tether."""
        return (self.session, self.bead, self.tether)

    def as_dict(self) -> dict[str, str]:
        return {"session": self.session, "bead": self.bead, "tether": self.tether, "run": self.run}


@dataclass(frozen=True, order=True)
class CycleKey:
    session: str
    bead: str
    tether: str
    run: str
    cycle: int

    @property
    def run_key(self) -> RunKey:
        return RunKey(self.session, self.bead, self.tether, self.run)

    def as_dict(self) -> dict[str, object]:
        d: dict[str, object] = self.run_key.as_dict()
        d["cycle"] = self.cycle
        return d
