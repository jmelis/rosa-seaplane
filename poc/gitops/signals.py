"""Accelerated continuous-health measurement. No real metrics backend is queried."""

from dataclasses import dataclass


@dataclass
class Monitor:
    members: frozenset[str]
    minutes: int = 30
    revision: str = ""
    start: int | None = None
    last: int | None = None

    def observe(self, revision, minute, ready, health, samples):
        if self.last is not None and minute < self.last:
            raise ValueError("The simulation clock must advance")
        if revision != self.revision or (
            self.last is not None and minute > self.last + 1
        ):
            self.start = None
        self.revision, self.last = revision, minute
        # Each tick is one minute. Require a fresh, green sample per expected member.
        phase = (
            "success"
            if self.members
            and samples.keys() == self.members
            and all(v is True for v in samples.values())
            else ("failure" if False in samples.values() else "pending")
        )
        if not ready or health != "Healthy" or phase != "success":
            self.start = None
        elif self.start is None:
            self.start = minute
        return {
            "prometheus": phase,
            "soak": "success"
            if self.start is not None and minute - self.start >= self.minutes
            else "pending",
        }
