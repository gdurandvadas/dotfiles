"""Exercise the cleanup CLI against disposable home directories only."""
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "apps/scripts/cleanup.py"
STAGING = "openai-bundled.staging-11111111-2222-4333-8444-555555555555"


class CleanupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.home = tmp / "test home"
        self.repo = self.home / "Code/org/app"
        self.repo.mkdir(parents=True)
        self.market = self.home / ".codex/.tmp/bundled-marketplaces"
        self.cache = self.home / ".npm/_cacache"
        env = dict(HOME=str(self.home), PROJECTS_DIR=str(self.home / "Code"),
                   PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1")
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        spec = importlib.util.spec_from_file_location("cleanup", SCRIPT)
        self.cleanup = importlib.util.module_from_spec(spec)
        stack.enter_context(patch.dict(sys.modules, cleanup=self.cleanup))
        spec.loader.exec_module(self.cleanup)

    def stale(self, folder, name="entry", content="fixture"):
        folder.mkdir(parents=True, exist_ok=True)
        entry = folder / name
        entry.write_text(content)
        old = time.time() - 31 * 86400
        for path in (entry, *entry.parents):
            if path == self.home:
                break
            os.utime(path, (old, old))
        return entry

    def apply(self, *args, opened=()):
        with patch.object(self.cleanup, "open_paths", return_value=set(opened)):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(self.cleanup.main(["--apply", *args]), 0)

    def test_preview_and_age_validation_never_delete(self):
        entry = self.stale(self.cache)
        cli = [sys.executable, "-I", "-B", str(SCRIPT)]
        subprocess.run(cli, check=True, capture_output=True)
        self.assertTrue(entry.exists())
        invalid = subprocess.run(cli + ["--apply", "--days", "0"], capture_output=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertTrue(entry.exists())

    def test_only_stale_known_caches_are_removed(self):
        deleted = [
            self.stale(self.market / STAGING / "plugins/browser"),
            self.stale(self.home / "Library/Caches/sample/com.apple.e5rt.e5bundlecache/26C62"),
            self.stale(self.cache),
        ]
        kept = [
            self.stale(self.market / "openai-bundled/plugins/browser"),
            self.stale(self.market / "openai-bundled.staging-unknown/plugins/browser"),
            self.stale(self.market / STAGING.replace("1111", "9999") / "plugins/custom"),
            self.stale(self.home / ".codex/sessions"),
            self.stale(self.repo / ".local/research", "world.bin"),
            self.stale(self.home / "Library/Containers/com.docker.docker/Data/vms/0/data", "Docker.raw"),
        ]
        self.apply("--builds")
        for item in deleted:
            self.assertFalse(item.exists(), item)
        for item in kept:
            self.assertTrue(item.exists(), item)

    def test_recent_or_open_descendant_protects_entire_cache(self):
        entry = self.stale(self.cache / "nested")
        self.apply(opened=[entry])
        self.assertTrue(entry.exists())
        os.utime(entry, None)
        self.apply()
        self.assertTrue(entry.exists())

    def test_symlinked_parent_is_never_followed(self):
        real = self.home / "private"
        entry = self.stale(real / "_cacache")
        self.cache.parent.symlink_to(real, target_is_directory=True)
        self.apply()
        self.assertTrue(entry.exists())

    def test_activity_between_preview_and_removal_cancels_deletion(self):
        entry = self.stale(self.cache)
        with patch.object(self.cleanup, "open_paths", side_effect=[set(), {entry}]):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.cleanup.main(["--apply"])
        self.assertTrue(entry.exists())

    def test_cannot_check_open_files_fails_closed(self):
        entry = self.stale(self.cache)
        with patch.object(self.cleanup, "open_paths", side_effect=OSError("lsof unavailable")):
            with self.assertRaises(OSError), redirect_stdout(io.StringIO()):
                self.cleanup.main(["--apply"])
        self.assertTrue(entry.exists())

    def test_hardlinks_count_once(self):
        entry = self.stale(self.cache, content="x" * 8192)
        os.link(entry, self.cache / "copy")
        size, _ = self.cleanup.inspect_tree(self.cache, time.time())
        self.assertEqual(size, (entry.stat().st_blocks + self.cache.stat().st_blocks) * 512)

    def test_cargo_requires_opt_in_marker_git_ignore_and_no_tracked_files(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

        git("init", "-q")
        (self.repo / "Cargo.toml").write_text("[workspace]\n")
        target = self.repo / "target"
        ignore = self.repo / ".gitignore"
        ignore.write_text("/target/\n")
        entry = self.stale(target / "debug")
        self.apply("--builds")
        self.assertTrue(entry.exists())
        ignore.write_text("")
        self.stale(target, "CACHEDIR.TAG", "Signature: 8a477f597d28d172789f06886806bc55\n")
        self.apply("--builds")
        self.assertTrue(entry.exists())
        ignore.write_text("/target/\n")
        git("add", "-f", "target/debug/entry")
        with patch.dict(os.environ, GIT_INDEX_FILE=str(self.home / "empty-index")):
            self.apply("--builds")
        self.assertTrue(entry.exists())
        git("rm", "--cached", "target/debug/entry")
        self.apply()
        self.assertTrue(entry.exists())
        self.apply("--builds")
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
