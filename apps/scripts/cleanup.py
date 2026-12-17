#!/usr/bin/env python3
"""Preview disk usage. In a terminal, --apply selects all removable items by default."""

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import NamedTuple

# Use macOS tools, even from a project shell with a custom PATH or Git worktree.
SYSTEM_PATH = os.confstr("CS_PATH")

# Only caches here and validated staging/build directories qualify for automatic cleanup.
CACHES = (
    "Library/Caches/go-build",
    "Library/Caches/pnpm/metadata-v1.3",
    "Library/Caches/pnpm/metadata-full-v1.3",
    "Library/Caches/pnpm/v11/metadata",
    "Library/Caches/pnpm/v11/metadata-full",
    ".npm/_cacache",
    ".gradle/caches/build-cache-1",
)
DOCKER = "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
# These never qualify by age. Show the consequence next to each selected path.
DATA = {
    DOCKER: "Erases ALL local Docker images, containers, volumes and databases.",
    "Library/Application Support/rancher-desktop/lima": "Erases the Rancher VM and its volumes.",
    "Library/Application Support/Claude/vm_bundles": "Erases Claude VM disks and local VM data.",
    "Library/Application Support/Cursor/User/globalStorage": "Erases Cursor chats and global state.",
    "Library/Application Support/Cursor/User/workspaceStorage": "Erases Cursor workspace state.",
    "Library/Application Support/Cursor/User/History": "Erases Cursor local file history.",
    ".local/share/opencode": "Erases OpenCode chats, credentials, snapshots and local tools.",
    ".asdf/installs": "Uninstalls all asdf versions and their installed tools.",
}
STAGING = re.compile(r"openai-bundled\.staging-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
CARGO_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"


def plain(path, home):
    """Reject paths outside home, including paths through symlinks."""
    return path != home and home in path.parents and path.resolve(strict=True) == path


def open_paths():
    result = subprocess.run(
        ["lsof", "-w", "-nP", "-u", str(os.getuid()), "-F0n"],
        env={"PATH": SYSTEM_PATH}, check=True, stdout=subprocess.PIPE,
    )
    paths = {Path(os.fsdecode(f[1:])) for f in result.stdout.split(b"\0") if f.startswith(b"n/")}
    if not paths:
        raise RuntimeError("Cannot verify open files.")
    return paths


def busy_dirs():
    return {p for f in open_paths() for p in (f, *f.parents)}


def cargo_cache(path):
    tag = path / "CACHEDIR.TAG"
    manifest = path.parent / "Cargo.toml"
    if tag.is_symlink() or not tag.is_file() or manifest.is_symlink() or not manifest.is_file():
        return False
    with tag.open("rb") as f:
        return f.readline(128).rstrip() == CARGO_TAG


def ignored_and_untracked(path):
    git = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(path.parent)]
    env = {"PATH": SYSTEM_PATH, "HOME": str(Path.home()), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
    ignored = subprocess.run(git + ["check-ignore", "-q", "--", path.name + "/"],
                             env=env, stderr=subprocess.DEVNULL)
    if ignored.returncode != 0:
        return False
    tracked = subprocess.run(git + ["ls-files", "-z", "--", path.name + "/"], env=env,
                             stdout=subprocess.PIPE)
    return tracked.returncode == 0 and not tracked.stdout


def project_data(root, depth=0):
    # Cover org/repo/backend without descending into build, dependency or data trees.
    if not root.is_dir() or root.is_symlink():
        return
    local = root / ".local"
    if local.is_dir() and not local.is_symlink():
        # A running tool in one folder must not block cleanup of sibling experiments.
        # Never offer the entire tree: it can also contain patches and loose source files.
        for folder in local.iterdir():
            if folder.is_dir() and not folder.is_symlink() and not folder.name.startswith("."):
                yield folder, "project"
    if (root / "Cargo.toml").is_file() and (root / "target").is_dir():
        yield root / "target", "cargo"
    if depth < 3:
        for child in sorted(root.iterdir()):
            if not child.name.startswith(".") and child.name not in {"node_modules", "target"}:
                yield from project_data(child, depth + 1)


def candidates(home):
    for name in CACHES:
        yield home / name, "cache"
    for name in ("sample", "sample-before", "sample-after"):
        parent = home / "Library/Caches" / name / "com.apple.e5rt.e5bundlecache"
        if parent.is_dir() and plain(parent, home):
            for path in parent.iterdir():
                if re.fullmatch(r"[0-9]+[A-Z][0-9]+[a-z]?", path.name):
                    yield path, "cache"
    base = home / ".codex/.tmp/bundled-marketplaces"
    if base.is_dir() and plain(base, home):
        for path in base.iterdir():
            if STAGING.fullmatch(path.name):
                yield path, "staging"
    for name in DATA:
        yield home / name, name
    projects = Path(os.environ.get("PROJECTS_DIR") or home / "Code")
    if projects == home / "Development" and not projects.exists():
        projects = home / "Code"
    if projects.is_dir():
        if (not plain(projects, home) or home / "Library" in (projects, *projects.parents)
                or any(p.startswith(".") for p in projects.relative_to(home).parts)):
            print("Skipping unsafe PROJECTS_DIR", file=sys.stderr)
        else:
            yield from project_data(projects)


def inspect_tree(path, cutoff):
    """Count allocated blocks once, without following links or crossing mounts."""
    size = 0
    device = path.stat().st_dev
    stack = [path]
    linked = set()
    stale = True
    while stack:
        item = stack.pop()
        info = item.lstat()
        if info.st_dev != device or info.st_uid != os.getuid():
            raise ValueError("foreign owner or mount")
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            if info.st_ino in linked:
                continue
            linked.add(info.st_ino)
        size += info.st_blocks * 512
        if info.st_mtime >= cutoff:
            stale = False
        if stat.S_ISDIR(info.st_mode):
            stack.extend(item.iterdir())
        elif not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                  or stat.S_ISSOCK(info.st_mode)):
            raise ValueError("special file")
    return size, stale


class Item(NamedTuple):
    path: Path
    kind: str
    size: int
    status: str
    identity: tuple


def protection(path, kind, home, busy):
    if path in busy:
        return "in use"
    info = path.lstat()
    if info.st_dev != home.stat().st_dev or info.st_uid != os.getuid():
        return "protected"
    if kind == DOCKER:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "protected"
        if (home / ".docker/run/docker.sock").is_socket():
            return "quit Docker"
    elif not path.is_dir():
        return "protected"
    if kind == "staging":
        plugins = path / "plugins"
        if list(path.iterdir()) != [plugins] or not plugins.is_dir() or plugins.is_symlink():
            return "protected"
        names = {p.name for p in plugins.iterdir()}
        if not names or not names <= {"browser", "chrome", "computer-use", "sites", "visualize"}:
            return "protected"
    if kind == "cargo" and not cargo_cache(path):
        return "protected"
    if kind in {"project", "cargo"} and (
            (path / ".git").exists() or not ignored_and_untracked(path)):
        return "Git protected"
    return None


def inspect_item(path, kind, home, busy, cutoff, builds):
    if not plain(path, home):
        raise ValueError("unsafe path")
    info = path.lstat()
    identity = (info.st_dev, info.st_ino, info.st_ctime_ns)
    status = protection(path, kind, home, busy)
    if status or kind in DATA or kind == "project":
        # Fast size report for large data trees. Inspect their contents only if selected.
        output = subprocess.check_output(["du", "-skx", str(path)], env={"PATH": SYSTEM_PATH})
        size = int(output.split()[0]) * 1024
        status = status or "data"
    else:
        size, stale = inspect_tree(path, cutoff)
        if kind == "cargo" and not builds:
            status = "build"
        else:
            status = "automatic" if stale else "recent"
    return Item(path, kind, size, status, identity)


def selection_size(items):
    return f"{len(items)} items, {sum(item.size for item in items) / 1e9:.3f} GB estimated"


def choose(options, home):
    answer = input("Press Enter for ALL numbered items, or enter only the numbers you want: ").strip()
    tokens = answer.replace(",", " ").split() if answer else list(options)
    if not tokens or any(t not in options for t in tokens):
        raise ValueError("invalid selection")
    chosen = [item for t in dict.fromkeys(tokens) for item in options[t]]
    warnings = {}
    print("Selected for permanent deletion:")
    for item in chosen:
        print(f"  ~/{item.path.relative_to(home)} ({item.size / 1e9:.3f} GB)")
        if item.kind == "project":
            warnings["project"] = "Erases the selected project folders, including any research."
        elif item.kind in DATA:
            warnings[item.kind] = DATA[item.kind]
    for warning in warnings.values():
        print(f"WARNING: {warning}")
    print(f"Total selected: {selection_size(chosen)}")
    if input("Type DELETE to confirm, anything else cancels: ") != "DELETE":
        raise ValueError("not confirmed")
    return chosen


def main(argv=None):
    # The Nix store adds a hash to the filename. Show the public command instead.
    prog = "dotfiles cleanup" if Path(__file__).name.endswith("-cleanup.py") else None
    parser = argparse.ArgumentParser(prog=prog, description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true",
                        help="select all removable items in a terminal and confirm deletion")
    parser.add_argument("--builds", action="store_true",
                        help="automatically include stale ignored Cargo targets")
    parser.add_argument("--days", type=int, default=14, help="minimum idle days (default 14, minimum 1)")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 36500:
        parser.error("--days must be between 1 and 36500")
    home = Path.home().resolve(strict=True)
    if home == home.parent or os.getuid() == 0 or home.stat().st_uid != os.getuid():
        parser.error("run as the owner of the home directory, without sudo")
    started = time.time()
    cutoff = started - args.days * 86400
    before = shutil.disk_usage(home).free
    print(f"{'APPLY' if args.apply else 'PREVIEW'} | {before / 1e9:.1f} GB free | "
          "scanning removable items", flush=True)
    busy = busy_dirs()
    items = []
    failed = False
    for path, kind in candidates(home):
        try:
            if path.exists() and plain(path, home) and str(path).isprintable():
                items.append(inspect_item(path, kind, home, busy, cutoff, args.builds))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"Skipped {path}: {error}", file=sys.stderr)
            failed = True

    # Group staging directories so a failed plugin update does not flood the menu.
    rows = {}
    for item in items:
        label = ("Codex staging directories" if item.kind == "staging"
                 else f"~/{item.path.relative_to(home)}")
        rows.setdefault((label, item.status), []).append(item)

    options = {}
    for (label, status), group in sorted(rows.items(), key=lambda row: -sum(i.size for i in row[1])):
        number = ""
        if status in {"automatic", "data", "build", "recent"}:
            number = str(len(options) + 1)
            options[number] = group
        size = sum(i.size for i in group)
        print(f"{number:>3}  {size / 1e9:8.3f} GB  {status:14} {label}")
    if not options:
        print("No removable items found.")
        return int(failed)

    plan = [item for group in options.values() for item in group]
    if not args.apply or sys.stdin.isatty():
        print(f"Default selection (all numbered items): {selection_size(plan)}")
        if not args.apply:
            print("Preview only. Run with --apply to review and confirm deletion.")
            return int(failed)
        try:
            plan = choose(options, home)
        except (ValueError, EOFError, KeyboardInterrupt):
            print("Cancelled. Nothing deleted.")
            return 1
    else:
        # Never turn piped input, a scheduled job or an absent terminal into consent.
        plan = [item for item in plan if item.status == "automatic"]
        print(f"No terminal. Automatic cleanup only: {selection_size(plan)}")

    removed = 0
    if plan:
        busy = busy_dirs()
    for item in plan:
        path, kind = item.path, item.kind
        try:
            if inspect_item(path, kind, home, busy, cutoff, args.builds) != item:
                raise ValueError("changed or active since scan")
            if item.status != "automatic":
                # A selection can override age, never activity, ownership or mount checks.
                _, unchanged = inspect_tree(path, started)
                if (not unchanged or not plain(path, home)
                        or protection(path, kind, home, busy_dirs())):
                    raise ValueError("changed or active since scan")
            if kind == DOCKER:
                path.unlink()
            else:
                shutil.rmtree(path)
            removed += 1
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"Skipped {path}: {error}", file=sys.stderr)
            failed = True
    after = shutil.disk_usage(home).free
    print(f"Items removed: {removed}. Free space: {after / 1e9:.1f} GB "
          f"({(after - before) / 1e9:+.2f} GB change).")
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cleanup stopped: {error}")
