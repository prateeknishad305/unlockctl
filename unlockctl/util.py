"""Small filesystem / process helpers.

Every path used by the tool goes through these helpers so that a test can
point the whole tool at a fake root directory instead of /.
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
from typing import List, Optional, Sequence, Tuple

CMD_TIMEOUT = 30


def join(root: str, path: str) -> str:
    """Join a rooted path."""
    if root == "/":
        return path
    return os.path.join(root, path.lstrip("/"))


def read_text(path: str, root: str = "/") -> Optional[str]:
    try:
        with open(join(root, path), "r", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def write_text(path: str, value: str, root: str = "/") -> bool:
    ok, _ = write_text_err(path, value, root)
    return ok


def write_text_err(path: str, value: str, root: str = "/") -> Tuple[bool, str]:
    """Write a file, returning (ok, error message)."""
    target = join(root, path)
    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "w") as fh:
            fh.write(value)
        return True, ""
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return False, "permission denied"
        if exc.errno == errno.EINVAL:
            return False, "invalid value rejected by driver"
        if exc.errno == errno.EIO:
            return False, "I/O error (register is locked by firmware)"
        if exc.errno == errno.ENODEV:
            return False, "device not present"
        return False, str(exc)


def read_int(path: str, root: str = "/") -> Optional[int]:
    raw = read_text(path, root)
    if raw is None:
        return None
    try:
        return int(raw.strip(), 0)
    except ValueError:
        return None


def read_ints(path: str, root: str = "/") -> List[int]:
    raw = read_text(path, root)
    if raw is None:
        return []
    out: List[int] = []
    for token in raw.replace(",", " ").split():
        try:
            out.append(int(token, 0))
        except ValueError:
            continue
    return out


def exists(path: str, root: str = "/") -> bool:
    return os.path.exists(join(root, path))


def listdir(path: str, root: str = "/") -> List[str]:
    try:
        return sorted(os.listdir(join(root, path)))
    except OSError:
        return []


def glob_paths(pattern: str, root: str = "/") -> List[str]:
    import glob as _glob

    return sorted(_glob.glob(join(root, pattern)))


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def run(cmd: Sequence[str], timeout: int = CMD_TIMEOUT) -> Tuple[int, str, str]:
    """Run a command, returning (rc, stdout, stderr). Never raises."""
    try:
        proc = subprocess.run(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError:
        return 127, "", "not found: {0}".format(cmd[0])
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after {0}s".format(timeout)
    except OSError as exc:
        return 126, "", str(exc)
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    return proc.returncode, out, err


def online_cpus(root: str = "/") -> List[int]:
    """CPU ids that are currently online."""
    base = "/sys/devices/system/cpu"
    cpus: List[int] = []
    for name in listdir(base, root):
        if not name.startswith("cpu") or not name[3:].isdigit():
            continue
        cpu = int(name[3:])
        state = read_text("{0}/{1}/online".format(base, name), root)
        if state is None or state.strip() == "1":
            cpus.append(cpu)
    return sorted(cpus)


def cpu_model(root: str = "/") -> Optional[str]:
    """CPU model name from /proc/cpuinfo, if present."""
    raw = read_text("/proc/cpuinfo", root)
    if not raw:
        return None
    for line in raw.splitlines():
        if ":" in line and line.split(":", 1)[0].strip() in ("model name", "Model"):
            return line.split(":", 1)[1].strip()
    return None


def cpu_vendor(root: str = "/") -> Optional[str]:
    raw = read_text("/proc/cpuinfo", root)
    if not raw:
        return None
    for line in raw.splitlines():
        if ":" in line and line.split(":", 1)[0].strip() in ("vendor_id", "CPU implementer"):
            return line.split(":", 1)[1].strip()
    return None


def is_root() -> bool:
    return os.geteuid() == 0
