"""Keep the PC responsive by limiting the processor and memory an installer can use."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid


def physical_cores() -> list[list[int]]:
    """Logical CPUs grouped by the physical core they belong to."""
    cores: dict[str, list[int]] = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        siblings = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
        key = siblings.read_text().strip() if siblings.is_file() else str(cpu)
        cores.setdefault(key, []).append(cpu)
    return list(cores.values())


def cpu_prefix(max_cores: int) -> list[str]:
    """Command prefix that keeps a program, and all it starts, on a few cores at low priority."""
    cpus = [cpu for core in physical_cores()[-max_cores:] for cpu in core]
    prefix: list[str] = []
    for tool, args in (
        ("taskset", ["-c", ",".join(map(str, cpus))]),
        ("nice", ["-n", "15"]),
        ("ionice", ["-c", "3"]),
    ):
        if path := shutil.which(tool):
            prefix += [path, *args]
    return prefix


def scope_prefix(max_memory_gb: int) -> list[str]:
    """Command prefix that limits memory, for programs that stay in the scope they start in."""
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        return []
    return [
        systemd_run, "--user", "--scope", "--quiet", "--collect", f"--unit=gamecask-install-{uuid.uuid4().hex}",
        "-p", f"MemoryHigh={max_memory_gb}G", "--",
    ]


def limit_memory(pid: int, limit: str) -> bool:
    """Set the memory limit (like `6G` or `infinity`) of the install `pid` belongs to.

    Flatpak puts each run in a systemd scope of its own, so this cannot be set beforehand.
    Past the limit, memory is moved to swap instead of being taken from other programs.
    Returns whether it was applied.
    """
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return False
    match = re.search(
        r"/((?:app-flatpak-com\.usebottles\.bottles-\d+|gamecask-install-[0-9a-f]+)\.scope)\s*$", cgroup
    )
    if not match:
        return False
    return subprocess.run(
        ["systemctl", "--user", "set-property", "--runtime", match[1], f"MemoryHigh={limit}"],
        capture_output=True, timeout=10, check=False,
    ).returncode == 0


def lift_cpu_limit(pid: int) -> None:
    """Let a running program use every core. New threads and programs it starts follow it.

    Its `nice` value stays, as only root can undo that, so other programs still come first.
    """
    everything = os.sched_getaffinity(0)
    try:
        threads = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return
    for thread in threads:
        try:
            if os.sched_getaffinity(thread) != everything:
                os.sched_setaffinity(thread, everything)
        except OSError:
            continue
    if threads and (ionice := shutil.which("ionice")):
        subprocess.run([ionice, "-c", "2", "-p", *map(str, threads)], capture_output=True, timeout=10, check=False)
