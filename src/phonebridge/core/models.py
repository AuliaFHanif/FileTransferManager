from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Class(str, Enum):
    KEEP = "keep"
    SKIP_EXT = "skip_ext"
    SKIP_DIR = "skip_dir"
    SKIP_HIDDEN = "skip_hidden"
    ZERO = "zero"
    SIZE_UNKNOWN = "size_unknown"
    DUP_N = "dup_n"
    UNREADABLE = "unreadable"


class Direction(str, Enum):
    PHONE_TO_PC = "phone_to_pc"
    PC_TO_PHONE = "pc_to_phone"


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"
    WAITING_DEVICE = "waiting_device"
    SKIP_PRESENT = "skip_present"


@dataclass(frozen=True)
class Entry:
    name: str
    is_dir: bool = False
    size: int = 0
    mtime: str = ""
    is_hidden: Optional[bool] = None
    rel: str = ""


@dataclass(frozen=True)
class DestFile:
    rel: str
    size: int
    mtime: float = 0.0
    name_size: str = ""


@dataclass(frozen=True)
class PlanItem:
    rel: str
    name: str
    size: int
    action: str
    reason: str = ""
    cls: Class = Class.KEEP


@dataclass
class PlanCounters:
    wanted: int = 0
    needed: int = 0
    needed_bytes: int = 0
    present: int = 0
    duplicate: int = 0
    to_copy: int = 0
    filtered_out_by_reason: dict[str, int] = field(default_factory=dict)
    n_variant_skipped: int = 0
    zero_skipped: int = 0


@dataclass
class PlanResult:
    counters: PlanCounters
    items: list[PlanItem] = field(default_factory=list)


@dataclass
class Job:
    id: int
    direction: Direction
    src: str
    dst: str
    size: int
    name: str
    state: str = "queued"
    bytes: int = 0
    attempts: int = 0
    error: str = ""
    created: str = ""
    updated: str = ""
