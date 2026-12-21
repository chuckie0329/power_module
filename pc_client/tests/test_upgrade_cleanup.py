"""Exercise restart cleanup with real files and simulated executable resources."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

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
        return
    if current != identity:
        raise ValueError("File changed")
    path.unlink()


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
