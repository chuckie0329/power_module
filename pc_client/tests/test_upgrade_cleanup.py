"""Exercise restart cleanup with real files and simulated executable resources."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from pc_client import pc_upgrade as h


def portable_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Expected a regular file with one link")
    return (info.st_dev, info.st_ino >> 32, info.st_ino & 0xffffffff, 0, info.st_size,
            info.st_mtime_ns >> 32, info.st_mtime_ns & 0xffffffff)


def portable_remove(path, identity):
    try:
        current = portable_identity(path)
    except FileNotFoundError:
        return False
    if current != identity:
        raise ValueError("File changed")
    path.unlink()
    return True


class UpgradeCleanupTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.installed = self.root / h.CANONICAL
        self.installed.write_bytes(b"1.4.4")
        self.enterContext(patch.object(h, "PC_VERSION", "1.4.4"))
        self.enterContext(patch.object(h, "_exe", return_value=self.installed))
        self.enterContext(patch.object(h, "_is_windows_x64_gui", return_value=True))
        self.enterContext(patch.object(h, "_power_module_product", return_value=True))
        self.enterContext(patch.object(h, "_windows_file_version",
                                       side_effect=lambda p: (*h.version_key(p.read_text("ascii")), 0)))
        self.running = self.enterContext(patch.object(h, "_running", return_value=False))
        if os.name != "nt":
            # Windows CI exercises the actual handle-based implementation.
            self.enterContext(patch.object(h, "_path_identity", portable_identity))
            self.enterContext(patch.object(h, "_remove_exact", portable_remove))

    def completed(self, *, fixed=False):
        old = "1.4.2" if fixed else "1.4.3"
        folder = self.root / h.TX_DIR if fixed else h._outgoing(self.root, old)
        folder.mkdir()
        backup, helper = folder / "previous.exe", folder / "helper.exe"
        backup.write_bytes(old.encode("ascii"))
        helper.write_bytes(self.installed.read_bytes())
        payload = dict(pid=101, identity=list(h._path_identity(backup)), old_version=old,
                       version=h.PC_VERSION, digest=sha256(helper.read_bytes()).hexdigest(),
                       resume=dict(mode="usb", target="COM23", device_id="private-id"))
        (folder / "request.json").write_text(json.dumps(payload), encoding="utf-8")
        (folder / "worker.json").write_text(str(os.getpid()), encoding="ascii")
        for name in ("helper-ready", "commit", "ready"):
            h._mark(folder, name)
        self.assertEqual(h._valid_tx(folder, self.root), payload)
        h._record_success(folder, payload, sha256(backup.read_bytes()).hexdigest(),
                          h._path_identity(helper), 202)
        return folder

    def aborted(self, *, legacy=False, ready=True):
        folder = h._outgoing(self.root, h.PC_VERSION)
        folder.mkdir()
        for filename in ("candidate.exe", "helper.exe"):
            (folder / filename).write_bytes(b"1.4.5")
        payload = dict(pid=101, identity=h._path_identity(self.installed), old_version=h.PC_VERSION,
                       version="1.4.5", digest=sha256(b"1.4.5").hexdigest(),
                       resume=dict(mode="usb", target="COM23", device_id="private-id"))
        (folder / "request.json").write_text(json.dumps(payload), encoding="utf-8")
        if ready:
            (folder / "worker.json").write_text("303", encoding="ascii")
            h._mark(folder, "helper-ready")
        if legacy:
            h._mark(folder, "abort")
        else:
            proc = Mock(pid=202)
            proc.wait.side_effect = subprocess.TimeoutExpired("test", 3)
            session = h.Session(folder, proc, {name: h._path_identity(folder / name) for name in h._STAGED})
            with patch("threading.Thread") as worker:
                session.abort()
                session.abort()
                worker.return_value.start.assert_called_once_with()
            proc.wait.assert_not_called()  # the UI never waits for helper exit
            session._finish_abort()
            self.assertNotIn("private-id", (folder / "abort").read_text("ascii"))
        return folder

    def test_cancelled_launch_releases_slot_after_both_helpers_exit(self):
        folder = self.aborted()
        original = set(folder.iterdir())
        for pid in (202, 303):
            self.running.side_effect = lambda n: n == pid
            with self.assertRaises(ValueError):
                h.verify_predecessor("1.4.5")
            self.assertEqual(set(folder.iterdir()), original)
        self.running.side_effect = None
        h.verify_predecessor("1.4.5")
        self.assertFalse(folder.exists())
        folder.mkdir()
        # A cancelled session's delayed second cleanup must not reap the
        # next launcher before it has had time to write its own files.
        h.clean_completed_updates(self.installed)
        self.assertTrue(folder.exists())

    def test_launch_abort_cleanup_and_second_launch_use_separate_reservations(self):
        staging = self.root / ".PowerModule-download-test"
        staging.mkdir()
        asset = staging / "PowerModule-PC-v1.4.5.exe"
        asset.write_bytes(b"1.4.5")
        digest = sha256(asset.read_bytes()).hexdigest()
        if os.name != "nt":
            self.enterContext(patch.object(h, "_file", side_effect=lambda path, *_: path))
            self.enterContext(patch.object(h, "_identity", side_effect=portable_identity))
            self.enterContext(patch.object(h, "_close"))

        def spawn(helper, flag, folder):
            self.assertEqual(helper, folder / "helper.exe")
            self.assertEqual(flag, h.WORKER)
            (folder / "worker.json").write_text("303", "ascii")
            h._mark(folder, "helper-ready")
            proc = Mock(pid=202)
            proc.poll.return_value = None
            return proc

        with patch.object(h, "_spawn", side_effect=spawn), patch("threading.Thread") as worker:
            first = h.launch(asset, digest, "1.4.5")
            first.abort()
            worker.call_args.kwargs["target"]()
            self.assertFalse(first.folder.exists())
            second = h.launch(asset, digest, "1.4.5")
            first.abort()
            self.assertFalse((second.folder / "abort").exists())
            second.commit()
            self.assertTrue((second.folder / "commit").exists())

    def test_slow_outer_process_with_no_worker_yet_still_reserves_slot(self):
        folder = self.aborted(ready=False)
        self.running.return_value = True
        h.clean_completed_updates(self.installed)
        self.assertTrue((folder / "abort").is_file())
        self.running.return_value = False
        h.clean_completed_updates(self.installed)
        self.assertFalse(folder.exists())

    def test_legacy_abort_marker_and_verified_stale_worker_do_not_block_retries(self):
        folder = h._outgoing(self.root, h.PC_VERSION)
        folder.mkdir()
        h._mark(folder, "abort")
        h.verify_predecessor("1.4.5")
        self.assertFalse(folder.exists())
        self.aborted(legacy=True)
        h.verify_predecessor("1.4.5")
        self.assertFalse(folder.exists())
        self.aborted(legacy=True, ready=False)
        with self.assertRaises(ValueError):
            h.verify_predecessor("1.4.5")
        self.assertTrue((folder / "helper.exe").exists())

    def test_ambiguous_abort_and_rollback_are_preserved(self):
        folder = self.aborted()
        for flag in ("previous.exe", "commit", "ready", "recovered", "rejected", "success", "my-note"):
            with self.subTest(flag=flag):
                (folder / flag).write_bytes(b"preserve")
                original = set(folder.iterdir())
                h.clean_completed_updates(self.installed)
                self.assertEqual(set(folder.iterdir()), original)
                self.assertEqual((folder / flag).read_bytes(), b"preserve")
                (folder / flag).unlink()
        replacement = self.root / "changed.exe"
        replacement.write_bytes(b"1.4.5")
        replacement.replace(folder / "helper.exe")
        original = set(folder.iterdir())
        h.clean_completed_updates(self.installed)
        self.assertEqual(set(folder.iterdir()), original)

    def test_locked_candidate_preserves_request_for_next_cleanup(self):
        folder = self.aborted()
        remove = h._remove_exact

        def remove_unlocked(path, identity):
            if path.name == "candidate.exe":
                raise PermissionError("locked")
            return remove(path, identity)

        with patch.object(h, "_remove_exact", side_effect=remove_unlocked):
            h.clean_completed_updates(self.installed)
        self.assertFalse((folder / "helper.exe").exists())
        self.assertTrue((folder / "abort").exists())
        self.assertTrue((folder / "request.json").exists())
        h.verify_predecessor("1.4.5")
        self.assertFalse(folder.exists())

    def test_directory_lock_after_last_file_is_retryable(self):
        folder = self.aborted()
        with patch.object(Path, "rmdir", side_effect=PermissionError("indexing")):
            h.clean_completed_updates(self.installed)
        self.assertEqual(list(folder.iterdir()), [folder / "abort"])
        h.verify_predecessor("1.4.5")
        self.assertFalse(folder.exists())

    def test_crashed_predecessor_is_cancelled_by_worker_before_swap(self):
        folder = self.aborted(legacy=True, ready=False)
        (folder / "abort").unlink()
        helper = folder / "helper.exe"
        close, old_process = h._close, object()
        with patch.object(h.sys, "argv", [str(helper), h.WORKER, str(folder)]), \
                patch.object(h, "PC_VERSION", "1.4.5"), patch.object(h, "_exe", return_value=helper), \
                patch.object(h, "_same_process_path", return_value=old_process), \
                patch.object(h, "_exited", return_value=True), \
                patch.object(h, "_close", side_effect=lambda p: None if p is old_process else close(p)), \
                patch.object(h, "_replace_with_backup") as swap:
            self.assertEqual(h.run_upgrade_worker(), 1)
            swap.assert_not_called()
        self.assertTrue((folder / "abort").is_file())
        self.assertEqual(self.installed.read_bytes(), b"1.4.4")
        h.verify_predecessor("1.4.5")
        self.assertFalse(folder.exists())

    def test_invalid_worker_and_replaced_installation_block_aborted_cleanup(self):
        folder = self.aborted()
        original = set(folder.iterdir())
        for invalid in ("", "123xyz", "0", "1" * 11):
            (folder / "worker.json").write_text(invalid, "ascii")
            with patch.object(h, "_running", side_effect=lambda n: n <= 0):
                h.clean_completed_updates(self.installed)
            self.assertEqual(set(folder.iterdir()), original)
        (folder / "worker.json").write_text("303", "ascii")
        replacement = self.root / "replacement.exe"
        replacement.write_bytes(self.installed.read_bytes())
        replacement.replace(self.installed)
        h.clean_completed_updates(self.installed)
        self.assertEqual(set(folder.iterdir()), original)

    def test_cleanup_handles_fixed_and_versioned_transactions_without_retaining_device_info(self):
        folders = [self.completed(fixed=True), self.completed()]
        for folder in folders:
            receipt = (folder / "success").read_text(encoding="ascii")
            self.assertNotIn("private-id", receipt)
            self.assertNotIn("COM23", receipt)
            self.assertNotIn("resume", json.loads(receipt))
            self.assertFalse(list(folder.glob("success-*")))
        h.clean_completed_updates(self.installed)
        self.assertEqual(list(self.root.iterdir()), [self.installed])

    def test_receipt_write_failure_still_commits_without_authorizing_later_deletion(self):
        # The GUI can acknowledge success, but a later process has no trustworthy receipt.
        with patch.object(h.json, "dump", side_effect=OSError("write failed")):
            folder = self.completed()
        self.assertEqual((folder / "success").read_bytes(), b"")
        self.assertFalse(list(folder.glob("success-*")))
        h.clean_completed_updates(self.installed)
        self.assertEqual((folder / "previous.exe").read_bytes(), b"1.4.3")
        self.assertEqual((folder / "helper.exe").read_bytes(), b"1.4.4")

    def test_locked_binary_survives_handoff_timeout_and_is_retried_on_restart(self):
        remove, close = h._remove_exact, h._close
        process = object()

        def close_real_handles(handle):
            if handle is not process:
                close(handle)

        for locked in ("previous.exe", "helper.exe"):
            with self.subTest(locked=locked):
                folder = self.completed()
                handoff = h.Handoff(folder, self.installed, process, None,
                                    previous_id=h._path_identity(folder / "previous.exe"),
                                    helper_id=h._path_identity(folder / "helper.exe"))

                def remove_unlocked(path, identity):
                    if path.name == locked:
                        error = PermissionError("sharing violation")
                        error.winerror = 32
                        raise error
                    remove(path, identity)

                with patch.object(h, "_remove_exact", side_effect=remove_unlocked), \
                        patch.object(h, "_close", side_effect=close_real_handles), \
                        patch.object(h, "_exited", return_value=True), \
                        patch.object(h, "monotonic", return_value=0) as clock:
                    self.assertEqual(handoff.poll(), "cleaning")
                    clock.return_value = 100
                    self.assertEqual(handoff.poll(), "cleanup-failed")
                    h.clean_completed_updates(self.installed)
                    self.assertTrue((folder / locked).is_file())
                    self.assertTrue((folder / "success").is_file())
                h.clean_completed_updates(self.installed)
                self.assertFalse(folder.exists())

    def test_legacy_backup_without_receipt_survives_and_does_not_block_upgrade(self):
        legacy = self.root / h.TX_DIR
        legacy.mkdir()
        backup = legacy / "previous.exe"
        backup.write_bytes(b"1.4.1")
        h.verify_predecessor("1.4.5")
        self.assertEqual(backup.read_bytes(), b"1.4.1")
        h._mark(legacy, "success")  # Older releases used an empty marker.
        h.verify_predecessor("1.4.5")
        self.assertEqual(backup.read_bytes(), b"1.4.1")
        current = h._outgoing(self.root, h.PC_VERSION)
        current.mkdir()
        with self.assertRaises(ValueError):
            h.verify_predecessor("1.4.5")
        self.assertTrue(current.exists())

    def test_unknown_file_survives_cleanup_of_verified_files(self):
        folder = self.completed()
        unrelated = folder / "notes.txt"
        unrelated.write_bytes(b"keep")
        h.clean_completed_updates(self.installed)
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.assertFalse((folder / "previous.exe").exists())
        self.assertFalse((folder / "helper.exe").exists())

    def test_replaced_binary_invalidates_entire_receipt_even_if_bytes_match(self):
        folder = self.completed()
        expected = set(folder.iterdir())
        replacement = self.root / "replacement.exe"
        backup = folder / "previous.exe"
        replacement.write_bytes(backup.read_bytes())
        replacement.replace(backup)
        h.clean_completed_updates(self.installed)
        self.assertEqual(backup.read_bytes(), b"1.4.3")
        self.assertEqual(set(folder.iterdir()), expected)

    def test_mismatched_recorded_digest_protects_backup(self):
        folder = self.completed()
        marker = folder / "success"
        record = json.loads(marker.read_text(encoding="ascii"))
        record["helper"] = "0" * 64
        marker.write_text(json.dumps(record), encoding="ascii")
        expected = set(folder.iterdir())
        h.clean_completed_updates(self.installed)
        self.assertEqual(set(folder.iterdir()), expected)

    def test_receipt_replaced_during_verification_invalidates_cleanup(self):
        folder = self.completed()
        expected = set(folder.iterdir())
        marker = folder / "success"
        replacement = self.root / "replacement"
        replacement.write_bytes(marker.read_bytes())
        verify = h._verify_binary

        def replace_receipt(path, digest, version):
            verify(path, digest, version)
            if replacement.exists():
                replacement.replace(marker)

        with patch.object(h, "_verify_binary", side_effect=replace_receipt):
            h.clean_completed_updates(self.installed)
        self.assertFalse(replacement.exists())
        self.assertEqual(set(folder.iterdir()), expected)

    def test_untrusted_receipt_cannot_select_an_external_file_or_newer_version(self):
        folder = self.completed()
        marker = folder / "success"
        original = json.loads(marker.read_text(encoding="ascii"))
        expected = set(folder.iterdir())
        outside = self.root / "keep"
        outside.write_bytes(b"keep")
        files = {**original["files"], "../keep": h._path_identity(outside)}
        for changes in (dict(files=files), dict(old="../keep"), dict(old="1.4.2"), dict(new="1.4.5")):
            with self.subTest(changes=changes):
                marker.write_text(json.dumps({**original, **changes}), encoding="ascii")
                h.clean_completed_updates(self.installed)
                self.assertEqual(outside.read_bytes(), b"keep")
                self.assertEqual(set(folder.iterdir()), expected)
        with self.assertRaises(ValueError):
            h._outgoing(self.root, "../keep")

    def test_active_worker_or_gui_and_rollback_markers_prevent_cleanup(self):
        folder = self.completed()
        expected = set(folder.iterdir())
        for pid in (os.getpid(), 202):
            self.running.side_effect = lambda n: n == pid
            h.clean_completed_updates(self.installed)
            self.assertEqual(set(folder.iterdir()), expected)
        self.running.side_effect = None
        for flag in ("abort", "recovered", "rejected", "candidate.exe"):
            with self.subTest(flag=flag):
                h._mark(folder, flag)
                h.clean_completed_updates(self.installed)
                self.assertEqual(set(folder.iterdir()), expected | {folder / flag})
                (folder / flag).unlink()

    def test_hardlinked_backup_is_not_deleted(self):
        folder = self.completed()
        backup = folder / "previous.exe"
        other = self.root / "other.exe"
        other.hardlink_to(backup)
        expected = set(folder.iterdir())
        h.clean_completed_updates(self.installed)
        self.assertTrue(backup.samefile(other))
        self.assertEqual(set(folder.iterdir()), expected)

    def test_directory_link_is_never_followed(self):
        folder = self.completed()
        other = folder.rename(self.root / "other")
        try:
            folder.symlink_to(other, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("Windows user lacks symbolic link permission")
            raise
        expected = set(other.iterdir())
        h.clean_completed_updates(self.installed)
        self.assertEqual(set(other.iterdir()), expected)
        self.assertTrue(folder.is_symlink())


class ProcessProbeTests(TestCase):
    def test_only_expired_process_error_is_considered_safe_for_cleanup(self):
        with patch.object(h, "_process") as probe:
            for invalid in (0, -1, True, None, "42", 1 << 32):
                self.assertTrue(h._running(invalid))
            probe.assert_not_called()
            for code in (5, 87, 32):
                with self.subTest(winerror=code):
                    error = OSError()
                    error.winerror = code
                    probe.side_effect = error
                    self.assertEqual(h._running(42), code != 87)
