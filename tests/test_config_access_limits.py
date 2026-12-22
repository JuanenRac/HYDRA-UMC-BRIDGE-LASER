# =============================================================================
# HYDRA-UMC-BRIDGE-LASER - tests/test_config_access_limits.py
# Copyright (C) 2026 JuanenRac (Electro Hobby 3D) <electrohobby3d@gmail.com>
# GPL-3.0-or-later - see LICENSE
# =============================================================================
"""Limits and failures of the configuration-access helpers, forced with doubles so they behave the same on every platform and account.

The operating system calls that decide access (``os.access``, ``shutil.chown``, the group database) are replaced, so no root, no real permission bits
and no real group are needed.
"""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from hydra_umc_bridge_laser import config_access
from hydra_umc_bridge_laser.config_access import check_access, diagnose_access, ensure_directory, group_exists, migrate_legacy_config

GROUP = "hydra-test-group"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)


class DiagnoseTests(Base):
    def make_file(self) -> Path:
        directory = self.base / "service"
        directory.mkdir()
        path = directory / "bridge-laser.toml"
        path.write_text("a = 1\n", encoding="utf-8")
        return path

    def test_a_readable_file_in_enterable_directories_gives_no_reason(self):
        with mock.patch.object(config_access.os, "access", return_value=True):
            self.assertEqual(diagnose_access(str(self.make_file())), "")

    def test_a_directory_that_cannot_be_entered_is_named_with_its_mode_and_owner(self):
        path = self.make_file()
        denied = path.parent

        def access(item, mode):
            return Path(item) != denied

        with mock.patch.object(config_access.os, "access", side_effect=access):
            reason = diagnose_access(str(path))
        self.assertIn(f"the directory {denied} cannot be entered", reason)
        self.assertIn("owner uid", reason)
        self.assertIn("group gid", reason)

    def test_an_access_check_that_raises_counts_as_not_entered(self):
        path = self.make_file()
        with mock.patch.object(config_access.os, "access", side_effect=OSError("boom")):
            reason = diagnose_access(str(path))
        self.assertIn("cannot be entered", reason)

    def test_a_directory_that_cannot_be_inspected_says_so_instead_of_failing(self):
        path = self.make_file()
        with mock.patch.object(config_access.os, "access", return_value=False), mock.patch.object(config_access.stat, "filemode", side_effect=OSError("gone")):
            reason = diagnose_access(str(path))
        self.assertIn("it cannot be inspected", reason)
        self.assertNotIn("owner uid", reason)

    def test_the_directory_nearest_the_root_that_cannot_be_entered_is_the_one_named(self):
        path = self.make_file()
        with mock.patch.object(config_access.os, "access", return_value=False):
            reason = diagnose_access(str(path))
        self.assertNotIn(f"the directory {path.parent} ", reason)
        self.assertIn("the directory ", reason)

    def test_a_file_that_cannot_be_read_is_named_with_its_mode(self):
        path = self.make_file()

        def access(item, mode):
            return Path(item) != path

        with mock.patch.object(config_access.os, "access", side_effect=access):
            reason = diagnose_access(str(path))
        self.assertIn(f"the file {path} cannot be read by this account", reason)
        self.assertIn("mode ", reason)

    def test_a_missing_file_in_an_existing_directory_is_a_missing_file_not_a_permission(self):
        directory = self.base / "service"
        directory.mkdir()
        with mock.patch.object(config_access.os, "access", return_value=True):
            reason = diagnose_access(str(directory / "absent.toml"))
        self.assertEqual(reason, f"the file {directory / 'absent.toml'} does not exist")

    def test_a_missing_directory_is_a_missing_file(self):
        with mock.patch.object(config_access.os, "access", return_value=True):
            self.assertIn("does not exist", diagnose_access(str(self.base / "nope" / "deeper" / "a.toml")))


class CheckAccessTests(Base):
    def test_a_path_that_opens_badly_but_has_no_permission_reason_reports_the_error_type(self):
        message = check_access(str(self.base))  # a directory: it cannot be opened as a file, yet it is readable and present
        self.assertEqual(message[0], 2)
        self.assertIn("cannot read the configuration file", message[1])
        self.assertTrue("Error" in message[1])

    def test_an_empty_file_is_readable(self):
        path = self.base / "empty.toml"
        path.write_bytes(b"")
        code, message = check_access(str(path))
        self.assertEqual(code, 0)
        self.assertIn(str(path), message)

    def test_an_open_that_fails_is_refused_with_the_reason_of_the_diagnosis(self):
        path = self.base / "file.toml"
        path.write_text("a = 1\n", encoding="utf-8")
        with mock.patch("builtins.open", side_effect=PermissionError("no")), mock.patch.object(config_access, "diagnose_access", return_value="the reason"):
            code, message = check_access(str(path))
        self.assertEqual(code, 2)
        self.assertTrue(message.endswith(": the reason"))


class MigrationLimitsTests(Base):
    def setUp(self):
        super().setUp()
        self.legacy = self.base / "old.toml"
        self.target = self.base / "new" / "bridge-laser.toml"

    def test_the_group_is_applied_to_the_copy_and_never_to_the_old_file(self):
        self.legacy.write_text("a = 1\n", encoding="utf-8")
        with mock.patch.object(config_access.shutil, "chown") as chown:
            self.assertEqual(migrate_legacy_config(str(self.legacy), str(self.target), GROUP), "migrated")
        chown.assert_called_once_with(self.target, user="root", group=GROUP)

    def test_no_group_means_no_ownership_change(self):
        self.legacy.write_text("a = 1\n", encoding="utf-8")
        with mock.patch.object(config_access.shutil, "chown") as chown:
            self.assertEqual(migrate_legacy_config(str(self.legacy), str(self.target)), "migrated")
        chown.assert_not_called()

    def test_a_legacy_path_that_is_a_directory_is_nothing_to_migrate(self):
        self.legacy.mkdir()
        self.assertEqual(migrate_legacy_config(str(self.legacy), str(self.target)), "none")
        self.assertFalse(self.target.exists())

    def test_a_target_that_is_a_directory_counts_as_already_there(self):
        self.legacy.write_text("a = 1\n", encoding="utf-8")
        self.target.mkdir(parents=True)
        self.assertEqual(migrate_legacy_config(str(self.legacy), str(self.target)), "kept")

    def test_a_failed_ownership_change_leaves_the_error_visible(self):
        self.legacy.write_text("a = 1\n", encoding="utf-8")
        with mock.patch.object(config_access.shutil, "chown", side_effect=PermissionError("not root")):
            with self.assertRaises(PermissionError):
                migrate_legacy_config(str(self.legacy), str(self.target), GROUP)
        self.assertTrue(self.legacy.is_file())


class EnsureDirectoryLimitsTests(Base):
    def test_the_group_is_applied_to_the_directory(self):
        directory = self.base / "hydra-umc-bridge-laser"
        with mock.patch.object(config_access.shutil, "chown") as chown:
            self.assertEqual(ensure_directory(str(directory), GROUP), "ready")
        chown.assert_called_once_with(directory, user="root", group=GROUP)

    def test_no_group_means_no_ownership_change(self):
        with mock.patch.object(config_access.shutil, "chown") as chown:
            ensure_directory(str(self.base / "hydra-umc-bridge-laser"))
        chown.assert_not_called()

    def test_a_nested_shared_directory_name_is_refused_before_anything_is_created(self):
        nested = self.base / "deep" / "hydra-umc"
        with self.assertRaises(ValueError):
            ensure_directory(str(nested), GROUP)
        self.assertFalse(nested.exists())

    def test_a_similar_name_is_not_the_shared_directory(self):
        self.assertEqual(ensure_directory(str(self.base / "hydra-umc-other")), "ready")


class GroupExistsTests(unittest.TestCase):
    def test_a_known_group_is_found(self):
        fake = types.SimpleNamespace(getgrnam=mock.Mock(return_value=object()))
        with mock.patch.dict(sys.modules, {"grp": fake}):
            self.assertTrue(group_exists(GROUP))
        fake.getgrnam.assert_called_once_with(GROUP)

    def test_an_unknown_group_is_not_found(self):
        fake = types.SimpleNamespace(getgrnam=mock.Mock(side_effect=KeyError(GROUP)))
        with mock.patch.dict(sys.modules, {"grp": fake}):
            self.assertFalse(group_exists(GROUP))

    def test_a_system_without_a_group_database_has_no_groups(self):
        with mock.patch.dict(sys.modules, {"grp": None}):
            self.assertFalse(group_exists(GROUP))


if __name__ == "__main__":
    unittest.main()
