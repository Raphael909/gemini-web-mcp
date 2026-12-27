import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class AttachmentTests(unittest.TestCase):
    def test_reads_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "files"
            root.mkdir()
            attachment = root / "example.txt"
            attachment.write_bytes(b"attachment")
            with patch.object(server, "FILES_DIR", root):
                files, error = server._check_files([str(attachment)])
            self.assertIsNone(error)
            self.assertEqual(files[0].read(), b"attachment")

    def test_rejects_symlink_to_file_inside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "files"
            root.mkdir()
            attachment = root / "example.txt"
            attachment.write_bytes(b"attachment")
            link = root / "link.txt"
            link.symlink_to(attachment)
            with patch.object(server, "FILES_DIR", root):
                files, error = server._check_files([str(link)])
            self.assertIsNone(files)
            self.assertIsNotNone(error)

    def test_rejects_symlink_swaps_before_open(self):
        for component in ("ancestor", "root", "directory", "file"):
            with self.subTest(component=component), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root = base / "parent" / "files"
                attachment = root / "nested" / "example.txt"
                attachment.parent.mkdir(parents=True)
                attachment.write_bytes(b"safe")
                outside = base / "outside"
                suffix = {
                    "ancestor": "files/nested/example.txt",
                    "root": "nested/example.txt",
                    "directory": "example.txt",
                    "file": "",
                }[component]
                outside_file = outside / suffix if suffix else outside
                outside_file.parent.mkdir(parents=True, exist_ok=True)
                outside_file.write_bytes(b"secret")
                victim = {
                    "ancestor": root.parent,
                    "root": root,
                    "directory": attachment.parent,
                    "file": attachment,
                }[component]
                read_rooted = server._read_rooted

                def swap_and_read(*args):
                    victim.rename(victim.with_name(victim.name + ".saved"))
                    victim.symlink_to(outside)
                    return read_rooted(*args)

                with patch.object(server, "FILES_DIR", root), \
                     patch.object(server, "_read_rooted", side_effect=swap_and_read):
                    files, error = server._check_files([str(attachment)])
                self.assertIsNone(files)
                self.assertIsNotNone(error)

    def test_rejects_non_regular_file_after_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "files"
            root.mkdir()
            attachment = root / "example.txt"
            attachment.write_bytes(b"safe")
            read_rooted = server._read_rooted

            def replace_with_fifo(*args):
                attachment.unlink()
                os.mkfifo(attachment)
                return read_rooted(*args)

            with patch.object(server, "FILES_DIR", root), \
                 patch.object(server, "_read_rooted", side_effect=replace_with_fifo):
                files, error = server._check_files([str(attachment)])
            self.assertIsNone(files)
            self.assertIsNotNone(error)


if __name__ == "__main__":
    unittest.main()
