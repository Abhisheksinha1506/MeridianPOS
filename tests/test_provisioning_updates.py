"""Tests for provisioning pipeline and OTA update manager."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from meridian_pos.core import AuditLogger, DatabaseManager, load_store_config
from meridian_pos.provisioning import DeviceProfile, ProvisioningEngine
from meridian_pos.updates import TargetConstraint, UpdateManager, UpdatePackage, UpdateStatus


class TestProvisioningAndUpdates(unittest.TestCase):
    def test_provisioning_profile_execution(self) -> None:
        profile_path = Path(__file__).resolve().parents[1] / "config" / "profiles" / "sample_pos.json"
        profile = DeviceProfile.from_json_file(profile_path)
        db = DatabaseManager(":memory:")
        try:
            audit = AuditLogger(db)
            with tempfile.TemporaryDirectory() as tmp:
                work_dir = Path(tmp)
                engine = ProvisioningEngine(db, audit, work_dir)
                result = engine.execute(profile)
                self.assertEqual(result.status, "completed")
                self.assertTrue(result.reboot_required)
                self.assertTrue((work_dir / "reboot.flag").is_file())
                self.assertTrue((work_dir / "trust_status.txt").is_file())
                self.assertEqual(len(result.step_results), 6)
        finally:
            db.close()

    def test_update_manager_eligibility_checksum_and_install(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
        cfg = load_store_config(cfg_path)
        db = DatabaseManager(":memory:")
        try:
            audit = AuditLogger(db)
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                staging = tmp_path / "staging"
                mgr = UpdateManager(db, audit, cfg, staging)

                pkg_file = tmp_path / "patch-1.0.pkg"
                pkg_file.write_bytes(b"meridian-update-payload-v1")
                good_sha = UpdateManager.sha256_file(pkg_file)

                # 1. Not applicable due to market mismatch (store_default.ini is IN)
                pkg_na = UpdatePackage(
                    package_id="PKG-NA",
                    version="1.0.0",
                    filename="patch-1.0.pkg",
                    sha256=good_sha,
                    constraints=TargetConstraint(markets=["US"], roles=["POS"]),
                )
                self.assertEqual(mgr.apply_package(pkg_na, pkg_file), UpdateStatus.NOT_APPLICABLE)

                # 2. Bad checksum
                pkg_bad = UpdatePackage(
                    package_id="PKG-BAD",
                    version="1.0.0",
                    filename="patch-1.0.pkg",
                    sha256="f" * 64,
                    constraints=TargetConstraint(markets=["IN"], roles=["POS"]),
                )
                self.assertEqual(mgr.apply_package(pkg_bad, pkg_file), UpdateStatus.BAD_CHECKSUM)

                # 3. Valid install
                pkg_ok = UpdatePackage(
                    package_id="PKG-OK",
                    version="1.0.0",
                    filename="patch-1.0.pkg",
                    sha256=good_sha,
                    constraints=TargetConstraint(markets=["IN"], roles=["POS"], min_image_version="1.0.0"),
                )
                self.assertEqual(mgr.apply_package(pkg_ok, pkg_file), UpdateStatus.INSTALLED)
                self.assertTrue((staging / "PKG-OK" / "patch-1.0.pkg").is_file())

                xml_ledger = mgr.export_xml_ledger()
                self.assertIn("PKG-OK", xml_ledger)
                self.assertIn("PKG-BAD", xml_ledger)
                self.assertIn("PKG-NA", xml_ledger)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
