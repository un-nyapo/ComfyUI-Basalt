"""Admission for one unmeasured, non-evicting Managed cold generation."""

from dataclasses import dataclass

from ..types import BasaltError, ErrorCode
from .memory_observation import RAM

# Basalt 0.7.3/0.8.0 kVramFloorMib on native Linux. This is operating room,
# not a model budget or a tolerance for discrepancies in NVML accounting.
VRAM_FLOOR = 128 << 20


def available_for(free, floor, minimum, extra=0):
    """A complete minimum may already include room; a disjoint cost must leave it."""
    return free >= max(minimum, floor + extra)


@dataclass
class SharedColdLoad:
    ram: RAM
    minimum: int
    lowest_other: int | None = None
    highest_other: int = 0
    roles: tuple | None = None
    own_bytes: int | None = None
    total: int | None = None
    next_sample: float = 0
    child_scope: bool = False
    chat_engine: frozenset | None = None
    measurement: "TrialMeasurement | None" = None
    pending_load: tuple | None = None
    pending_chat: tuple | None = None
    pending_sleep: tuple | None = None

    @property
    def floor(self):
        variation = 0 if self.lowest_other is None else self.highest_other - self.lowest_other
        return VRAM_FLOOR + variation

    def sample(self, gpu, self_identity, owned, *, allow_owned=False, monitoring=False):
        observed_own = sum(row.used for row in gpu.rows if owned.get(row.pid) == row.started)
        if not allow_owned and observed_own:
            raise BasaltError(ErrorCode.VRAM, "Managed GPU is still occupied before shared Cold Load.")
        counted = sum(row.used for row in gpu.rows)
        if (gpu.total <= 0 or not 0 <= gpu.free <= gpu.total or not counted <= gpu.used <= gpu.total - gpu.free
                or (self.total is not None and gpu.total != self.total)):
            raise BasaltError(ErrorCode.OBSERVATION, "Inconsistent Managed GPU memory accounting.")
        self.total = gpu.total
        own = None
        roles = []
        for row in gpu.rows:
            if owned.get(row.pid) == row.started:
                continue
            identity = (row.pid, row.started)
            if row.pid == self_identity[0]:
                if identity != self_identity or not row.compute or row.graphics:
                    raise BasaltError(ErrorCode.OBSERVATION, "Cannot identify the ComfyUI GPU process.")
                own = row.used
            elif row.compute or not row.graphics:
                raise BasaltError(ErrorCode.VRAM, "External Compute is active on the Managed GPU.")
            roles.append((identity, row.compute, row.graphics))
        roles = tuple(roles)
        if self.roles is not None and (own != self.own_bytes or (monitoring and roles != self.roles)):
            raise BasaltError(ErrorCode.OBSERVATION, "Unowned GPU process identity or ComfyUI occupancy changed.")
        other = gpu.used - observed_own
        low = other if self.lowest_other is None else min(self.lowest_other, other)
        self.lowest_other, self.highest_other = low, max(self.highest_other, other)
        return roles, own

    def admit(self, first, second, minimum, *, chat=False, extra=0):
        free = min(first.free, second.free)
        if free < minimum or free < extra:
            raise BasaltError(ErrorCode.VRAM, "Insufficient VRAM for a known Managed requirement.")
        if not available_for(free, self.floor, minimum, extra) or (
                not chat and free - self.floor <= max(first.used, second.used)):
            raise BasaltError(ErrorCode.VRAM, "Shared Managed trial has insufficient measured VRAM headroom.")


@dataclass
class TrialMeasurement:
    ram: RAM
    free: int
    owned: int
    other: tuple
    residual: int
    peak: tuple[int, int] = (0, 0)
    pids: frozenset = frozenset()
    valid: bool = True

    @staticmethod
    def partition(gpu, owned):
        related = tuple(row for row in gpu.rows if owned.get(row.pid) == row.started)
        other = tuple(row for row in gpu.rows if owned.get(row.pid) != row.started)
        residual = gpu.used - sum(row.used for row in gpu.rows)
        return related, other, residual

    @classmethod
    def start(cls, ram, gpu, owned):
        related, other, residual = cls.partition(gpu, owned)
        return cls(ram, gpu.free, sum(row.used for row in related), other, residual,
                   pids=frozenset((row.pid, row.started) for row in related if row.used))

    def sample(self, ram, gpu, owned):
        related, other, residual = self.partition(gpu, owned)
        pids = frozenset((row.pid, row.started) for row in related if row.used)
        if other != self.other or residual != self.residual or (self.pids and self.pids != pids):
            self.valid = False
        if pids:
            self.pids = pids
        charges = dict(self.ram.charges)
        host = max([0, self.ram.available - ram.available]
                   + [charge - charges[group] for group, charge in ram.charges])
        device = max(self.free - gpu.free, sum(row.used for row in related) - self.owned)
        self.peak = max(self.peak[0], host), max(self.peak[1], device)
