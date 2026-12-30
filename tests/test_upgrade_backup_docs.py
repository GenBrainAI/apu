"""Upgrade documentation must provide a runnable, WAL-aware pre-migration backup."""
import hashlib
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECTION_SHA256 = "b6cae051551af52e20f469567e0781d05c87c2c76939976c8bb8e9a9e9f6d510"
DOCS = ['README.md']


def backup_command(text):
    commands = re.findall(r"```sh\n(.*?)```", text, re.S)
    matches = [command for command in commands if "source.backup(destination)" in command]
    if len(matches) != 1:
        raise AssertionError("document exactly one executable SQLite backup command")
    return matches[0]


def backup_section(text):
    start = text.index("### Back up before upgrading\n")
    ends = [i for i in (text.find("\n## ", start), text.find("\n### ", start + 1)) if i != -1]
    return text[start:min(ends)] if ends else text[start:]


class UpgradeBackupDocs(unittest.TestCase):
    def test_warning_and_command(self):
        for name in DOCS:
            with self.subTest(document=name):
                text = (ROOT / name).read_text()
                for phrase in ("before upgrading", "Stop", "1.1.0", "restore", "apuq.db"):
                    self.assertIn(phrase, text)
                command = backup_command(text)
                windows = re.findall(r"```powershell\n(.*?)```", text, re.S)
                self.assertEqual(windows, [command.replace("python3 -c", "py -3 -c", 1)])

    def test_documented_backup_preserves_committed_wal_rows(self):
        for name in DOCS:
            with self.subTest(document=name), tempfile.TemporaryDirectory() as folder:
                command = backup_command((ROOT / name).read_text())
                db = Path(folder) / "apuq.db"
                with sqlite3.connect(db) as source:
                    source.execute("PRAGMA journal_mode=WAL")
                    source.execute("PRAGMA wal_autocheckpoint=0")
                    source.execute("CREATE TABLE goals (id INTEGER, goal TEXT)")
                    source.execute("INSERT INTO goals VALUES (1, 'keep this goal')")
                    source.commit()
                    self.assertGreater(Path(str(db) + "-wal").stat().st_size, 0)
                    result = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs
                    self.assertEqual(result.returncode, 0, "documented backup command failed")
                    with sqlite3.connect(Path(folder) / "apuq-pre-1.1.0.db") as backup:
                        self.assertEqual(backup.execute("SELECT * FROM goals").fetchall(), [(1, "keep this goal")])
                        self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    # A repeated command must not overwrite the retained pre-upgrade snapshot.
                    again = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs
                    self.assertNotEqual(again.returncode, 0)

    def test_missing_source_is_refused_without_creating_database(self):
        for name in DOCS:
            with self.subTest(document=name), tempfile.TemporaryDirectory() as folder:
                command = backup_command((ROOT / name).read_text())
                result = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((Path(folder) / "apuq.db").exists())
                self.assertFalse((Path(folder) / "apuq-pre-1.1.0.db").exists())

    def test_failed_backup_leaves_no_backup_file(self):
        for name in DOCS:
            with self.subTest(document=name), tempfile.TemporaryDirectory() as folder:
                command = backup_command((ROOT / name).read_text())
                db = Path(folder) / "apuq.db"
                db.write_bytes(b"this is not an SQLite database\n" * 8)
                result = subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True)  # launch: sh runs the backup command quoted from the docs
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(db.read_bytes(), b"this is not an SQLite database\n" * 8)
                self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["apuq.db"])

    def test_target_open_failure_removes_created_backup(self):
        for name in DOCS:
            with self.subTest(document=name), tempfile.TemporaryDirectory() as folder:
                command = backup_command((ROOT / name).read_text())
                db = Path(folder) / "apuq.db"
                with sqlite3.connect(db) as source:
                    source.execute("CREATE TABLE goals (id INTEGER)")
                before = db.read_bytes()
                # Inject only the target-open error, after the real exclusive touch.
                # Permission bits cannot reliably force this failure when run as root.
                injection = """
import sqlite3
from pathlib import Path
original_connect = sqlite3.connect
def fail_target(database, *args, **kwargs):
    if isinstance(database, Path) and database.name == 'apuq-pre-1.1.0.db':
        assert database.is_file() and database.stat().st_size == 0
        raise sqlite3.OperationalError('injected target open failure')
    return original_connect(database, *args, **kwargs)
sqlite3.connect = fail_target
"""
                code = shlex.split(command)[2]
                result = subprocess.run(
                    [sys.executable, "-c", injection + "\nexec(" + repr(code) + ")"],
                    cwd=folder, capture_output=True,
                )
                self.assertNotEqual(result.returncode, 0)
                diagnostic_ok = b"injected target open failure" in result.stderr
                self.assertTrue(diagnostic_ok, "target-open injection was not observed")
                diagnostic_ok = b"Error in sys.excepthook" not in result.stderr
                self.assertTrue(diagnostic_ok, "backup cleanup hook failed")
                self.assertEqual(db.read_bytes(), before)
                self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["apuq.db"])

    def test_existing_name_and_symlink_are_refused_and_kept(self):
        for name in DOCS:
            with self.subTest(document=name), tempfile.TemporaryDirectory() as folder:
                command = backup_command((ROOT / name).read_text())
                with sqlite3.connect(Path(folder) / "apuq.db") as source:
                    source.execute("CREATE TABLE goals (id INTEGER)")
                backup = Path(folder) / "apuq-pre-1.1.0.db"
                backup.write_bytes(b"older snapshot")
                self.assertNotEqual(subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True).returncode, 0)  # launch: sh runs the backup command quoted from the docs
                self.assertEqual(backup.read_bytes(), b"older snapshot")
                backup.unlink()
                target = Path(folder) / "elsewhere.db"
                target.write_bytes(b"not yours")
                backup.symlink_to(target)
                self.assertNotEqual(subprocess.run(["sh", "-c", command], cwd=folder, capture_output=True).returncode, 0)  # launch: sh runs the backup command quoted from the docs
                self.assertTrue(backup.is_symlink())
                self.assertEqual(target.read_bytes(), b"not yours")

    def test_section_names_migration_unc_and_is_shared(self):
        for name in DOCS:
            with self.subTest(document=name):
                section = backup_section((ROOT / name).read_text())
                self.assertNotIn("adding `goals.result`", section)
                for column in ("result", "claim_generation", "continuation_depth"):
                    self.assertIn(f"`{column}`", section)
                self.assertIn("UNC", section)
                self.assertIn("map", section)
                self.assertIn("copy", section)
                # Byte-identical in APU README, APUQ README and APUQ CHANGELOG.
                self.assertEqual(hashlib.sha256(section.encode()).hexdigest(), SECTION_SHA256)


if __name__ == "__main__":
    unittest.main()
