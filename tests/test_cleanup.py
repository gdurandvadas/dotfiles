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
        stack.enter_context(patch.object(sys.stdin, "isatty", return_value=False))
        stack.enter_context(patch("builtins.input", side_effect=AssertionError("unexpected prompt")))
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

    def select(self, *answers):
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys.stdin, "isatty", return_value=True))
            stack.enter_context(patch("builtins.input", side_effect=answers))
            stack.enter_context(patch.object(self.cleanup, "open_paths", return_value=set()))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            try:
                self.cleanup.main(["--apply"])
            except SystemExit:
                pass  # An invalid choice may abort instead of returning an error.

    def test_optional_directory_requires_tty_valid_choice_and_exact_confirmation(self):
        tool = self.stale(self.home / ".asdf/installs/rust/old", "rustc")
        self.apply()
        self.assertTrue(tool.exists())
        for answers in [("", ""), ("0", ""), ("2", ""), ("invalid", ""), ("1", "delete")]:
            with self.subTest(answers=answers):
                self.select(*answers)
                self.assertTrue(tool.exists())
        self.select("1", "DELETE")
        self.assertFalse(tool.exists())

    def test_enter_selects_all_except_protected_items_and_still_requires_delete(self):
        cache = self.stale(self.cache)
        data = self.stale(self.home / ".local/share/opencode", "opencode.db")
        recent = self.stale(self.home / "Library/Caches/go-build")
        os.utime(recent, None)
        protected = self.stale(self.home / ".codex/sessions")
        self.select("", "")
        self.assertTrue(all(p.exists() for p in (cache, data, recent, protected)))
        self.select("", "DELETE")
        self.assertFalse(any(p.exists() for p in (cache, data, recent)))
        self.assertTrue(protected.exists())

    def test_explicit_numbers_replace_all_including_automatic_caches(self):
        cache = self.stale(self.cache)
        data = self.stale(self.home / ".local/share/opencode", "opencode.db", "x" * 65536)
        self.select("1,bad", "DELETE")
        self.assertTrue(cache.exists())
        self.assertTrue(data.exists())
        self.select("1", "DELETE")
        self.assertTrue(cache.exists())
        self.assertFalse(data.exists())

    def test_manual_selection_can_remove_a_recent_cache(self):
        entry = self.stale(self.cache)
        os.utime(entry, None)
        self.select("1", "DELETE")
        self.assertFalse(entry.exists())

    def test_confirmed_single_file_selection_leaves_its_siblings(self):
        data = self.home / "Library/Containers/com.docker.docker/Data/vms/0/data"
        image = self.stale(data, "Docker.raw")
        other = self.stale(data, "unrelated")
        self.select("1", "DELETE")
        self.assertFalse(image.exists())
        self.assertTrue(other.exists())

    def test_select_multiple_folders_preserves_project_files_and_settings(self):
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / ".gitignore").write_text("/.local/\n")
        local = self.repo / ".local"
        data = self.stale(local / "climate", "run.bin")
        result = self.stale(local / "physical", "run.bin")
        source = self.stale(local, "work.patch")
        settings = self.stale(self.home / "Library/Application Support/Cursor/User", "settings.json")
        self.select("1, 2", "DELETE")
        self.assertFalse(data.exists())
        self.assertFalse(result.exists())
        self.assertTrue(source.exists())
        self.assertTrue(settings.exists())

    def test_cannot_select_live_docker_disk_or_tracked_project(self):
        data = self.home / "Library/Containers/com.docker.docker/Data/vms/0/data"
        image = self.stale(data, "Docker.raw")
        entry = self.stale(self.repo / ".local/tracked")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "add", ".local/tracked"], cwd=self.repo, check=True)
        with patch.object(Path, "is_socket", return_value=True):
            self.select("1", "DELETE")
        self.assertTrue(image.exists())
        self.assertTrue(entry.exists())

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
