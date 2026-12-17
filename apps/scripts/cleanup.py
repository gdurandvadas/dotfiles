#!/usr/bin/env python3
"""Preview disk usage and optionally remove idle, reproducible macOS developer caches."""

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

# Use macOS tools, even from a project shell with a custom PATH or Git worktree.
SYSTEM_PATH = os.confstr("CS_PATH")

# Only these paths, validated plugin staging directories and opt-in Cargo targets can go.
CACHES = (
    "Library/Caches/go-build",
    "Library/Caches/pnpm/metadata-v1.3",
    "Library/Caches/pnpm/metadata-full-v1.3",
    "Library/Caches/pnpm/v11/metadata",
    "Library/Caches/pnpm/v11/metadata-full",
    ".npm/_cacache",
    ".gradle/caches/build-cache-1",
)
REPORT_ONLY = (
    "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw",
    "Library/Application Support/rancher-desktop/lima",
    "Library/Application Support/Claude/vm_bundles",
    "Library/Application Support/Cursor/User",
    ".local/share/opencode",
    ".asdf/installs",
)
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
        if f.readline(128).rstrip() != CARGO_TAG:
            return False
    git = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(path.parent)]
    env = {"PATH": SYSTEM_PATH, "HOME": str(Path.home()), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
    ignored = subprocess.run(git + ["check-ignore", "-q", "--", "target/"], env=env)
    if ignored.returncode != 0:
        return False
    tracked = subprocess.run(git + ["ls-files", "-z", "--", "target/"], env=env,
                             stdout=subprocess.PIPE)
    return tracked.returncode == 0 and not tracked.stdout


def project_data(root, depth=0):
    # Cover org/repo/backend without descending into build, dependency or data trees.
    if not root.is_dir() or root.is_symlink():
        return
    if (root / ".local").is_dir():
        yield root / ".local", "report"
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
    for name in REPORT_ONLY:
        yield home / name, "report"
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
    """Count allocated blocks. A fresh descendant protects the entire tree."""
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
        elif not stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            raise ValueError("special file")
    return size, stale


def eligible(path, kind, home, cutoff, busy):
    if (not plain(path, home) or not path.is_dir() or path in busy
            or path.stat().st_dev != home.stat().st_dev):
        return 0, "protected"
    if kind == "staging":
        plugins = path / "plugins"
        if list(path.iterdir()) != [plugins] or not plugins.is_dir() or plugins.is_symlink():
            return 0, "protected"
        names = {p.name for p in plugins.iterdir()}
        if not names or not names <= {"browser", "chrome", "computer-use", "sites", "visualize"}:
            return 0, "protected"
    if kind == "cargo" and not cargo_cache(path):
        return 0, "protected"
    size, stale = inspect_tree(path, cutoff)
    return size, "eligible" if stale else "recent"


def usage(path):
    output = subprocess.check_output(["du", "-skx", str(path)], env={"PATH": SYSTEM_PATH})
    return int(output.split()[0]) * 1024


def main(argv=None):
    # The Nix store adds a hash to the filename. Show the public command instead.
    prog = "dotfiles cleanup" if Path(__file__).name.endswith("-cleanup.py") else None
    parser = argparse.ArgumentParser(prog=prog, description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="delete eligible directories permanently")
    parser.add_argument("--builds", action="store_true", help="include ignored Cargo target directories")
    parser.add_argument("--days", type=int, default=14, help="minimum idle days (default 14, minimum 1)")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 36500:
        parser.error("--days must be between 1 and 36500")
    home = Path.home().resolve(strict=True)
    if home == home.parent or os.getuid() == 0 or home.stat().st_uid != os.getuid():
        parser.error("run as the owner of the home directory, without sudo")
    cutoff = time.time() - args.days * 86400
    before = shutil.disk_usage(home).free
    print(f"{'APPLY' if args.apply else 'PREVIEW'} | {before / 1e9:.1f} GB free | "
          f"minimum age {args.days} days", flush=True)
    busy = busy_dirs()
    plan, rows = [], {}
    failed = False
    for path, kind in candidates(home):
        try:
            if not path.exists() or not plain(path, home):
                continue
            if kind == "report" or (kind == "cargo" and not args.builds):
                size, status = usage(path), "report only" if kind == "report" else "needs --builds"
            else:
                size, status = eligible(path, kind, home, cutoff, busy)
                if status == "eligible":
                    plan.append((path, kind, size))
                elif status == "protected":
                    size = usage(path)
            label = "Codex staging directories" if kind == "staging" else f"~/{path.relative_to(home)}"
            key = (status, label)
            rows[key] = rows.get(key, 0) + size
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"Skipped {path}: {error}", file=sys.stderr)
            failed = True
    for (status, label), size in sorted(rows.items(), key=lambda row: -row[1]):
        print(f"{size / 1e9:8.3f} GB  {status:15} {label}")
    print(f"Eligible directories: {len(plan)} ({sum(x[2] for x in plan) / 1e9:.3f} GB estimated)")
    if not args.apply:
        print("No changes. Add --apply to delete eligible caches.")
        return int(failed)
    if plan:
        busy = busy_dirs()
    removed = 0
    for path, kind, size in plan:
        try:
            if eligible(path, kind, home, cutoff, busy) != (size, "eligible"):
                print(f"Skipped changed or active directory: {path}", file=sys.stderr)
                continue
            shutil.rmtree(path)
            removed += 1
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"Failed to clean {path}: {error}", file=sys.stderr)
            failed = True
    after = shutil.disk_usage(home).free
    print(f"Directories removed: {removed}. Free space: {after / 1e9:.1f} GB "
          f"({(after - before) / 1e9:+.2f} GB change).")
    return int(failed)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cleanup stopped: {error}")
