"""EOT/HOT packets collapsed into status segments, and stops and starts from them.

Each packet already carries the status rail/eot.py gave it at ingest, judged with the same unit's
previous packet. Here statuses are grouped into the states a person asks about:

  moving                     moving (moving, or moving with a service reduction)
  stopped_brakes_released    stopped, brake pipe charged (>= 75 psig)
  stopped_brakes_applied     stopped with a service or heavy reduction
  emergency                  brake pipe vented (emergency_moving / emergency_stopped)
  no_air                     an uncharged EOT (~0 psig with no recent charge): stored cars, not a train
  unknown                    no pressure or motion in the packet, HOT/DPU packets

Consecutive packets in the same state make one segment. A silence longer than GAP (the unit was
out of range, or the receiver heard nothing) ends the segment, and the next one starts fresh, so
a segment never claims a state for a time nobody heard.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

GAP = timedelta(minutes=15)
STOP_STATES = ("stopped_brakes_released", "stopped_brakes_applied")

STATE_OF = {
    "moving": "moving", "moving_braking": "moving",
    "stopped_released": "stopped_brakes_released",
    "stopped_service": "stopped_brakes_applied", "stopped_heavy": "stopped_brakes_applied",
    "emergency_moving": "emergency", "emergency_stopped": "emergency",
    "no_air": "no_air",
}
LABEL = {
    "moving": "moving",
    "stopped_brakes_released": "stopped, brakes released",
    "stopped_brakes_applied": "stopped, brakes applied",
    "emergency": "EMERGENCY (brake pipe vented)",
    "no_air": "no air (uncharged EOT)",
    "unknown": "unknown",
}


def state_of(status: str | None, emergency: bool | None = False) -> str:
    if emergency:
        return "emergency"
    return STATE_OF.get(status or "", "unknown")


@dataclass
class Packet:
    ts: datetime
    unit_id: int | None
    device: str
    status: str | None
    emergency: bool
    psi: int | None
    motion: bool | None
    id: int | None = None


@dataclass
class Segment:
    unit_id: int | None
    device: str
    state: str
    start: datetime
    end: datetime
    packets: int = 0
    psi_first: int | None = None
    psi_last: int | None = None
    psi_min: int | None = None
    psi_max: int | None = None
    statuses: dict[str, int] = field(default_factory=dict)
    after_gap: bool = False            # the unit wasn't heard for more than GAP before this one
    first_id: int | None = None

    def add(self, p: Packet) -> None:
        self.packets += 1
        self.end = p.ts
        if p.status:
            self.statuses[p.status] = self.statuses.get(p.status, 0) + 1
        if p.psi is not None:
            if self.psi_first is None:
                self.psi_first = p.psi
            self.psi_last = p.psi
            self.psi_min = p.psi if self.psi_min is None else min(self.psi_min, p.psi)
            self.psi_max = p.psi if self.psi_max is None else max(self.psi_max, p.psi)

    @property
    def duration_s(self) -> float:
        return (self.end - self.start).total_seconds()


def segments(packets: list[Packet], gap: timedelta = GAP) -> list[Segment]:
    """One unit's (or several units') packets, in time order, collapsed per unit and device."""
    out: list[Segment] = []
    cur: dict[tuple, Segment] = {}
    for p in sorted(packets, key=lambda x: (x.ts, x.id or 0)):
        key = (p.device, p.unit_id)
        st = state_of(p.status, p.emergency)
        seg = cur.get(key)
        gapped = seg is not None and p.ts - seg.end > gap
        if seg is None or gapped or seg.state != st:
            seg = Segment(unit_id=p.unit_id, device=p.device, state=st, start=p.ts, end=p.ts,
                          after_gap=gapped, first_id=p.id)
            out.append(seg)
            cur[key] = seg
        seg.add(p)
    return out


@dataclass
class Stop:
    unit_id: int | None
    start: datetime
    end: datetime                      # the last packet still stopped
    states: list[str]
    psi_min: int | None
    moved_at: datetime | None          # the first moving packet after it (None: not seen moving again)
    emergency: bool

    @property
    def duration_s(self) -> float:
        return ((self.moved_at or self.end) - self.start).total_seconds()


def stops(segs: list[Segment], min_s: float = 60.0) -> list[Stop]:
    """Stops per unit: a run of stopped (or emergency-stopped) segments with no gap inside, from
    the first stopped packet to the first moving packet after it. Shorter than `min_s` (and never
    seen moving again within the window, or moving right after) is noise and is left out, unless
    it is an emergency."""
    by_unit: dict[tuple, list[Segment]] = {}
    for s in segs:
        if s.device == "EOT":
            by_unit.setdefault((s.device, s.unit_id), []).append(s)
    out: list[Stop] = []
    for (_dev, unit), ss in by_unit.items():
        i = 0
        while i < len(ss):
            s = ss[i]
            if s.state in STOP_STATES or (s.state == "emergency" and s.statuses.get("emergency_stopped")):
                j = i
                states = [s.state]
                psi = [s.psi_min] if s.psi_min is not None else []
                emerg = s.state == "emergency"
                while j + 1 < len(ss) and not ss[j + 1].after_gap and (
                        ss[j + 1].state in STOP_STATES or ss[j + 1].state == "emergency"):
                    j += 1
                    states.append(ss[j].state)
                    if ss[j].psi_min is not None:
                        psi.append(ss[j].psi_min)
                    emerg = emerg or ss[j].state == "emergency"
                nxt = ss[j + 1] if j + 1 < len(ss) else None
                moved = nxt.start if nxt is not None and nxt.state == "moving" and not nxt.after_gap else None
                st = Stop(unit_id=unit, start=s.start, end=ss[j].end, states=list(dict.fromkeys(states)),
                          psi_min=min(psi) if psi else None, moved_at=moved, emergency=emerg)
                if st.duration_s >= min_s or emerg:
                    out.append(st)
                i = j + 1
            else:
                i += 1
    return sorted(out, key=lambda x: x.start)


def fmt_duration(s: float) -> str:
    m = int(round(s / 60))
    if m < 60:
        return f"{m} min"
    return f"{m // 60} h {m % 60:02d} min"
