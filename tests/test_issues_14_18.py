"""Hardware-safe unit tests for Issues #18 (2x RTX 3090 Multi-GPU subsys mismatch & chaining) and #14 (UEFI/host checks)."""

from __future__ import annotations

import json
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


class Issue18MultiGpuSubsysAndChainingTests(unittest.TestCase):
    """Regression tests for GitHub Issue #18: NVML vs PCI.sys 0x2C mismatch, dual-pinned subsys, multi-GPU journal."""

    def test_reconcile_issue18_dual_3090_windows_pnp_overrides_nvml(self) -> None:
        pnp_gpus = [
            {
                "gpu_name": "NVIDIA GeForce RTX 3090",
                "dev16": 0x2204,
                "board_id_hex": "0x220410de",
                "subsystem_id_hex": "0x40411458",
                "domain": 0,
                "bus": 0x0D,
                "dev": 0,
                "func": 0,
            },
            {
                "gpu_name": "NVIDIA GeForce RTX 3090",
                "dev16": 0x2204,
                "board_id_hex": "0x220410de",
                "subsystem_id_hex": "0x87da1043",
                "domain": 0,
                "bus": 0x0E,
                "dev": 0,
                "func": 0,
            },
        ]

        # GPU #0 matches NVML (0x40411458) -> no mismatch
        eff0, alt0, mis0, src0, _ = core_detector._reconcile_gpu_subsystem_from_os_pci(
            0, 0x0D, 0, 0, "0x220410de", "0x40411458", pnp_gpus, []
        )
        self.assertEqual(eff0, "0x40411458")
        self.assertEqual(alt0, "0x40411458")
        self.assertFalse(mis0)
        self.assertIn("Windows PCI.sys", src0)

        # GPU #1 NVML reports GPU #0's 0x40411458 while Windows pci.sys hardware 0x2C is ASUS 0x87da1043
        eff1, alt1, mis1, src1, _ = core_detector._reconcile_gpu_subsystem_from_os_pci(
            0, 0x0E, 0, 0, "0x220410de", "0x40411458", pnp_gpus, []
        )
        self.assertEqual(eff1, "0x87da1043")
        self.assertEqual(alt1, "0x40411458")
        self.assertTrue(mis1)
        self.assertTrue(any("overrides NVML" in s for s in src1))

    def test_reconcile_linux_sysfs_hw_only_overrides_nvml(self) -> None:
        # Real sysfs subsystem_vendor/device (subsys_from_hw=True) overrides NVML
        linux_hw = [{
            "domain": 0, "bus": 0x0E, "dev": 0, "func": 0,
            "board_id_hex": "0x220410de", "subsystem_id_hex": "0x87da1043",
            "subsys_from_hw": True, "bound_driver": "nvidia",
        }]
        eff, alt, mis, _, drv = core_detector._reconcile_gpu_subsystem_from_os_pci(
            0, 0x0E, 0, 0, "0x220410de", "0x40411458", [], linux_hw
        )
        self.assertEqual((eff, alt, mis, drv), ("0x87da1043", "0x40411458", True, "nvidia"))

        # Fabricated lspci fallback (subsys_from_hw=False) must NOT override NVML
        linux_lspci = [{
            "domain": 0, "bus": 0x0E, "dev": 0, "func": 0,
            "board_id_hex": "0x220410de", "subsystem_id_hex": "0x220410de",
            "subsys_from_hw": False, "bound_driver": "unknown",
        }]
        eff2, alt2, mis2, _, _ = core_detector._reconcile_gpu_subsystem_from_os_pci(
            0, 0x0E, 0, 0, "0x220410de", "0x40411458", [], linux_lspci
        )
        self.assertEqual((eff2, alt2, mis2), ("0x40411458", "0x40411458", False))

    def test_validate_and_verify_dual_pinned_subsystem_alt(self) -> None:
        cfg = {
            "gpu_name": "NVIDIA GeForce RTX 3090",
            "die_name": "GA102",
            "is_ada": False,
            "board_id_hex": "0x220410de",
            "subsystem_id_hex": "0x87da1043",
            "subsystem_alt_hex": "0x40411458",
            "segment_hex": "0x0000",
            "bus_hex": "0x0e",
            "device_hex": "0x00",
            "function_hex": "0x0",
            "chip_id_hex": "0x172000a1",
            "vram_min_hex": "0x5c00",
            "vram_max_hex": "0x6400",
            "esp_guid": "AUTO",
        }
        val = core_detector.validate_target_profile(cfg)
        self.assertEqual(val["subsys_id"], 0x87DA1043)
        self.assertEqual(val["subsys_alt_id"], 0x40411458)

        board_b = struct.pack("<I", 0x220410DE)
        pri_b = struct.pack("<I", 0x87DA1043)
        alt_b = struct.pack("<I", 0x40411458)

        # Both primary and alt present -> passes
        core_detector.verify_compiled_efi_profile(board_b + pri_b + alt_b, val)
        # Missing alt -> fails
        with self.assertRaisesRegex(RuntimeError, "GU_BOARD_SUBSYSTEM_ALT"):
            core_detector.verify_compiled_efi_profile(board_b + pri_b, val)
        # Template 0xf2941569 leaked when neither primary nor alt is 0xf2941569 -> fails
        with self.assertRaisesRegex(RuntimeError, "default template subsystem"):
            core_detector.verify_compiled_efi_profile(
                board_b + pri_b + alt_b + struct.pack("<I", 0xF2941569), val
            )

    def test_multi_gpu_journal_and_report_matching_stage2_different_subsys(self) -> None:
        c1 = {
            "gpu_name": "NVIDIA GeForce RTX 3090",
            "die_name": "GA102",
            "is_ada": False,
            "board_id_hex": "0x220410de",
            "subsystem_id_hex": "0x40411458",
            "segment_hex": "0x0000",
            "bus_hex": "0x0d",
            "device_hex": "0x00",
            "function_hex": "0x0",
            "chip_id_hex": "0x172000a1",
            "vram_min_hex": "0x5c00",
            "vram_max_hex": "0x6400",
            "esp_guid": "AUTO",
        }
        c2 = dict(c1, bus_hex="0x0e", subsystem_id_hex="0x87da1043", subsystem_alt_hex="0x40411458")

        with tempfile.TemporaryDirectory() as td:
            vol = Path(td)
            jpath = vol / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON"
            jpath.parent.mkdir(parents=True, exist_ok=True)

            def fake_stage(cfg, out, log_fn=print, target_mode="usb", chain_next=0, stage_num=1):
                if stage_num == 1:
                    jpath.write_text(json.dumps({
                        "schema_version": 2,
                        "profile": {
                            "board_id_hex": cfg["board_id_hex"],
                            "subsystem_id_hex": cfg["subsystem_id_hex"],
                        },
                    }), encoding="utf-8")
                return vol

            with mock.patch.object(core_detector, "build_and_stage_usb", side_effect=fake_stage):
                core_detector.build_and_stage_usb_multi([c1, c2], vol, log_fn=lambda _: None)

            jdata = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertEqual(len(jdata["profiles"]), 2)
            self.assertEqual(jdata["profiles"][0]["subsystem_id_hex"], "0x40411458")
            self.assertEqual(jdata["profiles"][1]["subsystem_id_hex"], "0x87da1043")
            self.assertEqual(jdata["profiles"][1]["subsystem_alt_hex"], "0x40411458")

            # Simulate RUN00 (Card 1) and RUN01 (Card 2 with ASUS 0x87da1043)
            run01 = vol / "GPU-UNLOCK" / "RUN01"
            run01.mkdir(parents=True, exist_ok=True)
            (run01 / "REPORT.TXT").write_text(
                "NVIDIA GPU TENSOR UNLOCK / UEFI PRE-BOOT TRANSACTION v1.3.4\n"
                "RUN01\n"
                "RUN_ID=RUN01 VERSION=1.3.4 BOARD_ID=0x220410de SUBSYSTEM=0x87da1043 BDF=0:14:0.0 ARCH=AMPERE\n"
                "SELECTOR RESULT: SS0=0x88888888 matched=1 status=0\n"
                "SELECTOR RESULT: SS1=0x00000008 matched=1 status=0\n"
                "HANDOFF_STATE stage=handoff_prepared\n"
                "FINAL status=0x0 stage=post-unlock-handoff attempted=1 driver_release=1 clean=1\n",
                encoding="utf-8",
            )
            # Even when UI dropdown selects Card 1 (c1), reading the multi-GPU USB report succeeds!
            rep = core_detector.read_latest_usb_report(vol, expected_profile=c1)
            self.assertTrue(rep["found"])
            self.assertTrue(rep["profile_matched"])
            self.assertTrue(rep["success"])
            self.assertEqual(rep["subsystem_id_hex"], "0x87da1043")

    def test_detect_host_preserves_secondary_gpu_absent_from_nvml(self) -> None:
        """If NVML/nvidia-smi sees GPU #0 while GPU #1 is stopped (Code 12) or vfio-pci, BOTH must appear."""
        fake_smi = (
            "560.70",
            [{
                "index": 0,
                "gpu_name": "NVIDIA GeForce RTX 3090",
                "gpu_uuid": "GPU-11111111-2222-3333-4444-555555555555",
                "pci_bdf": "0000:0d:00.0",
                "domain": 0, "bus": 0x0D, "dev": 0, "func": 0,
                "dev16": 0x2204,
                "board_id_hex": "0x220410de",
                "subsystem_id_hex": "0x40411458",
                "vram_mib": 24576,
                "vram_min_hex": "0x5c00",
                "vram_max_hex": "0x6400",
                "vbios_version": "94.02.59.00.60",
                "power_default_w": 420.0,
                "power_min_w": 100.0,
                "power_max_w": 450.0,
            }],
        )
        fake_linux_pci = [
            {
                "gpu_name": "NVIDIA GeForce RTX 3090",
                "dev16": 0x2204,
                "pci_bdf": "0000:0d:00.0",
                "board_id_hex": "0x220410de",
                "subsystem_id_hex": "0x40411458",
                "subsys_from_hw": True,
                "domain": 0, "bus": 0x0D, "dev": 0, "func": 0,
                "bus_hex": "0x0d",
                "bound_driver": "nvidia",
            },
            {
                "gpu_name": "NVIDIA GeForce RTX 3090",
                "dev16": 0x2204,
                "pci_bdf": "0000:0e:00.0",
                "board_id_hex": "0x220410de",
                "subsystem_id_hex": "0x87da1043",
                "subsys_from_hw": True,
                "domain": 0, "bus": 0x0E, "dev": 0, "func": 0,
                "bus_hex": "0x0e",
                "bound_driver": "vfio-pci",
            },
        ]
        with mock.patch.object(core_detector.sys, "platform", "linux"), \
             mock.patch.object(core_detector, "_load_nvml_library", return_value=None), \
             mock.patch.object(core_detector, "_query_cuda_sm_info", return_value={}), \
             mock.patch.object(core_detector, "_query_windows_pnp_gpus", return_value=[]), \
             mock.patch.object(core_detector, "_query_linux_pci_gpus", return_value=fake_linux_pci), \
             mock.patch.object(core_detector, "_query_nvidia_smi_gpus", return_value=fake_smi):
            env = core_detector.detect_host_environment()

        self.assertEqual(len(env["gpus"]), 2)
        self.assertEqual(env["gpus"][0]["pci_bdf"], "0000:0d:00.0")
        self.assertEqual(env["gpus"][1]["pci_bdf"], "0000:0e:00.0")
        self.assertEqual(env["gpus"][1]["subsystem_id_hex"], "0x87da1043")
        self.assertEqual(env["gpus"][1]["bound_driver"], "vfio-pci")

    def test_markdown_report_notes_subsystem_mismatch(self) -> None:
        md = core_detector.format_markdown_report(
            {
                "gpu_name": "NVIDIA GeForce RTX 3090",
                "die_name": "GA102",
                "support_tier": "hardware_tested",
                "board_id_hex": "0x220410de",
                "subsystem_id_hex": "0x87da1043",
                "nvml_subsystem_id_hex": "0x40411458",
                "subsystem_mismatch": True,
                "pci_bdf": "0000:0e:00.0",
            },
            [],
            "sample log",
        )
        self.assertIn("0x87da1043", md)
        self.assertIn("0x40411458", md)
        self.assertIn("PCI.sys 0x2C", md)

    def test_reconcile_rejects_ambiguous_multi_segment_pnp_collision(self) -> None:
        # Two segments with same (bus=0x01, dev=0, func=0, board_id) in Windows SetupAPI -> ambiguous, do not override
        dup_pnp = [
            {"bus": 1, "dev": 0, "func": 0, "board_id_hex": "0x220410de", "subsystem_id_hex": "0x11111458"},
            {"bus": 1, "dev": 0, "func": 0, "board_id_hex": "0x220410de", "subsystem_id_hex": "0x22221043"},
        ]
        eff, alt, mis, _, _ = core_detector._reconcile_gpu_subsystem_from_os_pci(
            0, 1, 0, 0, "0x220410de", "0x40411458", dup_pnp, []
        )
        self.assertEqual((eff, alt, mis), ("0x40411458", "0x40411458", False))

    def test_configure_kernel32_win32_sets_64bit_void_p_handle_types(self) -> None:
        import ctypes
        if not sys.platform.startswith("win"):
            self.skipTest("Win32 kernel32 ctypes test")
        k32 = core_detector._configure_kernel32_win32(ctypes.windll.kernel32)
        self.assertIs(k32.CreateFileW.restype, ctypes.c_void_p)
        self.assertIs(k32.FindFirstVolumeW.restype, ctypes.c_void_p)
        self.assertEqual(k32.CloseHandle.argtypes, [ctypes.c_void_p])
        self.assertEqual(k32.DeviceIoControl.argtypes[0], ctypes.c_void_p)
        self.assertEqual(k32.WaitForSingleObject.argtypes[0], ctypes.c_void_p)


if __name__ == "__main__":
    unittest.main()
