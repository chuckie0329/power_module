"""Release packaging and local documentation checks need no hardware."""
from struct import pack
import unittest

from tools.package_fw_hex import APP_SLOT_SIZE, verify_partitions
from tools.verify_design import local_link_path


def record(kind, subtype, address, size):
    return pack("<HBBII20x", 0x50aa, kind, subtype, address, size)


BASE = (record(1, 2, 0x9000, 0x5000) + record(1, 0, 0xe000, 0x2000)
        + record(0, 0x10, 0x10000, APP_SLOT_SIZE))
SECOND = record(0, 0x11, 0x150000, APP_SLOT_SIZE)


class PartitionTests(unittest.TestCase):
    def test_both_slots_fit_the_application(self):
        verify_partitions(BASE + SECOND, APP_SLOT_SIZE)
        with self.assertRaisesRegex(ValueError, "too large"):
            verify_partitions(BASE + SECOND, APP_SLOT_SIZE + 1)

    def test_missing_undersized_or_displaced_second_slot(self):
        for second in (b"", record(0, 0x11, 0x150000, 0x80000), record(0, 0x11, 0x160000, APP_SLOT_SIZE)):
            with self.subTest(second=second), self.assertRaisesRegex(ValueError, "OTA slot 1"):
                verify_partitions(BASE + second, 600000)

    def test_overlap_duplicate_and_out_of_flash(self):
        for extra in (record(1, 0x82, 0x280000, 0x3000), SECOND, record(1, 3, 0x3f0000, 0x20000)):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                verify_partitions(BASE + SECOND + extra, 600000)


class DocumentLinkTests(unittest.TestCase):
    def test_local_paths_keep_escaped_hash_and_ignore_fragment(self):
        self.assertEqual(local_link_path("pc_client/README.md#连接说明"), "pc_client/README.md")
        self.assertEqual(local_link_path("../docs/a%23b%20c.md?view=1#x"), "../docs/a#b c.md")

    def test_external_links_and_local_anchors_have_no_file_target(self):
        for link in ("#标题", "https://example.com/path#section", "mailto:example@example.com"):
            self.assertIsNone(local_link_path(link))
