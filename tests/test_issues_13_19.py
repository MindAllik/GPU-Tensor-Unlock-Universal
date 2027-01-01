"""Hardware-safe unit tests for Issues #13 (Windows Internal Disk Mode) and #19 (Linux Nobara/Fedora dracut & bootloader)."""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core_detector
import linux_backend


class Issue13InternalDiskModeTests(unittest.TestCase):
    """Regression tests for GitHub Issue #13: mountvol ESP discovery & preserving stock BOOTX64.EFI."""

    def test_parse_mountvol_letter_map(self) -> None:
        sample = """
Possible values for VolumeName along with current mount points are:

    \\\\?\\Volume{11111111-2222-3333-4444-555555555555}\\
        S:\\

    \\\\?\\Volume{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}\\
        *** NO MOUNT POINTS ***

    \\\\?\\Volume{99999999-8888-7777-6666-555555555555}\\
        C:\\
"""
        parsed = core_detector._parse_mountvol_letter_map(sample)
        self.assertEqual(
            parsed.get(r"\\?\volume{11111111-2222-3333-4444-555555555555}"),
            "S:",
        )
        self.assertEqual(
            parsed.get(r"\\?\volume{99999999-8888-7777-6666-555555555555}"),
            "C:",
        )
        self.assertNotIn(r"\\?\volume{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}", parsed)

    def test_merge_issue13_mountvol_esp_detected_when_ps_letter_empty(self) -> None:
        esp_guid = "{11111111-2222-3333-4444-555555555555}"
        esp_type = "{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}"
        vol_uid = r"\\?\Volume{11111111-2222-3333-4444-555555555555}\\"
        esp_entries = [{"DiskNumber": 0, "PartitionNumber": 1, "Guid": esp_guid, "OnBootDisk": True}]

        # Exact Issue #13 case: PowerShell Get-Volume has empty DriveLetter for `mountvol S: /S`
        ps_items = [{
            "Letter": "",
            "AccessPaths": [vol_uid],
            "UniqueId": vol_uid,
            "Label": "SYSTEM",
            "FileSystem": "FAT32",
            "SizeMB": 286,
            "FreeMB": 273,
            "Guid": esp_guid,
            "DiskNumber": 0,
            "PartitionNumber": 1,
            "GptType": esp_type,
        }]

        # (a) Win32 sees S: with matching GUID even without filesystem read access (non-admin)
        win32_partial = [{
            "Letter": "S:",
            "Label": "",
            "FileSystem": "",
            "SizeMB": 286,
            "FreeMB": -1,
            "Guid": esp_guid,
            "UniqueId": vol_uid.rstrip("\\"),
            "DiskNumber": 0,
            "PartitionNumber": 1,
            "GptType": esp_type,
            "IsEsp": True,
            "HasFsInfo": False,
        }]
        res_a = core_detector._merge_internal_boot_targets(ps_items, win32_partial, esp_entries)
        self.assertEqual(len(res_a), 1)
        self.assertEqual(res_a[0]["letter"], "S:")
        self.assertEqual(res_a[0]["mode"], "esp_single")
        self.assertEqual(res_a[0]["free_mb"], 273)
        self.assertEqual(res_a[0]["size_mb"], 286)
        self.assertEqual(res_a[0]["guid"], esp_guid)

        # (b) PowerShell fails completely -> Win32 full info detects S: standalone
        win32_full = [dict(win32_partial[0], Label="SYSTEM", FileSystem="FAT32", FreeMB=273, HasFsInfo=True)]
        res_b = core_detector._merge_internal_boot_targets([], win32_full, esp_entries)
        self.assertEqual(len(res_b), 1)
        self.assertEqual(res_b[0]["letter"], "S:")
        self.assertEqual(res_b[0]["mode"], "esp_single")
        self.assertEqual(res_b[0]["free_mb"], 273)

        # (c) PowerShell AccessPaths contains "S:\\" even if Win32 list is empty
        ps_with_ap = [dict(ps_items[0], AccessPaths=["S:\\", vol_uid])]
        res_c = core_detector._merge_internal_boot_targets(ps_with_ap, [], esp_entries)
        self.assertEqual(len(res_c), 1)
        self.assertEqual(res_c[0]["letter"], "S:")

        # (d) mountvol output maps UniqueId -> "S:" when both Letter and Win32 are empty
        mv_map = {vol_uid.rstrip("\\").lower(): "S:"}
        res_d = core_detector._merge_internal_boot_targets(ps_items, [], esp_entries, mountvol_map=mv_map)
        self.assertEqual(len(res_d), 1)
        self.assertEqual(res_d[0]["letter"], "S:")

    def test_merge_safety_gates_dedup_and_sorting(self) -> None:
        esp_type = "{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}"
        ps_items = [
            # Blocked: C:
            {"Letter": "C:", "Label": "OS", "FileSystem": "FAT32", "SizeMB": 512, "FreeMB": 400, "Guid": "{c000}"},
            # Blocked: custom SystemDrive D:
            {"Letter": "D:", "Label": "SYS", "FileSystem": "FAT32", "SizeMB": 512, "FreeMB": 400, "Guid": "{d000}"},
            # Blocked: small stock 100 MB ESP (<220 MB free)
            {"Letter": "E:", "Label": "ESP100", "FileSystem": "FAT32", "SizeMB": 100, "FreeMB": 68, "Guid": "{e000}", "GptType": esp_type},
            # Blocked: NTFS
            {"Letter": "F:", "Label": "DATA", "FileSystem": "NTFS", "SizeMB": 5000, "FreeMB": 4000, "Guid": "{f000}"},
            # Blocked: dedicated FAT32 nearly full (<95 MB free)
            {"Letter": "G:", "Label": "FULL", "FileSystem": "FAT32", "SizeMB": 256, "FreeMB": 40, "Guid": "{g000}"},
            # Blocked: dedicated FAT32 with unknown free space (-1)
            {"Letter": "H:", "Label": "UNK", "FileSystem": "FAT32", "SizeMB": 256, "FreeMB": -1, "Guid": "{h000}"},
            # Accepted: spacious ESP
            {"Letter": "S:", "Label": "SYSTEM", "FileSystem": "FAT32", "SizeMB": 300, "FreeMB": 260, "Guid": "{s000}", "GptType": esp_type},
            # Accepted: dedicated FAT32
            {"Letter": "Z:", "Label": "UNLOCK", "FileSystem": "FAT32", "SizeMB": 256, "FreeMB": 250, "Guid": "{z000}"},
        ]
        # Duplicate Z: also reported by Win32
        win32_items = [{
            "Letter": "Z:",
            "Label": "UNLOCK",
            "FileSystem": "FAT32",
            "SizeMB": 256,
            "FreeMB": 250,
            "Guid": "{z000}",
            "IsEsp": False,
            "HasFsInfo": True,
        }]
        res = core_detector._merge_internal_boot_targets(ps_items, win32_items, [], system_drive="D:")
        self.assertEqual([t["letter"] for t in res], ["Z:", "S:"])
        self.assertEqual(res[0]["mode"], "dedicated_fat32")
        self.assertEqual(res[1]["mode"], "esp_single")

    def _make_fake_stage_patches(self, fake_efi_bytes: bytes, tmp_root: Path):
        """Return context managers that mock LLVM/network while exercising real file staging code."""
        v67_bytes = core_detector.build_v67_payload(is_ada=True)
        fake_booter_c = "static const unsigned char BINDATA_LABEL_UCODE_IMAGE_data[] = { 0x01, 0x02 };"
        fake_booter_bin = b"\x01\x02" * 32
        fake_boot_bin = b"\x03\x04" * 32
        fake_desc_bin = b"\x05\x06" * 16
        fake_gsp_path = tmp_root / "fake_gsp_ga10x.bin"
        fake_gsp_bytes = b"\x7fELF" + b"\xaa" * 124
        fake_gsp_path.write_bytes(fake_gsp_bytes)
        fake_gsp_sha = core_detector.sha256_bytes(fake_gsp_bytes)

        fake_specs = {
            "v67-ad102-610.43.03-four-plm.bin": (len(v67_bytes), core_detector.sha256_bytes(v67_bytes)),
            "booter_load_ad102.bin": (len(fake_booter_bin), core_detector.sha256_bytes(fake_booter_bin)),
            "gsp_boot_ad102.bin": (len(fake_boot_bin), core_detector.sha256_bytes(fake_boot_bin)),
            "gsp_boot_desc_ad102.bin": (len(fake_desc_bin), core_detector.sha256_bytes(fake_desc_bin)),
            "gsp_ga10x.bin": (len(fake_gsp_bytes), fake_gsp_sha),
        }

        def fake_dl(url, dest, sha, log_fn=print):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(fake_booter_c, encoding="ascii")
            return dest

        def fake_array_bytes(_txt, label):
            return fake_boot_bin if "IMAGE" in label else fake_desc_bin

        def fake_subproc_build(cmd, *args, **kwargs):
            # Intercept build.py invocation and write fake BOOTX64.EFI into --build-dir
            if any("build.py" in str(a) for a in cmd):
                bidx = cmd.index("--build-dir")
                bdir = Path(cmd[bidx + 1])
                bdir.mkdir(parents=True, exist_ok=True)
                (bdir / "BOOTX64.EFI").write_bytes(fake_efi_bytes)
                return mock.Mock(returncode=0, stdout="ok", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        return [
            mock.patch.object(core_detector, "CACHE_DIR", tmp_root / "cache"),
            mock.patch.object(core_detector, "ASSET_SPECS_ADA", fake_specs),
            mock.patch.object(core_detector, "find_llvm_tool", side_effect=lambda name: f"/fake/{name}"),
            mock.patch.object(core_detector, "download_verified", side_effect=fake_dl),
            mock.patch.object(core_detector, "build_booter_bundle", return_value=fake_booter_bin),
            mock.patch.object(core_detector, "_array_bytes", side_effect=fake_array_bytes),
            mock.patch.object(
                core_detector,
                "ensure_cached_gsp_firmware",
                return_value=(fake_gsp_path, len(fake_gsp_bytes), fake_gsp_sha),
            ),
            mock.patch.object(core_detector.subprocess, "run", side_effect=fake_subproc_build),
        ]

    def test_build_and_stage_custom_efi_dest_preserves_stock_bootx64(self) -> None:
        """Internal disk staging writes EFI/GPU-UNLOCK/unlockx64.efi without touching EFI/Boot/BOOTX64.EFI."""
        cfg = {
            "gpu_name": "NVIDIA GeForce RTX 4070 Ti",
            "die_name": "AD104",
            "is_ada": True,
            "board_id_hex": "0x278210de",
            "subsystem_id_hex": "0x12341462",
            "segment_hex": "0x0000",
            "bus_hex": "0x01",
            "device_hex": "0x00",
            "function_hex": "0x0",
            "chip_id_hex": "0x194000a1",
            "vram_min_hex": "0x2c00",
            "vram_max_hex": "0x3400",
            "esp_guid": "{7a8150e0-c25f-4a16-9473-4a162c4d459a}",
            "internal_disk_mode": True,
        }
        import uuid as _uuid
        esp_guid_bytes = _uuid.UUID("7a8150e0-c25f-4a16-9473-4a162c4d459a").bytes_le
        fake_efi = b"MZ" + struct.pack("<II", 0x278210DE, 0x12341462) + esp_guid_bytes + b"\x00" * 64
        stock_oem_efi = b"WINDOWS_OEM_STOCK_BOOTX64_DO_NOT_TOUCH"

        tmp_base = str(REPO_ROOT) if REPO_ROOT.drive.upper() != "C:" else None
        if sys.platform.startswith("win") and tmp_base is None:
            self.skipTest("build_and_stage_usb intentionally blocks paths on C:")
        with tempfile.TemporaryDirectory(prefix=".tmp_test_i13_", dir=tmp_base) as td:
            root = Path(td)
            fake_esp = root / "esp_vol"
            stock_boot = fake_esp / "EFI" / "Boot" / "BOOTX64.EFI"
            stock_boot.parent.mkdir(parents=True, exist_ok=True)
            stock_boot.write_bytes(stock_oem_efi)

            patches = self._make_fake_stage_patches(fake_efi, root)
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                staged = core_detector.build_and_stage_usb(
                    cfg,
                    fake_esp,
                    log_fn=lambda _: None,
                    target_mode="export",
                    efi_dest_rel="EFI/GPU-UNLOCK/unlockx64.efi",
                )

            self.assertEqual(staged, fake_esp.resolve())
            # Stock EFI/Boot/BOOTX64.EFI must be 100% untouched and NO backup created
            self.assertEqual(stock_boot.read_bytes(), stock_oem_efi)
            self.assertEqual(list((fake_esp / "EFI" / "Boot").glob("BOOTX64.BACKUP_*.EFI")), [])

            # Our internal loader is staged directly under EFI/GPU-UNLOCK/unlockx64.efi
            unlock_efi = fake_esp / "EFI" / "GPU-UNLOCK" / "unlockx64.efi"
            self.assertTrue(unlock_efi.is_file())
            self.assertEqual(unlock_efi.read_bytes(), fake_efi)

            journal = json.loads((fake_esp / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON").read_text(encoding="utf-8"))
            self.assertEqual(journal["efi_rel_path"], "EFI/GPU-UNLOCK/unlockx64.efi")
            self.assertIsNone(journal["foreign_bootloader_backup"])
            self.assertEqual(journal["bootx64_sha256"], core_detector.sha256_bytes(fake_efi))

    def test_efi_dest_rel_rejects_traversal(self) -> None:
        cfg = {
            "gpu_name": "NVIDIA GeForce RTX 4070 Ti",
            "die_name": "AD104",
            "is_ada": True,
            "board_id_hex": "0x278210de",
            "subsystem_id_hex": "0x12341462",
            "segment_hex": "0x0000",
            "bus_hex": "0x01",
            "device_hex": "0x00",
            "function_hex": "0x0",
            "chip_id_hex": "0x194000a1",
            "vram_min_hex": "0x2c00",
            "vram_max_hex": "0x3400",
            "esp_guid": "AUTO",
        }
        with self.assertRaises(ValueError):
            core_detector.build_and_stage_usb(cfg, "/tmp/out", target_mode="export", efi_dest_rel="../escape.efi")
        with self.assertRaises(ValueError):
            core_detector.build_and_stage_usb(cfg, "/tmp/out", target_mode="export", efi_dest_rel="C:/EFI/x.efi")

    def test_install_and_uninstall_internal_boot_and_legacy_backup_restore(self) -> None:
        """Verify install_internal_boot_unlock passes efi_dest_rel, never touches BOOTX64.EFI,
        and uninstall_internal_boot_unlock restores legacy v1.3.4 BOOTX64.BACKUP_*.EFI cleanly."""
        entry_guid = "{12345678-1234-1234-1234-123456789abc}"
        fake_efi = b"OUR_UNLOCK_EFI_BYTES_v135"
        fake_efi_sha = core_detector.sha256_bytes(fake_efi)
        oem_efi = b"ORIGINAL_WINDOWS_FALLBACK_BOOTX64_BYTES"
        oem_sha = core_detector.sha256_bytes(oem_efi)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            vol_dir = root / "fake_S"
            stock_boot = vol_dir / "EFI" / "Boot" / "BOOTX64.EFI"
            stock_boot.parent.mkdir(parents=True, exist_ok=True)
            stock_boot.write_bytes(oem_efi)

            bcd_calls: list[list[str]] = []

            def fake_bcd_run(cmd, *args, **kwargs):
                bcd_calls.append(list(cmd))
                if cmd[:2] == ["bcdedit", "/copy"]:
                    return mock.Mock(returncode=0, stdout=f"The entry was successfully copied to {entry_guid}.\n", stderr="")
                if cmd[:3] == ["bcdedit", "/enum", "{fwbootmgr}"]:
                    return mock.Mock(returncode=0, stdout=f"displayorder {entry_guid} {{bootmgr}}\n", stderr="")
                if cmd[:3] == ["bcdedit", "/enum", "all"]:
                    return mock.Mock(
                        returncode=0,
                        stdout=f"identifier {entry_guid}\npath \\EFI\\GPU-UNLOCK\\unlockx64.efi\ndescription GPU Tensor Unlock\n",
                        stderr="",
                    )
                return mock.Mock(returncode=0, stdout="OK\n", stderr="")

            def fake_stage(cfg, out, log_fn=print, target_mode="export", efi_dest_rel=None, **kwargs):
                self.assertEqual(efi_dest_rel, "EFI/GPU-UNLOCK/unlockx64.efi")
                self.assertTrue(cfg.get("internal_disk_mode"))
                dest = vol_dir / "EFI" / "GPU-UNLOCK" / "unlockx64.efi"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(fake_efi)
                (vol_dir / "GPU-UNLOCK").mkdir(parents=True, exist_ok=True)
                return vol_dir

            with mock.patch.object(core_detector.sys, "platform", "win32"), \
                 mock.patch.object(core_detector, "is_windows_admin", return_value=True), \
                 mock.patch.object(core_detector, "check_windows_boot_prerequisites", return_value={"is_uefi": True, "entry_guid": None}), \
                 mock.patch.object(core_detector, "_internal_boot_state_dir", return_value=state_dir), \
                 mock.patch.object(core_detector, "build_and_stage_usb", side_effect=fake_stage), \
                 mock.patch.object(core_detector.subprocess, "run", side_effect=fake_bcd_run):
                manifest = core_detector.install_internal_boot_unlock(
                    {"gpu_name": "RTX 4070 Ti"},
                    {"letter": "S:", "guid": "{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}"},
                    boot_mode="persistent",
                    log_fn=lambda _: None,
                )

                self.assertEqual(manifest["entry_guid"], entry_guid)
                self.assertEqual(manifest["efi_sha256"], fake_efi_sha)
                self.assertEqual(stock_boot.read_bytes(), oem_efi)
                self.assertIn(["bcdedit", "/set", entry_guid, "path", r"\EFI\GPU-UNLOCK\unlockx64.efi"], bcd_calls)

                # Uninstall new install: stock BOOTX64.EFI remains untouched
                res_un = core_detector.uninstall_internal_boot_unlock(log_fn=lambda _: None)
                self.assertEqual(res_un["removed_guids"], [entry_guid])
                self.assertEqual(stock_boot.read_bytes(), oem_efi)
                self.assertFalse((vol_dir / "EFI" / "GPU-UNLOCK").exists())
                self.assertFalse((vol_dir / "GPU-UNLOCK").exists())

                # Now simulate a LEGACY v1.3.4 install that overwrote EFI/Boot/BOOTX64.EFI and backed up OEM loader
                backup_name = f"BOOTX64.BACKUP_{oem_sha[:16]}.EFI"
                backup_path = vol_dir / "EFI" / "Boot" / backup_name
                stock_boot.write_bytes(fake_efi)
                backup_path.write_bytes(oem_efi)
                (vol_dir / "EFI" / "GPU-UNLOCK").mkdir(parents=True, exist_ok=True)
                (vol_dir / "EFI" / "GPU-UNLOCK" / "unlockx64.efi").write_bytes(fake_efi)
                (vol_dir / "GPU-UNLOCK").mkdir(parents=True, exist_ok=True)
                (vol_dir / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON").write_text(
                    json.dumps({
                        "bootx64_sha256": fake_efi_sha,
                        "foreign_bootloader_backup": backup_name,
                    }),
                    encoding="utf-8",
                )
                core_detector._internal_boot_manifest_path().write_text(
                    json.dumps({
                        "entry_guid": entry_guid,
                        "payload_root": str(vol_dir),
                        "efi_sha256": fake_efi_sha,
                    }),
                    encoding="utf-8",
                )

                logs: list[str] = []
                core_detector.uninstall_internal_boot_unlock(log_fn=logs.append)
                # Original OEM BOOTX64.EFI must be restored byte-for-byte and backup removed!
                self.assertTrue(stock_boot.is_file())
                self.assertEqual(stock_boot.read_bytes(), oem_efi)
                self.assertFalse(backup_path.exists())
                self.assertTrue(any("Restored original bootloader" in ln for ln in logs))

                # Legacy uninstall with a TAMPERED backup (SHA prefix mismatch) must NOT restore corrupted bytes
                bad_backup = vol_dir / "EFI" / "Boot" / f"BOOTX64.BACKUP_{oem_sha[:16]}.EFI"
                stock_boot.write_bytes(fake_efi)
                bad_backup.write_bytes(b"TAMPERED_CORRUPT_DATA")
                core_detector._internal_boot_manifest_path().write_text(
                    json.dumps({
                        "entry_guid": entry_guid,
                        "payload_root": str(vol_dir),
                        "efi_sha256": fake_efi_sha,
                    }),
                    encoding="utf-8",
                )
                core_detector.uninstall_internal_boot_unlock(log_fn=lambda _: None)
                self.assertFalse(stock_boot.exists())
                self.assertTrue(bad_backup.exists())

    def test_install_internal_boot_multi_gpu_routes_efi_dest_rel_to_stage1_only(self) -> None:
        c1 = {"gpu_name": "GPU 1", "segment_hex": "0x0000", "bus_hex": "0x01", "device_hex": "0x00", "function_hex": "0x0"}
        c2 = {"gpu_name": "GPU 2", "segment_hex": "0x0000", "bus_hex": "0x02", "device_hex": "0x00", "function_hex": "0x0"}
        stage_calls: list[tuple[int, int, str | None]] = []

        def fake_stage(cfg, out, log_fn=print, target_mode="usb", chain_next=0, stage_num=1, efi_dest_rel=None):
            stage_calls.append((stage_num, chain_next, efi_dest_rel))
            return Path(out)

        with mock.patch.object(core_detector, "build_and_stage_usb", side_effect=fake_stage):
            core_detector.build_and_stage_usb_multi(
                [c1, c2],
                "/tmp/fake_esp",
                log_fn=lambda _: None,
                target_mode="export",
                efi_dest_rel="EFI/GPU-UNLOCK/unlockx64.efi",
            )
        self.assertEqual(
            stage_calls,
            [
                (2, 0, None),
                (1, 2, "EFI/GPU-UNLOCK/unlockx64.efi"),
            ],
        )


class Issue19LinuxDracutAndBootloaderTests(unittest.TestCase):
    """Regression tests for GitHub Issue #19: Nobara/Fedora GRUB2+BLS detection & dracut --kver."""

    def test_nobara_fedora_grub2_bls_detected_as_grubby_not_systemd_boot(self) -> None:
        # Exact Issue #19 system: Nobara 44 with bootctl + /boot/loader/entries + dracut + grubby + GRUB2 BOOT_IMAGE=
        bins = {"dracut": "/usr/bin/dracut", "bootctl": "/usr/bin/bootctl", "grubby": "/usr/sbin/grubby", "grub2-mkconfig": "/usr/sbin/grub2-mkconfig"}
        paths = {Path("/usr/lib/dracut"), Path("/boot/loader/entries"), Path("/etc/fedora-release"), Path("/etc/default/grub")}
        cmdline = (
            "BOOT_IMAGE=(hd1,gpt2)/vmlinuz-7.3.10-200.nobara.fc44.x86_64 "
            "root=UUID=81ef9c0c-00da-4e85-8f65-720eb0d73759 ro rootflags=subvol=@ rhgb quiet"
        )
        res = linux_backend.detect_initramfs_and_bootloader(
            which_fn=bins.get,
            exists_fn=lambda p: p in paths,
            cmdline_text=cmdline,
            loader_info_text="",
            bootctl_installed_fn=lambda: False,
        )
        self.assertEqual(res["initramfs"], "dracut")
        self.assertEqual(res["bootloader"], "grubby (GRUB2)")

        # Even if /proc/cmdline is unavailable, bootctl is-installed == False + grubby -> grubby (GRUB2)
        res_no_cmd = linux_backend.detect_initramfs_and_bootloader(
            which_fn=bins.get,
            exists_fn=lambda p: p in paths,
            cmdline_text="",
            loader_info_text="",
            bootctl_installed_fn=lambda: False,
        )
        self.assertEqual(res_no_cmd["bootloader"], "grubby (GRUB2)")

    def test_bootloader_detection_matrix_all_distros(self) -> None:
        # 1. Genuine systemd-boot via EFI LoaderInfo variable (Arch / CachyOS / Fedora sdboot)
        res_sd1 = linux_backend.detect_initramfs_and_bootloader(
            which_fn={"mkinitcpio": "/usr/bin/mkinitcpio", "bootctl": "/usr/bin/bootctl"}.get,
            exists_fn=lambda p: p in {Path("/etc/mkinitcpio.conf"), Path("/boot/loader/entries"), Path("/boot/loader/loader.conf")},
            cmdline_text="initrd=\\initramfs-linux.img root=PARTUUID=1234 rw",
            loader_info_text="systemd-boot 257.2-1-arch",
            bootctl_installed_fn=lambda: True,
        )
        self.assertEqual(res_sd1, {"initramfs": "mkinitcpio", "bootloader": "systemd-boot"})

        # 2. Genuine systemd-boot without EFI LoaderInfo, confirmed by bootctl is-installed == True
        res_sd2 = linux_backend.detect_initramfs_and_bootloader(
            which_fn={"dracut": "/usr/bin/dracut", "bootctl": "/usr/bin/bootctl"}.get,
            exists_fn=lambda p: p in {Path("/boot/loader/entries"), Path("/boot/loader/loader.conf")},
            cmdline_text="root=UUID=abcd ro quiet",
            loader_info_text="",
            bootctl_installed_fn=lambda: True,
        )
        self.assertEqual(res_sd2, {"initramfs": "dracut", "bootloader": "systemd-boot"})

        # 3. Genuine systemd-boot fallback when bootctl is-installed returns None (restricted ESP) but loader.conf exists
        res_sd3 = linux_backend.detect_initramfs_and_bootloader(
            which_fn={"mkinitcpio": "/usr/bin/mkinitcpio", "bootctl": "/usr/bin/bootctl"}.get,
            exists_fn=lambda p: p in {Path("/boot/loader/loader.conf"), Path("/boot/loader/entries")},
            cmdline_text="root=UUID=abcd rw",
            loader_info_text="",
            bootctl_installed_fn=lambda: None,
        )
        self.assertEqual(res_sd3["bootloader"], "systemd-boot")

        # 4. Ubuntu GRUB2
        res_ub = linux_backend.detect_initramfs_and_bootloader(
            which_fn={"update-initramfs": "/usr/sbin/update-initramfs", "update-grub": "/usr/sbin/update-grub", "bootctl": "/usr/bin/bootctl"}.get,
            exists_fn=lambda p: p in {Path("/etc/default/grub"), Path("/usr/share/initramfs-tools")},
            cmdline_text="BOOT_IMAGE=/boot/vmlinuz-6.8.0-generic root=UUID=abcd ro quiet",
            loader_info_text="",
            bootctl_installed_fn=lambda: False,
        )
        self.assertEqual(res_ub, {"initramfs": "initramfs-tools", "bootloader": "GRUB2"})

        # 5. Arch GRUB2 (with bootctl installed via systemd)
        res_arch_grub = linux_backend.detect_initramfs_and_bootloader(
            which_fn={"mkinitcpio": "/usr/bin/mkinitcpio", "grub-mkconfig": "/usr/bin/grub-mkconfig", "bootctl": "/usr/bin/bootctl"}.get,
            exists_fn=lambda p: p in {Path("/etc/mkinitcpio.conf"), Path("/etc/default/grub")},
            cmdline_text="BOOT_IMAGE=/vmlinuz-linux root=UUID=abcd rw",
            loader_info_text="",
            bootctl_installed_fn=lambda: False,
        )
        self.assertEqual(res_arch_grub, {"initramfs": "mkinitcpio", "bootloader": "GRUB2"})

    def test_detect_os_release_nobara(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "os-release"
            p.write_text('NAME="Nobara Linux"\nID=nobara\nPRETTY_NAME="Nobara Linux 44 (KDE Plasma Desktop Edition)"\n', encoding="utf-8")
            with mock.patch.object(linux_backend, "Path", side_effect=lambda arg: p if str(arg) == "/etc/os-release" else Path(arg)):
                info = linux_backend.detect_os_release()
            self.assertEqual(info["id"], "nobara")
            self.assertEqual(info["family"], "rpm")

    def test_install_linux_dkms_dracut_targets_running_kver_and_prints_grubby(self) -> None:
        captured_cmds: list[str] = []
        logs: list[str] = []

        def fake_priv(script_cmd: str, log_fn):
            captured_cmds.append(script_cmd)
            return 0

        env = {
            "initramfs_tool": "dracut",
            "distro_family": "rpm",
            "bootloader": "grubby (GRUB2)",
            "linux_boot_option": "gpu_unlock.targets=0000:01:00.0 gpu_unlock.ada_experimental=1",
            "is_mobile": False,
            "rtd3_state": {"rtd3_active": False},
        }
        with tempfile.TemporaryDirectory() as td:
            fake_assets = Path(td) / "assets"
            fake_assets.mkdir()
            with mock.patch.object(linux_backend, "build_all_linux_firmware_assets", return_value=fake_assets), \
                 mock.patch.object(linux_backend, "_run_privileged_shell", side_effect=fake_priv):
                res = linux_backend.install_linux_dkms_and_firmware(env, log_fn=logs.append)

        self.assertEqual(res["returncode"], 0)
        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        self.assertIn('dracut --force --kver "$(uname -r)"', cmd)
        self.assertNotIn("--regenerate-all", cmd)
        self.assertIn('-k "$(uname -r)"', cmd)
        self.assertIn("sudo grubby --update-kernel=ALL --args=", res["boot_guide"])
        self.assertNotIn("[systemd-boot]", res["boot_guide"])

        # Non-zero exit code must log an [ERROR]
        err_logs: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            fake_assets = Path(td) / "assets"
            fake_assets.mkdir()
            with mock.patch.object(linux_backend, "build_all_linux_firmware_assets", return_value=fake_assets), \
                 mock.patch.object(linux_backend, "_run_privileged_shell", return_value=2):
                res_err = linux_backend.install_linux_dkms_and_firmware(env, log_fn=err_logs.append)
        self.assertEqual(res_err["returncode"], 2)
        self.assertTrue(any("[ERROR]" in ln and "exit code 2" in ln for ln in err_logs))

    def test_export_linux_bundle_uses_dracut_kver_not_regenerate_all(self) -> None:
        env = {
            "initramfs_tool": "dracut",
            "distro_family": "rpm",
            "bootloader": "grubby (GRUB2)",
            "linux_boot_option": "gpu_unlock.targets=0000:01:00.0 gpu_unlock.ada_experimental=1",
        }
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_assets = td_path / "assets"
            fake_assets.mkdir()
            (fake_assets / "dummy.bin").write_bytes(b"1234")
            out_dir = td_path / "export"
            out_dir.mkdir()

            with mock.patch.object(linux_backend, "build_all_linux_firmware_assets", return_value=fake_assets):
                bundle = linux_backend.export_linux_bundle_to_folder(out_dir, env, log_fn=lambda _: None)

            install_sh = (bundle / "install_bundle_root.sh").read_text(encoding="utf-8")
            self.assertIn('KVER="$(uname -r)"', install_sh)
            self.assertIn('dracut --force --kver "$KVER"', install_sh)
            self.assertNotIn("--regenerate-all", install_sh)
            self.assertIn('-k "$KVER"', install_sh)

            guide = (bundle / "BOOTLOADER_INSTRUCTIONS.txt").read_text(encoding="utf-8")
            self.assertIn("sudo grubby --update-kernel=ALL --args=", guide)
            self.assertNotIn("[systemd-boot]", guide)

    def test_opensuse_grub2_instructions_and_turing_dmesg_and_rc126_no_fallback(self) -> None:
        # 1. openSUSE (rpm family + GRUB2 without grubby) must emit grub2-mkconfig, not grubby
        suse_guide = linux_backend.format_bootloader_instructions(
            "gpu_unlock.targets=0000:01:00.0", "rpm", "GRUB2"
        )
        self.assertIn("grub2-mkconfig", suse_guide)
        self.assertNotIn("sudo grubby", suse_guide)

        # 2. Turing kernel log lines parsed cleanly
        turing_log = (
            "[    1.10] gpu_unlock 0000:01:00.0: entry: plm=0xffffff8f\n"
            "[    1.20] gpu_unlock 0000:01:00.0: TU102 payload result: all_expected=1\n"
            "[    1.25] gpu_unlock 0000:01:00.0: selector result: SS0=0x88888888\n"
            "[    1.26] gpu_unlock 0000:01:00.0: selector result: SS1=0x00000008\n"
            "[    1.30] gpu_unlock 0000:01:00.0: post-unlock Turing SEC2 reset released, FLR skipped, WPR2=00000000:00000000 PLM=0xffffffef SS0=88888888 SS1=00000008\n"
            "[    1.31] gpu_unlock: unlocked 0000:01:00.0\n"
        )
        parsed = linux_backend.parse_linux_kernel_log_text(turing_log, expected_bdf="0000:01:00.0")
        self.assertTrue(parsed["found"])
        self.assertTrue(parsed["unlocked"])
        self.assertIn("TU102 payload result", parsed["payload_line"])
        self.assertIn("post-unlock Turing SEC2", parsed["flr_line"])

        # 3. build_and_apply_linux_unlock with rc=126 (manual sudo needed) must NOT double-build/fallback
        env_unbound = {
            "pci_bdf": "0000:01:00.0",
            "bound_driver": "unbound",
            "linux_modprobe_cmd": "modprobe gpu_unlock targets=0000:01:00.0",
            "initramfs_tool": "dracut",
            "distro_family": "rpm",
            "bootloader": "grubby (GRUB2)",
        }
        with tempfile.TemporaryDirectory() as td:
            fake_assets = Path(td) / "assets"
            fake_assets.mkdir()
            with mock.patch.object(linux_backend, "build_all_linux_firmware_assets", return_value=fake_assets) as m_build, \
                 mock.patch.object(linux_backend, "_run_privileged_shell", return_value=126), \
                 mock.patch.object(linux_backend, "install_linux_dkms_and_firmware") as m_fallback:
                res = linux_backend.build_and_apply_linux_unlock(env_unbound, log_fn=lambda _: None)
            self.assertEqual(res["returncode"], 126)
            self.assertEqual(res["mode"], "live_modprobe")
            m_build.assert_called_once()
            m_fallback.assert_not_called()

        # 4. export_linux_bundle_to_folder safely shell-quotes special chars in boot_opt
        env_quote = {
            "initramfs_tool": "dracut",
            "distro_family": "rpm",
            "bootloader": "grubby (GRUB2)",
            "linux_boot_option": "gpu_unlock.targets=0000:01:00.0 'quoted'",
        }
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fa = tdp / "a"; fa.mkdir(); (fa / "x.bin").write_bytes(b"0")
            out = tdp / "out"; out.mkdir()
            with mock.patch.object(linux_backend, "build_all_linux_firmware_assets", return_value=fa):
                bdir = linux_backend.export_linux_bundle_to_folder(out, env_quote, log_fn=lambda _: None)
            sh = (bdir / "install_bundle_root.sh").read_text(encoding="utf-8")
            self.assertIn("printf '%s\\n'", sh)
            self.assertNotIn("echo 'Add kernel parameter: gpu_unlock.targets=0000:01:00.0 'quoted''", sh)


if __name__ == "__main__":
    unittest.main()
