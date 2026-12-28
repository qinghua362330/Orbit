"""Bounded pre-initialization for one managed CLI owner. No model requests."""

import os
import threading
from collections import Counter, deque
from pathlib import Path
from typing import NamedTuple

from schema import MODELS, session_profile

# Legacy foreground limit, and the fixed ceiling for idle and blank workers.
# Larger machines can only spend extra permits on admitted foreground turns.
TURNS = 4
MAX_TURNS = 12
DRAIN_TIMEOUT = 6


def resource_limit():
    """Estimate a foreground ceiling from Linux resources, never host size alone."""
    try:
        mem = Path("/proc/meminfo").read_text(encoding="ascii")
        total = int(mem.split("MemTotal:")[1].split()[0]) // 1024
        cores = len(os.sched_getaffinity(0))
        root = Path("/sys/fs/cgroup")

        def read(path):
            return path.read_text(encoding="ascii").strip()

        try:
            controllers = read(root / "cgroup.controllers").split()
        except FileNotFoundError:
            # Older private Docker cgroup namespaces expose separate v1 mounts.
            total = min(total, int(read(root / "memory/memory.limit_in_bytes")) >> 20)
            cpu = root / "cpu"
            quota = int(read(cpu / "cpu.cfs_quota_us"))
            if quota != -1:
                cores = min(cores, quota // int(read(cpu / "cpu.cfs_period_us")))
        else:
            if not {"memory", "cpu"} <= set(controllers):
                return TURNS
            # A KVM guest generally runs in a systemd service cgroup. Include
            # every ancestor as well as the container namespace's own limit.
            group = next(
                s[3:]
                for s in read(Path("/proc/self/cgroup")).splitlines()
                if s.startswith("0::/")
            )
            parts = Path(group).parts[1:]
            if ".." in parts or len(parts) > 32:
                return TURNS
            for depth in range(len(parts) + 1):
                folder = root.joinpath(*parts[:depth])
                try:
                    limit = read(folder / "memory.max")
                except FileNotFoundError:
                    # Only the true host cgroup root lacks both limit files.
                    if depth or not parts or (folder / "cpu.max").exists():
                        return TURNS
                    continue
                if limit != "max":
                    total = min(total, int(limit) >> 20)
                quota, period = read(folder / "cpu.max").split()
                if quota != "max":
                    cores = min(cores, int(quota) // int(period))
        # Keep existing small guests at or below four. For higher limits
        # budget 1 GiB overhead and 512 MiB per active CLI, at most two/core.
        memory = max(TURNS, (total - 1024) // 512)
        if total < 1536:
            memory = 2 if total >= 1024 else 1
        return max(1, min(MAX_TURNS, cores * 2, memory))
    except (
        AttributeError,
        IndexError,
        OSError,
        StopIteration,
        ValueError,
        ZeroDivisionError,
    ):
        return TURNS


def available_mib():
    """Consider the guest kernel and the container limit, whichever is lower."""
    try:
        mem = Path("/proc/meminfo").read_text(encoding="ascii")
        available = int(mem.split("MemAvailable:")[1].split()[0]) // 1024
    except (IndexError, ValueError, OSError):
        return None
    root = Path("/sys/fs/cgroup")
    try:
        limit = (root / "memory.max").read_text().strip()
        if limit != "max":
            current = int((root / "memory.current").read_text())
            # Conservatively count even reclaimable page cache as used.
            available = min(available, (int(limit) - current) // (1024 * 1024))
    except (OSError, ValueError):
        pass
    return max(0, available)


class Preset(NamedTuple):
    model: str
    tokens: int = 4096
    effort: str | None = None

    def key(self):
        return self.tokens, session_profile(self.model, effort=self.effort)

    def options(self):
        body = {"model": self.model, "max_tokens": self.tokens, "auto_claim": True}
        if self.effort:
            body["output_config"] = {"effort": self.effort}
        return body


class ResidentPool:
    """All policy changes run under Gateway.lock. Never wait on it for a PID."""

    def __init__(self):
        # Include launching and retiring workers. A close request alone is
        # not proof that a CLI has exited.
        self.members = set()
        self.changed = threading.Event()
        self.recent = deque(maxlen=TURNS)
        self.aliases = {}
        self.discovery_needed = True
        self.pressure = "normal"
        self.resources = TURNS
        self.headroom = TURNS
        self.blanks = TURNS
        self.check_memory(available_mib())

    def reset(self):
        self.recent.clear()
        self.aliases.clear()
        self.discovery_needed = True

    def collect(self, running):
        def active(slot):
            if slot in running:
                return True
            terminal = slot.terminal
            return terminal is not None and terminal.process.poll() is None

        self.members = {s for s in self.members if active(s)}

    def has_room(self, running, previous, limit=TURNS):
        self.changed.clear()
        self.collect(running)
        return previous in self.members or len(self.members) < max(TURNS, limit) + TURNS

    @property
    def max_turns(self):
        if self.pressure == "critical":
            return 1
        if self.pressure == "low":
            return min(2, self.resources)
        return min(self.resources, self.headroom)

    def check_memory(self, available, ready=0, active=0):
        # Leave 512 MiB for real work and budget 192 MiB per additional
        # blank. Count existing blanks only once. Start refilling well above
        # the threshold for shedding, never the entire pool on a small rise.
        if available is None:
            self.headroom = TURNS
            return
        # New foreground launches can consume much more than an idle CLI.
        # Count running processes whose memory the kernel already deducted.
        # Never spend the same remainder on each member of a concurrent burst.
        self.headroom = max(TURNS, active + max(0, available - 512) // 512)
        if available < 256 or (self.pressure == "critical" and available < 384):
            self.pressure = "critical"
            self.blanks = 0
        elif available < 448:
            self.pressure = "low"
            self.blanks = 0
        elif available >= 704:
            self.pressure = "normal"
            self.blanks = min(TURNS, ready + (available - 512) // 192)
        else:
            self.pressure = "low"
            self.blanks = min(self.blanks, ready)

    @property
    def chats(self):
        return 1 if self.pressure == "critical" else TURNS

    def discover(self, models):
        # The initialize reply can include account data. Keep only model
        # aliases already validated by cli_models, never that reply.
        self.discovery_needed = False
        if models:
            self.aliases = {a: m for m, _, a in models if a in MODELS}

    def observe(self, req, saved):
        # Only learn from a completed plain launch. Never store a request,
        # a system prompt, an arbitrary model name, tools or any user data.
        if req.model not in MODELS and req.model not in self.aliases.values():
            return
        preset = Preset(req.model, req.tokens, req.effort)
        if (req.tokens, req.profile) != preset.key():
            return None
        self.recent.appendleft(preset)
        # A full pool with the wrong presets would otherwise never adapt.
        # Require repeated demand, then exchange at most one unused spare
        # per successful new conversation. Never take a named reservation.
        if not self.blanks or self.recent.count(preset) < 2:
            return None
        wanted = Counter(p.key() for p in self.preferences())
        surplus = None
        for slot in saved:
            if not slot.standby:
                continue
            key = slot.tokens, slot.profile
            if wanted[key]:
                wanted[key] -= 1
            else:
                surplus = slot
        return surplus if wanted[preset.key()] else None

    def preferences(self):
        opus = Preset(self.aliases.get("opus", "opus"))
        sonnet = Preset(self.aliases.get("sonnet", "sonnet"))
        return (*self.recent, Preset("sonnet"), opus, sonnet, opus)[:TURNS]

    def next_blank(self, saved):
        # Slots with a CLI alias and a resolved version are not interchangeable.
        ready = Counter((s.tokens, s.profile) for s in saved if s.standby)
        for preset in self.preferences():
            key = preset.key()
            if not ready[key]:
                return preset
            ready[key] -= 1
        return None
