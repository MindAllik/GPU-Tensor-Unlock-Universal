#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Universal Hardware Inspector, Firmware Asset Builder, and UEFI Compiler
for NVIDIA Ada Lovelace (AD10x), Ampere (GA10x) & Turing (TU10x) GPUs on Windows 10 / 11."""

from __future__ import annotations

import ctypes
import glob
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Callable

APP_ROOT = Path(__file__).resolve().parent
UEFI_DIR = APP_ROOT / "windows" / "uefi"
CACHE_DIR = APP_ROOT / ".firmware_cache"
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB hard cap (nvidia-utils .pkg.tar.zst is ~285 MB)


def get_app_version() -> str:
    readme = APP_ROOT / "README.md"
    if readme.is_file():
        m = re.search(r"\*\*Version:\s*([0-9]+\.[0-9]+\.[0-9]+)\*\*", readme.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1)
    return "1.3.5"


APP_VERSION: str = get_app_version()

CHIP_BY_PMC: dict[str, tuple[int, bool]] = {
    "AD102": (0x192000A1, True),
    "AD103": (0x193000A1, True),
    "AD104": (0x194000A1, True),
    "AD106": (0x196000A1, True),
    "AD107": (0x197000A1, True),
    "GA102": (0x172000A1, False),
    "GA103": (0x173000A1, False),
    "GA104": (0x174000A1, False),
    "GA106": (0x176000A1, False),
    "GA107": (0x177000A1, False),
    "TU102": (0x162000A1, False),
    "TU104": (0x164000A1, False),
    "TU106": (0x166000A1, False),
}

# Explicit versioned allowlist of desktop Ada Lovelace (AD10x), Ampere (GA10x) & Turing (TU10x) PCI Device IDs,
# synchronized with kernel/gpu_unlock/main.c and kernel/gpu_unlock/arch_610.h.
# Format: dev16 -> (die_name, default_pmc_boot0, is_ada, support_tier, model_name)
SUPPORT_MATRIX: dict[int, tuple[str, int, bool, str, str]] = {
    # Hardware-tested profiles
    0x2684: ("AD102", 0x192000A1, True, "hardware_tested", "GeForce RTX 4090"),
    0x2782: ("AD104", 0x194000A1, True, "hardware_tested", "GeForce RTX 4070 Ti"),
    0x2204: ("GA102", 0x172000A1, False, "hardware_tested", "GeForce RTX 3090"),
    0x2206: ("GA102", 0x172000A1, False, "hardware_tested", "GeForce RTX 3080"),
    # Experimental / simulated desktop Ada Lovelace (AD102 / AD103 / AD104 / AD106 / AD107) SKUs
    0x2685: ("AD102", 0x192000A1, True, "experimental_simulated", "GeForce RTX 4090 D"),
    0x2689: ("AD102", 0x192000A1, True, "experimental_simulated", "GeForce RTX 4070 Ti SUPER (AD102)"),
    0x2702: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4080 SUPER"),
    0x2703: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4080 (AD103-301)"),
    0x2704: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4080"),
    0x2705: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4070 Ti SUPER"),
    0x2709: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4070 (AD103)"),
    0x2783: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4070 SUPER"),
    0x2786: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4070"),
    0x2788: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4060 Ti (AD104-150)"),
    0x27B0: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4060 Ti (AD104)"),
    0x27B2: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4070 (AD104-251)"),
    0x2803: ("AD106", 0x196000A1, True, "experimental_simulated", "GeForce RTX 4060 Ti 8GB"),
    0x2805: ("AD106", 0x196000A1, True, "experimental_simulated", "GeForce RTX 4060 Ti 16GB"),
    0x2808: ("AD106", 0x196000A1, True, "experimental_simulated", "GeForce RTX 4060 (AD106)"),
    0x2882: ("AD107", 0x197000A1, True, "experimental_simulated", "GeForce RTX 4060"),
    # Experimental / simulated desktop Ampere GA102 SKUs (including 0x2205 RTX 3080 Ti 20GB GA102-250)
    0x2200: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3090 Engineering / OEM (GA102)"),
    0x2203: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3090 Ti"),
    0x2205: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3080 Ti 20GB (GA102-250)"),
    0x2207: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3070 Ti (GA102)"),
    0x2208: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3080 Ti"),
    0x220A: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3080 12GB"),
    0x220D: ("GA102", 0x172000A1, False, "experimental_simulated", "NVIDIA CMP 90HX"),
    0x2216: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3080 LHR"),
    0x222B: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3080 OEM (GA102)"),
    0x222F: ("GA102", 0x172000A1, False, "experimental_simulated", "GeForce RTX 3080 (GA102-222F)"),
    # Experimental / simulated desktop Ampere GA103 SKUs
    0x2414: ("GA103", 0x173000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti (GA103)"),
    # Experimental / simulated desktop Ampere GA104 SKUs
    0x2480: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 Engineering / OEM (GA104)"),
    0x2482: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 Ti"),
    0x2483: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 (GA104-2483)"),
    0x2484: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070"),
    0x2486: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti"),
    0x2487: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 (GA104)"),
    0x2488: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 LHR"),
    0x2489: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti LHR"),
    0x248A: ("GA104", 0x174000A1, False, "experimental_simulated", "NVIDIA CMP 70HX"),
    0x248C: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 Ti (GA104-248C)"),
    0x248D: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 (GA104-248D)"),
    0x248E: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti (GA104-248E)"),
    0x249C: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 OEM (GA104-249C)"),
    0x249D: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 OEM (GA104-249D)"),
    0x249F: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 OEM (GA104-249F)"),
    0x24A0: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 OEM (GA104-24A0)"),
    0x24A4: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 OEM (GA104-24A4)"),
    0x24AC: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24AC)"),
    0x24AD: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24AD)"),
    0x24AF: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24AF)"),
    0x24BF: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 OEM (GA104-24BF)"),
    0x24C0: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3070 Ti (GA104-24C0)"),
    0x24C7: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti GDDR6X (0x24C7)"),
    0x24C8: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti GDDR6X (0x24C8)"),
    0x24C9: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti GDDR6X"),
    0x24DC: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24DC)"),
    0x24DD: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24DD)"),
    0x24DF: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24DF)"),
    0x24E0: ("GA104", 0x174000A1, False, "experimental_simulated", "GeForce RTX 3060 Ti OEM (GA104-24E0)"),
    # Experimental / simulated desktop Ampere GA106 SKUs
    0x2501: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 (GA106-2501)"),
    0x2503: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060"),
    0x2504: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 LHR"),
    0x2505: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 (GA106-2505)"),
    0x2507: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3050 8GB"),
    0x2508: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3050 OEM"),
    0x2509: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3050 (GA106-2509)"),
    0x252F: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 OEM (GA106-252F)"),
    0x2544: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 LHR (GA106-2544)"),
    # Experimental / simulated desktop Ampere GA107 SKUs
    0x2582: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 8GB (GA107)"),
    0x2583: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 (GA107-2583)"),
    0x2584: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 6GB"),
    # Experimental / simulated desktop Turing (RTX 20-series / CMP) SKUs
    0x1E02: ("TU102", 0x162000A1, False, "experimental_simulated", "NVIDIA TITAN RTX"),
    0x1E03: ("TU102", 0x162000A1, False, "experimental_simulated", "GeForce RTX 2080 Ti (0x1E03)"),
    0x1E04: ("TU102", 0x162000A1, False, "experimental_simulated", "GeForce RTX 2080 Ti"),
    0x1E07: ("TU102", 0x162000A1, False, "experimental_simulated", "GeForce RTX 2080 Ti Rev. A"),
    0x1E09: ("TU102", 0x162000A1, False, "experimental_simulated", "NVIDIA CMP 50HX"),
    0x1E2D: ("TU102", 0x162000A1, False, "experimental_simulated", "GeForce RTX 2080 Ti OEM (0x1E2D)"),
    0x1E2E: ("TU102", 0x162000A1, False, "experimental_simulated", "GeForce RTX 2080 Ti OEM (0x1E2E)"),
    0x1E81: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080 SUPER"),
    0x1E82: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080"),
    0x1E84: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2070 SUPER"),
    0x1E87: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080 Rev. A"),
    0x1E89: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2060 KO (TU104)"),
    0x1EC2: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2070 SUPER (0x1EC2)"),
    0x1EC7: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2070 SUPER (0x1EC7)"),
    0x1F02: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2070"),
    0x1F03: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 12GB"),
    0x1F06: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 SUPER"),
    0x1F07: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2070 Rev. A"),
    0x1F08: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 6GB"),
    0x1F0A: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 (0x1F0A)"),
    0x1F0B: ("TU106", 0x166000A1, False, "experimental_simulated", "NVIDIA CMP 40HX"),
    0x1F42: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 SUPER (0x1F42)"),
    0x1F47: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 SUPER (TU106)"),
    # Laptop / Mobile Ada Lovelace (AD103M / AD104M / AD106M / AD107M) SKUs
    0x2717: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4090 Laptop GPU"),
    0x2757: ("AD103", 0x193000A1, True, "experimental_simulated", "GeForce RTX 4090 Laptop GPU (0x2757)"),
    0x27A0: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4080 Laptop GPU"),
    0x27E0: ("AD104", 0x194000A1, True, "experimental_simulated", "GeForce RTX 4080 Laptop GPU (0x27E0)"),
    0x2820: ("AD106", 0x196000A1, True, "experimental_simulated", "GeForce RTX 4070 Laptop GPU"),
    0x2860: ("AD106", 0x196000A1, True, "experimental_simulated", "GeForce RTX 4070 Laptop GPU (0x2860)"),
    0x28A0: ("AD107", 0x197000A1, True, "experimental_simulated", "GeForce RTX 4060 Laptop GPU"),
    0x28A1: ("AD107", 0x197000A1, True, "experimental_simulated", "GeForce RTX 4050 Laptop GPU"),
    0x28E0: ("AD107", 0x197000A1, True, "experimental_simulated", "GeForce RTX 4060 Laptop GPU (0x28E0)"),
    0x28E1: ("AD107", 0x197000A1, True, "experimental_simulated", "GeForce RTX 4050 Laptop GPU (0x28E1)"),
    # Laptop / Mobile Ampere (GA103M / GA106M / GA107M) SKUs
    0x2420: ("GA103", 0x173000A1, False, "experimental_simulated", "GeForce RTX 3080 Ti Laptop GPU"),
    0x2460: ("GA103", 0x173000A1, False, "experimental_simulated", "GeForce RTX 3080 Ti Laptop GPU (0x2460)"),
    0x2520: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 Laptop GPU"),
    0x2523: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3050 Ti Laptop GPU (GA106M)"),
    0x2560: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3060 Laptop GPU (0x2560)"),
    0x2563: ("GA106", 0x176000A1, False, "experimental_simulated", "GeForce RTX 3050 Ti Laptop GPU (0x2563)"),
    0x25A0: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Ti Laptop GPU"),
    0x25A2: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Laptop GPU"),
    0x25A5: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Laptop GPU (0x25A5)"),
    0x25A6: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Mobile (0x25A6)"),
    0x25A9: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 2050 Laptop GPU (GA107M)"),
    0x25AB: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Ti Mobile (0x25AB)"),
    0x25AC: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Mobile (0x25AC)"),
    0x25AD: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 2050 Mobile (0x25AD)"),
    0x25E0: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Ti Laptop GPU (0x25E0)"),
    0x25E2: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Laptop GPU (0x25E2)"),
    0x25E5: ("GA107", 0x177000A1, False, "experimental_simulated", "GeForce RTX 3050 Mobile (0x25E5)"),
    # Laptop / Mobile Turing (TU104M / TU106M) SKUs
    0x1E90: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080 Mobile"),
    0x1E91: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2070 SUPER Mobile"),
    0x1E93: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080 SUPER Mobile"),
    0x1EAB: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2070 SUPER Max-Q"),
    0x1ED0: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080 Mobile (0x1ED0)"),
    0x1ED1: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2070 SUPER Mobile (0x1ED1)"),
    0x1ED3: ("TU104", 0x164000A1, False, "experimental_simulated", "GeForce RTX 2080 SUPER Mobile (0x1ED3)"),
    0x1F10: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2070 Mobile"),
    0x1F11: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 Mobile"),
    0x1F12: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 Max-Q"),
    0x1F14: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2070 Mobile Refresh"),
    0x1F15: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 Mobile Refresh"),
    0x1F2E: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 Mobile (0x1F2E)"),
    0x1F50: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2070 Mobile (0x1F50)"),
    0x1F51: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 Mobile (0x1F51)"),
    0x1F54: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2070 Mobile (0x1F54)"),
    0x1F55: ("TU106", 0x166000A1, False, "experimental_simulated", "GeForce RTX 2060 Mobile (0x1F55)"),
}

MOBILE_PCI_IDS: set[int] = {
    0x2717, 0x2757, 0x27A0, 0x27E0, 0x2820, 0x2860, 0x28A0, 0x28A1, 0x28E0, 0x28E1,
    0x2420, 0x2460, 0x249C, 0x249D, 0x24A0, 0x24DC, 0x24DD, 0x24E0,
    0x2520, 0x2523, 0x2560, 0x2563, 0x2583,
    0x25A0, 0x25A2, 0x25A5, 0x25A6, 0x25A9, 0x25AB, 0x25AC, 0x25AD, 0x25E0, 0x25E2, 0x25E5,
    0x1E90, 0x1E91, 0x1E93, 0x1EAB, 0x1ED0, 0x1ED1, 0x1ED3,
    0x1F10, 0x1F11, 0x1F12, 0x1F14, 0x1F15, 0x1F2E, 0x1F50, 0x1F51, 0x1F54, 0x1F55,
}


def _enrich_generic_gpu_name(raw_name: str, dev16: int) -> str:
    """If NVML/nvidia-smi returns a generic placeholder like 'NVIDIA Graphics Device', append the model from SUPPORT_MATRIX."""
    clean = (raw_name or "").strip()
    if dev16 in SUPPORT_MATRIX:
        model_hint = SUPPORT_MATRIX[dev16][4]
        if not clean or clean.upper() in ("NVIDIA GRAPHICS DEVICE", "NVIDIA GPU", "VGA COMPATIBLE CONTROLLER", "3D CONTROLLER"):
            return f"{clean or 'NVIDIA GPU'} [{model_hint}]"
    return clean or "NVIDIA GPU"


def classify_pci_device(device_id_16: int, gpu_name: str = "", sm_version: str = "") -> dict[str, Any]:
    """Classify a 16-bit NVIDIA PCI Device ID against the explicit SUPPORT_MATRIX (desktop & laptop/mobile)."""
    name_up = (gpu_name or "").upper()
    is_mobile_hint = any(tok in name_up for tok in ("LAPTOP", "MOBILE", "MAX-Q"))
    if device_id_16 in SUPPORT_MATRIX:
        die, chip_id, is_ada, tier, model = SUPPORT_MATRIX[device_id_16]
        is_turing = die.startswith("TU10")
        is_mobile = bool(device_id_16 in MOBILE_PCI_IDS or is_mobile_hint or any(tok in model.upper() for tok in ("LAPTOP", "MOBILE", "MAX-Q")))
        expected_sm = "sm_75" if is_turing else ("sm_89" if is_ada else "sm_86")
        if sm_version and sm_version != expected_sm:
            return {
                "supported": False,
                "support_tier": "unsupported",
                "die_name": "UNSUPPORTED",
                "chip_id": 0,
                "is_ada": False,
                "is_turing": False,
                "is_mobile": is_mobile,
                "reason": f"Compute capability {sm_version} conflicts with PCI ID 0x{device_id_16:04x} (expected {expected_sm})",
            }
        return {
            "supported": True,
            "support_tier": tier,
            "die_name": die,
            "chip_id": chip_id,
            "is_ada": is_ada,
            "is_turing": is_turing,
            "is_mobile": is_mobile,
            "model_hint": model,
            "reason": "OK",
        }
    return {
        "supported": False,
        "support_tier": "unsupported",
        "die_name": "UNSUPPORTED",
        "chip_id": 0,
        "is_ada": False,
        "is_turing": False,
        "is_mobile": is_mobile_hint,
        "reason": f"PCI Device ID 0x{device_id_16:04x} ({gpu_name or 'unknown'}) is not in SUPPORT_MATRIX",
    }


def infer_die_and_chip(device_id_16: int, gpu_name: str = "", sm_version: str = "") -> tuple[str, int, bool]:
    res = classify_pci_device(device_id_16, gpu_name, sm_version)
    return res["die_name"], res["chip_id"], res["is_ada"]


ASSET_SPECS_ADA = {
    "booter_load_ad102.bin": (57672, "6ee05b20e1dc244c08c052f36ef28469b8d09f4955d1fe33e48a179e11a7fd49"),
    "v67-ad102-610.43.03-four-plm.bin": (64000, "44c36b2d6b3424e53e18f3e55db85c833655de071ce66ce42749588a4a7dc8cb"),
    "gsp_ga10x.bin": (84277400, "572373620a37418f24dc16b5031c39338778c3257e48e8408de9a57291b24f3a"),
    "gsp_boot_ad102.bin": (36864, "45d6335a8185d6ff13e8d1484cea73f68d3d13aa1c19dc080ed1c3482dd5bac0"),
    "gsp_boot_desc_ad102.bin": (84, "83f8f3f1f5f9496e0ea8fc7103c2beb64d0b6de2f5ffe725f13514de5a95fa42"),
}

ASSET_SPECS_GA = {
    "booter_load_ga102.bin": (61256, "056cbc064a888f80717726c54d7f64fcd68044d123870c95a74f37f4975dcaa4"),
    "v67-ga102-610.43.03.bin": (64000, "2a0aa1f86d0b6afff5214d641d87d46dc98ef06ed908ff05d0ddbad5ffb7e197"),
    "gsp_ga10x.bin": (84277400, "572373620a37418f24dc16b5031c39338778c3257e48e8408de9a57291b24f3a"),
    "gsp_boot_ga102.bin": (24576, "3df651acb174fd5f5561a1996965b192f50c5d763168446ed0d4ead19d895768"),
    "gsp_boot_desc_ga102.bin": (84, "cc5a3fc1f4c47f2fe107b1b68f0176d8a448e6dec84b575e5560ccef5262bf15"),
}

ASSET_SPECS_TU = {
    "booter_load_tu102.bin": (59224, "51507de61777cf46f3703a084cdfa896c21f6bc0c8af8f245bd09b2e9c49bf54"),
    "v67-tu102-610.43.03.bin": (64000, "b0ec90294d1de3c67e024631c0a11000f281470d76eed806fc24c66b7fd1ef41"),
    "gsp_tu10x.bin": (29352832, "73065619db9ec921d19fc4e519dd04d91a9199b525eaca9b257b89fb8c5ec52c"),
    "gsp_boot_tu102.bin": (4096, "8765694cd38beaa4e2b8b1b83a31fb7aee6cb9d8b7c6bc7a86e6d931a3a056c2"),
    "gsp_boot_desc_tu102.bin": (76, "9e7cca2cfdc5ce601b0adba39967850046108df6c2d23fff95578ca3f0ccbe01"),
}

SOURCE_C_FILES = {
    "g_bindata_kgspGetBinArchiveBooterLoadUcode_AD102.c": (
        "0504f640bc36d03c3b617b1d80cf6eee1c8022cdfffb52ed22405aaa316a1460",
        "https://raw.githubusercontent.com/NVIDIA/open-gpu-kernel-modules/452cec62d827034798072827d3866d1881662b77/src/nvidia/generated/g_bindata_kgspGetBinArchiveBooterLoadUcode_AD102.c",
    ),
    "g_bindata_kgspGetBinArchiveGspRmBoot_AD102.c": (
        "da110719ed6b680f26f3f7158f6731d1ff20fa859857238e23ac4935bd4cd91c",
        "https://raw.githubusercontent.com/NVIDIA/open-gpu-kernel-modules/452cec62d827034798072827d3866d1881662b77/src/nvidia/generated/g_bindata_kgspGetBinArchiveGspRmBoot_AD102.c",
    ),
    "g_bindata_kgspGetBinArchiveBooterLoadUcode_GA102.c": (
        "04cd3db7f670adc4efd79d2e76217bb809fffddfbd6f1af884cde2af26dd39af",
        "https://raw.githubusercontent.com/NVIDIA/open-gpu-kernel-modules/452cec62d827034798072827d3866d1881662b77/src/nvidia/generated/g_bindata_kgspGetBinArchiveBooterLoadUcode_GA102.c",
    ),
    "g_bindata_kgspGetBinArchiveGspRmBoot_GA102.c": (
        "35e5aa9075ad3898b6022ffd5820c953d809caa7dabd530cfc1a83dc2a67c5bd",
        "https://raw.githubusercontent.com/NVIDIA/open-gpu-kernel-modules/452cec62d827034798072827d3866d1881662b77/src/nvidia/generated/g_bindata_kgspGetBinArchiveGspRmBoot_GA102.c",
    ),
    "g_bindata_kgspGetBinArchiveBooterLoadUcode_TU102.c": (
        "e495483adf66798502667da137c4a24c55f471b86f3183020e3169ff88ad6c89",
        "https://raw.githubusercontent.com/NVIDIA/open-gpu-kernel-modules/452cec62d827034798072827d3866d1881662b77/src/nvidia/generated/g_bindata_kgspGetBinArchiveBooterLoadUcode_TU102.c",
    ),
    "g_bindata_kgspGetBinArchiveGspRmBoot_TU102.c": (
        "19628e0b148a5437b351ce9ecd4a04405ec4eb66521e1c318ca6ef5d1a0c2efe",
        "https://raw.githubusercontent.com/NVIDIA/open-gpu-kernel-modules/452cec62d827034798072827d3866d1881662b77/src/nvidia/generated/g_bindata_kgspGetBinArchiveGspRmBoot_TU102.c",
    ),
}

SOURCE_TARBALL_URL = "https://download.nvidia.com/XFree86/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-610.43.03.tar.xz"
SOURCE_TARBALL_SHA256 = "7e118923c7a23edc36114d63273a46e3e04e9af98695a42203e7ac2dfe9fc1dc"
PACKAGE_URL = "https://archive.cachyos.org/archive/cachyos-v3/nvidia-utils-610.43.03-1-x86_64_v3.pkg.tar.zst"
PACKAGE_SHA256 = "e17e7c92eeffa178b0fe1f40eb17a47095f8fc3ce4a77bf115cf5bd5a4df86e9"

GA102_PATCHED_WORDS = {
    0x1100: 0x00000007,
    0xF948: 0xFFFFFFFF,
    0xF950: 0x00000D44,
    0xF960: 0x00823804,
    0xF968: 0x00001FCE,
    0xF974: 0x00000000,
    0xF97C: 0x00001101,
    0xF980: 0x000084C8,
    0xF984: 0x00008E18,
    0xF98C: 0x000084C8,
    0xF990: 0x00000000,
    0xF998: 0x00001FCE,
    0xF9A4: 0x0000FFBC,
    0xF9AC: 0x00005789,
    0xF9BC: 0x00000D44,
    0xF9CC: 0x00000003,
    0xF9D4: 0x00001FCE,
    0xF9E8: 0x00000D52,
    0xF9EC: 0x000081EE,
}

AD102_PATCHED_WORDS = {
    0x1100: 0x00000007,
    0xF948: 0xFFFFF0FF,
    0xF950: 0x000021B2,
    0xF960: 0x001FA7CC,
    0xF968: 0x000033FC,
    0xF974: 0xFFFFFFFF,
    0xF97C: 0x0000256F,
    0xF980: 0x00007A02,
    0xF984: 0x009A0148,
    0xF98C: 0x000033FC,
    0xF998: 0xFFFFFFFF,
    0xF9A0: 0x0000256F,
    0xF9A4: 0x00007A02,
    0xF9A8: 0x001FA7C4,
    0xF9B0: 0x000033FC,
    0xF9BC: 0xFFFFFFFF,
    0xF9C4: 0x0000256F,
    0xF9C8: 0x00007A02,
    0xF9CC: 0x00823804,
    0xF9D4: 0x000033FC,
    0xF9E0: 0x67B00001,
    0xF9E8: 0x0000256F,
    0xF9EC: 0x00007A02,
    0xF9F8: 0x000031B5,
    0xF9FC: 0x0000771E,
}


TU102_PATCHED_WORDS: dict[int, int] = {
    0x1100: 0x00000007,
    0xF938: 0x00006140,
    0xF940: 0xFFFFFFFF,
    0xF944: 0x00409650,
    0xF94C: 0x000010B9,
    0xF950: 0x00006140,
    0xF958: 0x00000000,
    0xF95C: 0x001FA828,
    0xF964: 0x000010B9,
    0xF968: 0x00006140,
    0xF974: 0x00000000,
    0xF97C: 0x00000CBD,
    0xF980: 0x00000001,
    0xF984: 0x00000000,
    0xF988: 0x00008E18,
    0xF98C: 0x00000000,
    0xF994: 0x00000C95,
    0xF998: 0x00006140,
    0xF99C: 0x00000000,
    0xF9A0: 0x00000000,
    0xF9A4: 0x00000001,
    0xF9AC: 0x00001F89,
    0xF9B0: 0x00006140,
    0xF9B4: 0x00006140,
    0xF9B8: 0x0000FFFF,
    0xF9C0: 0x00001F89,
    0xF9C4: 0x00006140,
    0xF9C8: 0x00006140,
    0xF9CC: 0x00000000,
    0xF9D4: 0x00000E85,
    0xF9D8: 0x00001F89,
    0xF9DC: 0x00006140,
    0xF9E0: 0x00006140,
    0xF9E4: 0x00000000,
    0xF9EC: 0x00007EA4,
    0xF9F8: 0x00000000,
}


def build_v67_payload(is_ada: bool = True, arch: str | None = None) -> bytes:
    if arch == "tu102" or (isinstance(is_ada, str) and is_ada.lower() == "tu102"):
        word = (0x000004A7).to_bytes(4, "little")
        payload = bytearray(word * (0xFA00 // 4))
        for offset, value in TU102_PATCHED_WORDS.items():
            payload[offset : offset + 4] = value.to_bytes(4, "little")
        return bytes(payload)
    word = (0x0000019C).to_bytes(4, "little")
    payload = bytearray(word * (0xFA00 // 4))
    table = AD102_PATCHED_WORDS if is_ada else GA102_PATCHED_WORDS
    for offset, value in table.items():
        payload[offset : offset + 4] = value.to_bytes(4, "little")
    return bytes(payload)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def find_llvm_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    candidates = [
        Path(r"C:\Program Files\LLVM\bin") / f"{name}.exe",
        Path(r"C:\Program Files (x86)\LLVM\bin") / f"{name}.exe",
        Path(r"C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Tools\Llvm\x64\bin") / f"{name}.exe",
        Path(r"C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Tools\Llvm\x64\bin") / f"{name}.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def check_zst_support() -> tuple[bool, str]:
    try:
        import zstandard as zstd  # type: ignore
        dctx = zstd.ZstdDecompressor()
        cctx = zstd.ZstdCompressor()
        if dctx.decompress(cctx.compress(b"gpu-unlock-zst-probe")) == b"gpu-unlock-zst-probe":
            return True, "python-zstandard"
    except Exception:
        pass
    zstd_exe = shutil.which("zstd.exe") or shutil.which("zstd")
    tar_exe = shutil.which("tar.exe") or shutil.which("tar")
    if tar_exe and zstd_exe:
        return True, f"tar + {Path(zstd_exe).name}"
    if tar_exe:
        try:
            res = subprocess.run(
                [tar_exe, "--help"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if "--zstd" in (res.stdout + res.stderr):
                return True, f"system tar ({Path(tar_exe).name})"
        except Exception:
            pass
    return False, "missing"


def guid_string_to_packed_bytes(guid_str: str) -> bytes:
    clean = guid_str.strip().strip("{}").replace("-", "")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", clean):
        raise ValueError(f"Invalid GUID string: {guid_str}")
    d1 = int(clean[0:8], 16)
    d2 = int(clean[8:12], 16)
    d3 = int(clean[12:16], 16)
    d4 = [int(clean[16 + 2 * i : 18 + 2 * i], 16) for i in range(8)]
    return struct.pack("<IHH8B", d1, d2, d3, *d4)


def verify_compiled_efi_profile(efi_bytes: bytes, validated: dict[str, Any]) -> None:
    """Verify that the compiled BOOTX64.EFI binary actually embeds the target board ID,
    subsystem ID, chip ID, and Windows ESP GUID (preventing any header-shadowing regression)."""
    board_le = struct.pack("<I", validated['board_id'])
    if board_le not in efi_bytes:
        raise RuntimeError(
            f"Compiled BOOTX64.EFI does not contain target GU_BOARD_ID 0x{validated['board_id']:08x}!"
        )
    if validated['subsys_id'] != 0:
        subsys_le = struct.pack("<I", validated['subsys_id'])
        if subsys_le not in efi_bytes:
            raise RuntimeError(
                f"Compiled BOOTX64.EFI does not contain target GU_BOARD_SUBSYSTEM 0x{validated['subsys_id']:08x}!"
            )
    subsys_alt = int(validated.get('subsys_alt_id', validated['subsys_id']) or 0)
    if subsys_alt not in (0, validated['subsys_id']):
        alt_le = struct.pack("<I", subsys_alt)
        if alt_le not in efi_bytes:
            raise RuntimeError(
                f"Compiled BOOTX64.EFI does not contain target GU_BOARD_SUBSYSTEM_ALT 0x{subsys_alt:08x}!"
            )
    if validated.get("esp_guid") and validated["esp_guid"] != "AUTO":
        esp_bytes = guid_string_to_packed_bytes(validated["esp_guid"])
        if esp_bytes not in efi_bytes:
            raise RuntimeError(
                f"Compiled BOOTX64.EFI does not contain target KOH_WINDOWS_ESP_GUID {validated['esp_guid']}!"
            )
    if validated.get("payload_esp_guid") and validated["payload_esp_guid"] != "AUTO":
        pay_bytes = guid_string_to_packed_bytes(validated["payload_esp_guid"])
        if pay_bytes not in efi_bytes:
            raise RuntimeError(
                f"Compiled BOOTX64.EFI does not contain target KOH_PAYLOAD_ESP_GUID {validated['payload_esp_guid']}!"
            )
    if validated['subsys_id'] != 0xF2941569 and subsys_alt != 0xF2941569:
        if struct.pack("<I", 0xF2941569) in efi_bytes:
            raise RuntimeError(
                "Compiled BOOTX64.EFI still contains default template subsystem 0xf2941569!"
            )


def guid_string_to_c_macro(guid_str: str) -> str:
    if not isinstance(guid_str, str):
        raise ValueError("GUID must be a string")
    clean = guid_str.strip().strip("{}").replace("-", "")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", clean):
        raise ValueError(f"Invalid GUID string: {guid_str}")
    if int(clean, 16) == 0:
        raise ValueError("Refusing all-zero inert GUID")
    d1 = int(clean[0:8], 16)
    d2 = int(clean[8:12], 16)
    d3 = int(clean[12:16], 16)
    d4 = [int(clean[16 + 2 * i : 18 + 2 * i], 16) for i in range(8)]
    d4_str = ",".join(f"0x{b:02x}" for b in d4)
    return f"0x{d1:08x}U,0x{d2:04x}U,0x{d3:04x}U,{{{d4_str}}}"


def _parse_hex_int(val: Any, field_name: str, min_val: int, max_val: int) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        parsed = val
    elif isinstance(val, str):
        s = val.strip().rstrip("uUlL")
        if not re.fullmatch(r"(0[xX][0-9a-fA-F]+|\d+)", s):
            raise ValueError(f"Invalid numeric literal for {field_name}: {val!r}")
        parsed = int(s, 0)
    else:
        raise ValueError(f"Invalid type for {field_name}: {type(val).__name__}")
    if not (min_val <= parsed <= max_val):
        raise ValueError(f"Field {field_name}={parsed:#x} out of range [{min_val:#x}..{max_val:#x}]")
    return parsed


def validate_target_profile(config: dict[str, Any]) -> dict[str, Any]:
    """Strictly validate every field of a target hardware profile before generating C headers (H-01, F19)."""
    if not isinstance(config, dict):
        raise ValueError("Profile config must be a dictionary")

    board_id = _parse_hex_int(config.get("board_id_hex", ""), "board_id_hex", 0x000110DE, 0xFFFF10DE)
    if (board_id & 0xFFFF) != 0x10DE:
        raise ValueError(f"board_id_hex must have NVIDIA vendor ID 0x10de (got {board_id:#010x})")
    dev16 = (board_id >> 16) & 0xFFFF
    support = classify_pci_device(dev16, str(config.get("gpu_name", "")))
    if not support["supported"]:
        raise ValueError(support["reason"])

    subsys_id = _parse_hex_int(config.get("subsystem_id_hex", ""), "subsystem_id_hex", 1, 0xFFFFFFFF)
    raw_subsys_alt = str(config.get("subsystem_alt_hex", "") or "").strip()
    subsys_alt_id = _parse_hex_int(raw_subsys_alt, "subsystem_alt_hex", 1, 0xFFFFFFFF) if raw_subsys_alt else subsys_id
    chip_id = _parse_hex_int(config.get("chip_id_hex", ""), "chip_id_hex", 0x160000A1, 0xFFFFFFFF)
    die_name = str(config.get("die_name", "")).strip()
    if die_name not in CHIP_BY_PMC:
        raise ValueError(f"Unsupported die_name: {die_name!r}")

    # Require die_name and 9-bit ARCHITECTURE:IMPLEMENTATION (bits 28:20) + revision (bits 7:0) to match SUPPORT_MATRIX
    if die_name != support["die_name"]:
        raise ValueError(
            f"Die mismatch for PCI Device ID 0x{dev16:04x}: expected {support['die_name']}, got {die_name}"
        )
    if ((chip_id ^ support["chip_id"]) & 0x1FF000FF) != 0:
        raise ValueError(
            f"Chip ID mismatch for {die_name} (PCI 0x{dev16:04x}): expected {support['chip_id']:#010x}, got {chip_id:#010x}"
        )
    is_ada = support["is_ada"]
    is_turing = support.get("is_turing", False)

    seg = _parse_hex_int(config.get("segment_hex", 0), "segment_hex", 0, 0xFFFF)
    bus = _parse_hex_int(config.get("bus_hex", ""), "bus_hex", 0, 0xFF)
    dev = _parse_hex_int(config.get("device_hex", 0), "device_hex", 0, 0x1F)
    func = _parse_hex_int(config.get("function_hex", 0), "function_hex", 0, 0x7)

    vram_min = _parse_hex_int(config.get("vram_min_hex", ""), "vram_min_hex", 0x400, 0x40000)
    vram_max = _parse_hex_int(config.get("vram_max_hex", ""), "vram_max_hex", vram_min, 0x40000)
    if vram_max - vram_min > 0x1000:
        raise ValueError(f"VRAM range [{vram_min:#x}..{vram_max:#x}] is wider than 4096 MiB")

    esp_guid_raw = str(config.get("esp_guid", "") or "").strip()
    if not esp_guid_raw and sys.platform.startswith("win"):
        try:
            win_esps = _detect_windows_esp_win32()
            boot_esps = [e for e in win_esps if e.get("OnBootDisk") and e.get("Guid")]
            chosen_esp = boot_esps[0] if len(boot_esps) == 1 else (win_esps[0] if len(win_esps) == 1 else (boot_esps[0] if boot_esps else None))
            if chosen_esp and chosen_esp.get("Guid"):
                esp_guid_raw = str(chosen_esp["Guid"]).strip()
        except Exception:
            pass

    payload_guid_raw = str(config.get("payload_esp_guid", "") or "").strip()
    if not esp_guid_raw or esp_guid_raw.upper() == "AUTO":
        esp_guid = "AUTO"
        esp_macro = "0x00000000U,0x0000U,0x0000U,{0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00}"
        esp_part = 0
        if payload_guid_raw and payload_guid_raw.upper() != "AUTO":
            payload_esp_guid = payload_guid_raw
            payload_macro = guid_string_to_c_macro(payload_esp_guid)
        else:
            payload_esp_guid = "AUTO"
            payload_macro = "0x00000001U,0x0000U,0x0000U,{0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00}"
    else:
        esp_guid = esp_guid_raw
        esp_macro = guid_string_to_c_macro(esp_guid)
        esp_part = _parse_hex_int(config.get("esp_part_num", 0), "esp_part_num", 0, 128)
        if payload_guid_raw and payload_guid_raw.upper() != "AUTO":
            payload_esp_guid = payload_guid_raw
            payload_macro = guid_string_to_c_macro(payload_esp_guid)
        else:
            payload_esp_guid = "AUTO"
            clean_guid = esp_guid.strip("{}").replace("-", "")
            first_dword = int(clean_guid[0:8], 16) ^ 1
            payload_macro = guid_string_to_c_macro(
                f"{{{first_dword:08x}-{clean_guid[8:12]}-{clean_guid[12:16]}-{clean_guid[16:20]}-{clean_guid[20:32]}}}"
            )

    prom_sha = str(config.get("prom_sha256", "AUTO") or "AUTO").strip()
    rom_sha = str(config.get("rom_sha256", "AUTO") or "AUTO").strip()
    for label, val in (("prom_sha256", prom_sha), ("rom_sha256", rom_sha)):
        if not re.fullmatch(r"(AUTO|[0-9a-fA-F]{64})", val):
            raise ValueError(f"Invalid {label}: must be 'AUTO' or 64-char hex SHA-256")

    internal_disk_mode = 1 if bool(config.get("internal_disk_mode", False)) else 0
    default_confirm_ms = 5000 if internal_disk_mode else 30000
    raw_confirm = config.get("autoconfirm_ms")
    autoconfirm_ms = _parse_hex_int(raw_confirm, "autoconfirm_ms", 1000, 60000) if raw_confirm is not None else default_confirm_ms
    unattended = 1 if bool(config.get("unattended_autofire", True)) else 0

    return {
        "gpu_name": str(config.get("gpu_name") or support["model_hint"]),
        "die_name": die_name,
        "is_ada": is_ada,
        "is_turing": is_turing,
        "is_mobile": bool(support.get("is_mobile", False)),
        "support_tier": support["support_tier"],
        "board_id": board_id,
        "subsys_id": subsys_id,
        "subsys_alt_id": subsys_alt_id,
        "chip_id": chip_id,
        "seg": seg,
        "bus": bus,
        "dev": dev,
        "func": func,
        "vram_min": vram_min,
        "vram_max": vram_max,
        "esp_guid": esp_guid,
        "esp_macro": esp_macro,
        "esp_part": esp_part,
        "payload_esp_guid": payload_esp_guid,
        "payload_macro": payload_macro,
        "prom_sha": prom_sha if prom_sha == "AUTO" else prom_sha.lower(),
        "rom_sha": rom_sha if rom_sha == "AUTO" else rom_sha.lower(),
        "unattended": unattended,
        "internal_disk_mode": internal_disk_mode,
        "autoconfirm_ms": autoconfirm_ms,
    }


def _load_nvml_library() -> ctypes.CDLL | None:
    search_paths = [
        r"C:\Windows\System32\nvml.dll",
        r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll",
        "nvml.dll",
        "libnvidia-ml.so.1",
        "libnvidia-ml.so",
        "/usr/lib/x86_64-linux-gnu/libnvidia-ml.so.1",
        "/usr/lib/x86_64-linux-gnu/nvidia/current/libnvidia-ml.so.1",
        "/usr/lib64/libnvidia-ml.so.1",
        "/usr/lib/libnvidia-ml.so.1",
        "/lib/x86_64-linux-gnu/libnvidia-ml.so.1",
        "/lib64/libnvidia-ml.so.1",
    ]
    if sys.platform.startswith("win"):
        driver_store = glob.glob(r"C:\Windows\System32\DriverStore\FileRepository\nv*\nvml.dll")
        search_paths.extend(driver_store)
    for lib_name in search_paths:
        try:
            return ctypes.CDLL(lib_name)
        except OSError:
            continue
    return None


def _query_cuda_sm_info() -> dict[tuple[int, int, int], dict[str, Any]]:
    """Query CUDA Driver API (nvcuda.dll) for exact silicon Compute Capability keyed by (domain, bus, device)."""
    by_loc: dict[tuple[int, int, int], dict[str, Any]] = {}
    for name in (
        r"C:\Windows\System32\nvcuda.dll",
        "nvcuda.dll",
        "libcuda.so.1",
        "libcuda.so",
        "/usr/lib/x86_64-linux-gnu/libcuda.so.1",
        "/usr/lib/x86_64-linux-gnu/nvidia/current/libcuda.so.1",
        "/usr/lib64/libcuda.so.1",
        "/usr/lib/libcuda.so.1",
        "/lib/x86_64-linux-gnu/libcuda.so.1",
        "/lib64/libcuda.so.1",
    ):
        try:
            cuda = ctypes.CDLL(name)
            break
        except OSError:
            cuda = None
    if cuda is None:
        return by_loc
    try:
        if cuda.cuInit(0) != 0:
            return by_loc
        cnt = ctypes.c_int(0)
        if cuda.cuDeviceGetCount(ctypes.byref(cnt)) != 0:
            return by_loc
        for idx in range(cnt.value):
            dev = ctypes.c_int(0)
            if cuda.cuDeviceGet(ctypes.byref(dev), idx) != 0:
                continue

            def _attr(aid: int) -> tuple[bool, int]:
                v = ctypes.c_int(0)
                rc = cuda.cuDeviceGetAttribute(ctypes.byref(v), aid, dev)
                return (rc == 0), v.value

            ok_bus, bus_id = _attr(33)       # CU_DEVICE_ATTRIBUTE_PCI_BUS_ID
            ok_dev, pci_dev = _attr(34)      # CU_DEVICE_ATTRIBUTE_PCI_DEVICE_ID
            ok_maj, cc_maj = _attr(75)       # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR
            ok_min, cc_min = _attr(76)       # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR
            ok_dom, dom_id = _attr(50)       # CU_DEVICE_ATTRIBUTE_PCI_DOMAIN_ID
            if not (ok_bus and ok_dev and ok_maj and ok_min) or cc_maj <= 0:
                continue
            dom_val = dom_id if ok_dom else 0
            by_loc[(dom_val, bus_id, pci_dev)] = {
                "sm_version": f"sm_{cc_maj}{cc_min}",
                "cc_major": cc_maj,
                "cc_minor": cc_min,
                "pci_device": pci_dev,
                "pci_domain": dom_val,
            }
    except Exception:
        pass
    return by_loc


def _query_windows_pnp_gpus_setupapi() -> list[dict[str, Any]]:
    """Fast (<2 ms), zero-WMI, zero-Admin Win32 SetupAPI enumeration of present NVIDIA PCI GPUs.
    Reads raw hardware PCI config 0x2C (SUBSYS_xxxxxxxx) directly from Windows pci.sys."""
    results: list[dict[str, Any]] = []
    if not sys.platform.startswith("win"):
        return results
    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "setupapi"):
        return results

    try:
        setupapi = windll.setupapi

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_uint8 * 8),
            ]

        class _DEVPROPKEY(ctypes.Structure):
            _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_uint32)]

        class _SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("ClassGuid", _GUID),
                ("DevInst", ctypes.c_uint32),
                ("Reserved", ctypes.c_size_t),
            ]

        def _make_guid(d1: int, d2: int, d3: int, d4: tuple[int, ...]) -> _GUID:
            return _GUID(d1, d2, d3, (ctypes.c_uint8 * 8)(*d4))

        _FMT_DEV = _make_guid(0xA45C254E, 0xDF1C, 0x4EFD, (0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0))
        _FMT_PROB = _make_guid(0x4340A6C5, 0x93FA, 0x4706, (0x97, 0x2C, 0x7B, 0x64, 0x80, 0x08, 0xA5, 0xA7))
        DEVPKEY_Device_DeviceDesc = _DEVPROPKEY(_FMT_DEV, 2)
        DEVPKEY_Device_Class = _DEVPROPKEY(_FMT_DEV, 9)
        DEVPKEY_Device_FriendlyName = _DEVPROPKEY(_FMT_DEV, 14)
        DEVPKEY_Device_BusNumber = _DEVPROPKEY(_FMT_DEV, 23)
        DEVPKEY_Device_Address = _DEVPROPKEY(_FMT_DEV, 30)
        DEVPKEY_Device_ProblemCode = _DEVPROPKEY(_FMT_PROB, 3)

        DIGCF_PRESENT = 0x00000002
        DIGCF_ALLCLASSES = 0x00000004
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32]
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_SP_DEVINFO_DATA)]
        setupapi.SetupDiEnumDeviceInfo.restype = ctypes.c_int
        setupapi.SetupDiGetDeviceInstanceIdW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)
        ]
        setupapi.SetupDiGetDeviceInstanceIdW.restype = ctypes.c_int
        setupapi.SetupDiGetDevicePropertyW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_DEVPROPKEY),
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32,
        ]
        setupapi.SetupDiGetDevicePropertyW.restype = ctypes.c_int
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        setupapi.SetupDiDestroyDeviceInfoList.restype = ctypes.c_int

        hdev = setupapi.SetupDiGetClassDevsW(None, "PCI", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
        if not hdev or hdev == INVALID_HANDLE_VALUE:
            return results

        def _get_u32(dev_info: _SP_DEVINFO_DATA, key: _DEVPROPKEY) -> int | None:
            ptype = ctypes.c_uint32(0)
            val = ctypes.c_uint32(0)
            req = ctypes.c_uint32(0)
            ok = setupapi.SetupDiGetDevicePropertyW(
                hdev, ctypes.byref(dev_info), ctypes.byref(key),
                ctypes.byref(ptype), ctypes.byref(val), ctypes.sizeof(val), ctypes.byref(req), 0,
            )
            if ok and ptype.value == 7:  # DEVPROP_TYPE_UINT32
                return int(val.value)
            return None

        def _get_str(dev_info: _SP_DEVINFO_DATA, key: _DEVPROPKEY) -> str:
            ptype = ctypes.c_uint32(0)
            buf = ctypes.create_unicode_buffer(256)
            req = ctypes.c_uint32(0)
            ok = setupapi.SetupDiGetDevicePropertyW(
                hdev, ctypes.byref(dev_info), ctypes.byref(key),
                ctypes.byref(ptype), buf, ctypes.sizeof(buf), ctypes.byref(req), 0,
            )
            if ok and ptype.value == 18:  # DEVPROP_TYPE_STRING
                return (buf.value or "").strip()
            return ""

        try:
            idx = 0
            while True:
                dev_info = _SP_DEVINFO_DATA()
                dev_info.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
                if not setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(dev_info)):
                    break
                idx += 1

                id_buf = ctypes.create_unicode_buffer(512)
                req = ctypes.c_uint32(0)
                if not setupapi.SetupDiGetDeviceInstanceIdW(hdev, ctypes.byref(dev_info), id_buf, 512, ctypes.byref(req)):
                    continue
                raw_inst = (id_buf.value or "").strip()
                m = re.match(r"^PCI\\VEN_10DE&DEV_([0-9A-F]{4})&SUBSYS_([0-9A-F]{8})", raw_inst.upper())
                if not m:
                    continue
                dev16 = int(m.group(1), 16)
                sub32 = int(m.group(2), 16)
                bus_num = _get_u32(dev_info, DEVPKEY_Device_BusNumber)
                if bus_num is None:
                    continue
                addr = _get_u32(dev_info, DEVPKEY_Device_Address) or 0
                dev_num = (addr >> 16) & 0x1F
                func_num = addr & 0x7
                cls_name = _get_str(dev_info, DEVPKEY_Device_Class)
                # Accept Display class devices and driverless 0x0302 3D controllers (func 0 in SUPPORT_MATRIX);
                # skip HDAudio (.1), USB-C (.2), and UCSI (.3) functions.
                if cls_name.lower() != "display" and not (func_num == 0 and dev16 in SUPPORT_MATRIX):
                    continue
                prob_code = _get_u32(dev_info, DEVPKEY_Device_ProblemCode) or 0
                friendly = _get_str(dev_info, DEVPKEY_Device_FriendlyName) or _get_str(dev_info, DEVPKEY_Device_DeviceDesc) or "NVIDIA GPU"
                results.append({
                    "gpu_name": _enrich_generic_gpu_name(friendly, dev16),
                    "instance_id": raw_inst,
                    "pnp_status": "OK" if prob_code == 0 else f"Error({prob_code})",
                    "pnp_problem_code": int(prob_code),
                    "dev16": dev16,
                    "board_id_hex": f"0x{dev16:04x}10de",
                    "subsystem_id_hex": f"0x{sub32:08x}",
                    "domain": 0,
                    "bus": int(bus_num),
                    "dev": dev_num,
                    "func": func_num,
                    "bus_hex": f"0x{int(bus_num):02x}",
                })
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)
    except Exception:
        return []
    return results


def _query_windows_pnp_gpus() -> list[dict[str, Any]]:
    """Query present NVIDIA PCI GPUs directly from Windows pci.sys (fast SetupAPI first, PowerShell fallback)."""
    results = _query_windows_pnp_gpus_setupapi()
    if results:
        return results
    if not sys.platform.startswith("win"):
        return results
    ps_cmd = (
        "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^PCI\\\\VEN_10DE&DEV_[0-9A-F]{4}&SUBSYS_[0-9A-F]{8}' -and ($_.Class -eq 'Display' -or $_.CompatibleID -match 'PCI\\\\CC_03') } | "
        "ForEach-Object { "
        "$bus = (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_BusNumber' -ErrorAction SilentlyContinue).Data; "
        "$addr = (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_Address' -ErrorAction SilentlyContinue).Data; "
        "$prob = (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName 'DEVPKEY_Device_ProblemCode' -ErrorAction SilentlyContinue).Data; "
        "[PSCustomObject]@{ Name=$_.FriendlyName; InstanceId=$_.InstanceId; Status=[string]$_.Status; ProblemCode=$prob; Bus=$bus; Addr=$addr } "
        "} | ConvertTo-Json -Compress"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 and res.stdout.strip():
            parsed = json.loads(res.stdout.strip())
            if isinstance(parsed, dict):
                parsed = [parsed]
            for item in parsed:
                raw_inst = str(item.get("InstanceId", "")).strip()
                inst = raw_inst.upper()
                m = re.search(r"VEN_10DE&DEV_([0-9A-F]{4})&SUBSYS_([0-9A-F]{8})", inst)
                if m and item.get("Bus") is not None:
                    dev16 = int(m.group(1), 16)
                    sub32 = int(m.group(2), 16)
                    bus_num = int(item.get("Bus"))
                    addr = int(item.get("Addr") or 0)
                    prob_code = int(item.get("ProblemCode") or 0)
                    dev_num = (addr >> 16) & 0x1F
                    func_num = addr & 0x7
                    results.append({
                        "gpu_name": _enrich_generic_gpu_name(item.get("Name") or "NVIDIA GPU", dev16),
                        "instance_id": raw_inst,
                        "pnp_status": str(item.get("Status") or "OK"),
                        "pnp_problem_code": prob_code,
                        "dev16": dev16,
                        "board_id_hex": f"0x{dev16:04x}10de",
                        "subsystem_id_hex": f"0x{sub32:08x}",
                        "domain": 0,
                        "bus": bus_num,
                        "dev": dev_num,
                        "func": func_num,
                        "bus_hex": f"0x{bus_num:02x}",
                    })
    except Exception:
        pass
    return results


def _reconcile_gpu_subsystem_from_os_pci(
    gpu_domain: int,
    gpu_bus: int,
    gpu_dev: int,
    gpu_func: int,
    board_hex: str,
    nvml_subsys_hex: str,
    pnp_gpus: list[dict[str, Any]],
    linux_pci_gpus: list[dict[str, Any]],
) -> tuple[str, str, bool, list[str], str]:
    """Cross-verify NVML/nvidia-smi subsystem ID against raw OS PCI config 0x2C (Windows pci.sys / Linux sysfs).

    Hardware PCI config 0x2C takes precedence over NVML when BDF + board_id match and differ
    (fixes Issue #18 dual-GPU NVML caching / cross-flashed VBIOS subsystem mismatch), while
    retaining the NVML value as dual-pinned GU_BOARD_SUBSYSTEM_ALT.

    Returns (effective_subsys_hex, alt_subsys_hex, mismatch, extra_sources, bound_driver).
    """
    board_low = board_hex.strip().lower()
    nvml_low = nvml_subsys_hex.strip().lower()
    effective_sub = nvml_low
    alt_sub = nvml_low
    mismatch = False
    extra_sources: list[str] = []
    bound_driver = "nvidia"

    pnp_matches = [
        pg for pg in pnp_gpus
        if pg.get("bus") == gpu_bus
        and pg.get("dev") == gpu_dev
        and pg.get("func") == gpu_func
        and str(pg.get("board_id_hex") or "").lower() == board_low
    ]
    if len(pnp_matches) == 1:
        pg = pnp_matches[0]
        hw_sub = str(pg.get("subsystem_id_hex") or "").strip().lower()
        if hw_sub and hw_sub not in ("0x00000000", "0x0"):
            if hw_sub == nvml_low:
                extra_sources.append("Windows PCI.sys")
            else:
                effective_sub = hw_sub
                alt_sub = nvml_low or hw_sub
                mismatch = True
                extra_sources.append(f"Windows PCI.sys (subsys {hw_sub} overrides NVML {nvml_low})")

    for lg in linux_pci_gpus:
        if (
            lg.get("domain") == gpu_domain
            and lg.get("bus") == gpu_bus
            and lg.get("dev") == gpu_dev
            and lg.get("func") == gpu_func
            and str(lg.get("board_id_hex") or "").lower() == board_low
        ):
            bound_driver = lg.get("bound_driver", "nvidia")
            hw_sub = str(lg.get("subsystem_id_hex") or "").strip().lower()
            if lg.get("subsys_from_hw") and hw_sub and hw_sub not in ("0x00000000", "0x0"):
                if hw_sub == effective_sub:
                    extra_sources.append("Linux sysfs/PCI")
                else:
                    effective_sub = hw_sub
                    alt_sub = nvml_low or hw_sub
                    mismatch = True
                    extra_sources.append(f"Linux sysfs/PCI (subsys {hw_sub} overrides NVML {nvml_low})")
            else:
                extra_sources.append("Linux sysfs/PCI")
            break

    return effective_sub, alt_sub, mismatch, extra_sources, bound_driver


def _try_recover_windows_pnp_code12(pnp_gpus: list[dict[str, Any]]) -> bool:
    """Attempt in-OS PnP self-recovery (csm-compat.en.md §3.2) when a GPU is stopped with
    Windows Device Manager Code 12 (CM_PROB_NORMAL_CONFLICT = 12). Disabling and re-enabling
    or restarting the PnP device re-runs Windows resource arbitration without dropping the UEFI unlock."""
    if not sys.platform.startswith("win"):
        return False
    code12_insts = [
        str(g.get("instance_id") or "").strip()
        for g in pnp_gpus
        if g.get("instance_id") and (g.get("pnp_problem_code") == 12 or str(g.get("pnp_status", "OK")).upper() not in ("OK", ""))
    ]
    if not code12_insts:
        return False
    recovered_any = False
    pnputil_exe = r"C:\Windows\System32\pnputil.exe"
    if not Path(pnputil_exe).exists():
        pnputil_exe = shutil.which("pnputil") or "pnputil"
    for inst_id in code12_insts:
        try:
            r1 = subprocess.run(
                [pnputil_exe, "/restart-device", inst_id],
                capture_output=True,
                text=True,
                timeout=12,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r1.returncode == 0:
                recovered_any = True
                continue
        except Exception:
            pass
        try:
            safe_id = inst_id.replace("'", "''")
            ps_restart = (
                f"Disable-PnpDevice -InstanceId '{safe_id}' -Confirm:$false -ErrorAction Stop; "
                f"Start-Sleep -Milliseconds 750; "
                f"Enable-PnpDevice -InstanceId '{safe_id}' -Confirm:$false -ErrorAction Stop"
            )
            r2 = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_restart],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r2.returncode == 0:
                recovered_any = True
        except Exception:
            pass
    if recovered_any:
        time.sleep(2.0)
    return recovered_any


NOMINAL_VRAM_MIB: dict[int, int] = {
    0x2684: 24564, 0x2685: 24564, 0x2689: 16376,
    0x2702: 16376, 0x2703: 16380, 0x2704: 16380, 0x2705: 16376, 0x2709: 12282,
    0x2782: 12282, 0x2783: 12282, 0x2786: 12282, 0x2788: 8188, 0x27B0: 8188, 0x27B2: 12282,
    0x2803: 8188, 0x2805: 16380, 0x2808: 8188, 0x2882: 8188,
    0x2200: 24576, 0x2203: 24564, 0x2204: 24576, 0x2205: 20480, 0x2206: 10240, 0x2207: 8192,
    0x2208: 12288, 0x220A: 12288, 0x220D: 10240, 0x2216: 10240, 0x222B: 10240, 0x222F: 10240,
    0x2414: 8192,
    0x2480: 8192, 0x2482: 8192, 0x2483: 8192, 0x2484: 8192, 0x2486: 8192, 0x2487: 12288,
    0x2488: 8192, 0x2489: 8192, 0x248A: 8192, 0x248C: 8192, 0x248D: 8192, 0x248E: 8192,
    0x249C: 8192, 0x249D: 8192, 0x249F: 8192, 0x24A0: 8192, 0x24A4: 8192, 0x24AC: 8192,
    0x24AD: 8192, 0x24AF: 8192, 0x24BF: 8192, 0x24C0: 8192, 0x24C7: 8192, 0x24C8: 8192,
    0x24C9: 8192, 0x24DC: 8192, 0x24DD: 8192, 0x24DF: 8192, 0x24E0: 8192,
    0x2501: 12288, 0x2503: 12288, 0x2504: 12288, 0x2505: 12288, 0x2507: 8192, 0x2508: 8192,
    0x2509: 8192, 0x252F: 12288, 0x2544: 12288,
    0x2582: 8192, 0x2583: 8192, 0x2584: 6144,
    0x1E02: 24576, 0x1E03: 11264, 0x1E04: 11264, 0x1E07: 11264, 0x1E09: 10240, 0x1E2D: 11264, 0x1E2E: 11264,
    0x1E81: 8192, 0x1E82: 8192, 0x1E84: 8192, 0x1E87: 8192, 0x1E89: 6144, 0x1EC2: 8192, 0x1EC7: 8192,
    0x1F02: 8192, 0x1F03: 12288, 0x1F06: 8192, 0x1F07: 8192, 0x1F08: 6144, 0x1F0A: 6144, 0x1F0B: 8192,
    0x1F42: 8192, 0x1F47: 8192,
    # Laptop / Mobile Ada Lovelace
    0x2717: 16376, 0x2757: 16376, 0x27A0: 12282, 0x27E0: 12282,
    0x2820: 8188, 0x2860: 8188, 0x28A0: 8188, 0x28A1: 6140, 0x28E0: 8188, 0x28E1: 6140,
    # Laptop / Mobile Ampere
    0x2420: 16384, 0x2460: 16384,
    0x2520: 6144, 0x2523: 4096, 0x2560: 6144, 0x2563: 4096,
    0x25A0: 4096, 0x25A2: 4096, 0x25A5: 4096, 0x25A6: 4096, 0x25A9: 4096,
    0x25AB: 4096, 0x25AC: 4096, 0x25AD: 4096, 0x25E0: 4096, 0x25E2: 4096, 0x25E5: 4096,
    # Laptop / Mobile Turing
    0x1E90: 8192, 0x1E91: 8192, 0x1E93: 8192, 0x1EAB: 8192, 0x1ED0: 8192, 0x1ED1: 8192, 0x1ED3: 8192,
    0x1F10: 8192, 0x1F11: 6144, 0x1F12: 6144, 0x1F14: 8192, 0x1F15: 6144, 0x1F2E: 6144,
    0x1F50: 8192, 0x1F51: 6144, 0x1F54: 8192, 0x1F55: 6144,
}


def get_linux_modprobe_command_for_gpu(gpu: dict[str, Any]) -> str:
    """Return the exact modprobe command to load gpu_unlock.ko live for the detected GPU."""
    bdf = str(gpu.get("pci_bdf") or "").strip().lower()
    board_hex = str(gpu.get("board_id_hex") or "").strip().lower()
    if not bdf or not board_hex.startswith("0x"):
        return "UNSUPPORTED"
    try:
        dev16 = (int(board_hex, 16) >> 16) & 0xFFFF
    except ValueError:
        return "UNSUPPORTED"
    cls = classify_pci_device(dev16, str(gpu.get("gpu_name") or ""))
    if not cls["supported"]:
        return "UNSUPPORTED"
    if cls.get("is_turing"):
        return f"modprobe gpu_unlock targets={bdf} turing_experimental=1"
    if not cls["is_ada"] or dev16 == 0x2684:
        return f"modprobe gpu_unlock targets={bdf}"
    if dev16 in (0x2702, 0x2703, 0x2704, 0x2705, 0x2709, 0x2717, 0x2757):
        return f"modprobe gpu_unlock targets={bdf} ad103_experimental=1"
    if dev16 in (0x2782, 0x2783, 0x2786, 0x2788, 0x27B0, 0x27B2, 0x27A0, 0x27E0):
        return f"modprobe gpu_unlock targets={bdf} ad104_experimental=1"
    return f"modprobe gpu_unlock targets={bdf} ada_experimental=1"


def get_linux_boot_option_for_gpu(gpu: dict[str, Any]) -> str:
    """Return the exact kernel command line option string for gpu_unlock.ko on Linux."""
    bdf = str(gpu.get("pci_bdf") or "").strip().lower()
    board_hex = str(gpu.get("board_id_hex") or "").strip().lower()
    if not bdf or not board_hex.startswith("0x"):
        return "UNSUPPORTED"
    try:
        dev16 = (int(board_hex, 16) >> 16) & 0xFFFF
    except ValueError:
        return "UNSUPPORTED"
    cls = classify_pci_device(dev16, str(gpu.get("gpu_name") or ""))
    if not cls["supported"]:
        return "UNSUPPORTED"
    if cls.get("is_turing"):
        return f"gpu_unlock.targets={bdf} gpu_unlock.turing_experimental=1"
    if not cls["is_ada"] or dev16 == 0x2684:
        return f"gpu_unlock.targets={bdf}"
    if dev16 in (0x2702, 0x2703, 0x2704, 0x2705, 0x2709, 0x2717, 0x2757):
        return f"gpu_unlock.targets={bdf} gpu_unlock.ad103_experimental=1"
    if dev16 in (0x2782, 0x2783, 0x2786, 0x2788, 0x27B0, 0x27B2, 0x27A0, 0x27E0):
        return f"gpu_unlock.targets={bdf} gpu_unlock.ad104_experimental=1"
    return f"gpu_unlock.targets={bdf} gpu_unlock.ada_experimental=1"


def _normalize_pci_bdf(raw_bdf: str) -> tuple[str, int, int, int, int]:
    """Normalize 8-digit NVML/nvidia-smi domain (00000000:01:00.0) to standard 4-digit Linux BDF (0000:01:00.0)."""
    m = re.match(r"^([0-9a-fA-F]{4,8}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$", raw_bdf.strip())
    if not m:
        return ("", 0, 0, 0, 0)
    dom = int(m.group(1), 16) & 0xFFFF
    bus = int(m.group(2), 16) & 0xFF
    dev = int(m.group(3), 16) & 0x1F
    func = int(m.group(4), 16) & 0x7
    return (f"{dom:04x}:{bus:02x}:{dev:02x}.{func}", dom, bus, dev, func)


def _query_linux_pci_gpus(
    sysfs_root: Path | None = None,
    lspci_output: str | None = None,
) -> list[dict[str, Any]]:
    """Query Linux kernel PCI sysfs (/sys/bus/pci/devices) and lspci -Dnn for NVIDIA display GPUs."""
    results: list[dict[str, Any]] = []
    if sysfs_root is None and lspci_output is None and not sys.platform.startswith("linux"):
        return results

    lspci_names: dict[str, str] = {}
    lspci_devs: dict[str, int] = {}
    if lspci_output is None and sys.platform.startswith("linux"):
        lspci_exe = shutil.which("lspci") or ("/usr/bin/lspci" if Path("/usr/bin/lspci").exists() else "/sbin/lspci")
        try:
            res = subprocess.run([lspci_exe, "-Dnn"], capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                lspci_output = res.stdout
        except Exception:
            lspci_output = ""

    if lspci_output:
        for line in lspci_output.splitlines():
            m = re.match(
                r"^([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7])\s+"
                r"(?:VGA compatible controller|3D controller|Display controller)[^:]*:\s*(.+)$",
                line.strip(),
                re.I,
            )
            if not m:
                continue
            bdf_norm, _, _, _, _ = _normalize_pci_bdf(m.group(1))
            desc = m.group(2).strip()
            id_m = re.search(r"\[10de:([0-9a-fA-F]{4})\]", desc, re.I)
            if not bdf_norm or not id_m:
                continue
            dev16 = int(id_m.group(1), 16)
            lspci_devs[bdf_norm] = dev16
            bracket_names = re.findall(r"\[([^\[\]]+)\]", desc)
            human_model = ""
            for bn in bracket_names:
                if not re.fullmatch(r"10de:[0-9a-fA-F]{4}", bn, re.I) and not re.fullmatch(r"[0-9a-fA-F]{4}", bn):
                    human_model = f"NVIDIA {bn}" if not bn.upper().startswith("NVIDIA") else bn
                    break
            if not human_model and dev16 in SUPPORT_MATRIX:
                human_model = f"NVIDIA {SUPPORT_MATRIX[dev16][4]}"
            lspci_names[bdf_norm] = human_model or "NVIDIA GPU"

    sroot = sysfs_root if sysfs_root is not None else Path("/sys/bus/pci/devices")
    seen_bdfs: set[str] = set()
    if sroot.exists() and sroot.is_dir():
        for dev_dir in sorted(sroot.iterdir(), key=lambda x: x.name):
            bdf_norm, dom, bus, dev, func = _normalize_pci_bdf(dev_dir.name)
            if not bdf_norm:
                continue
            try:
                ven_txt = (dev_dir / "vendor").read_text(encoding="ascii").strip()
                dev_txt = (dev_dir / "device").read_text(encoding="ascii").strip()
                if int(ven_txt, 16) != 0x10DE:
                    continue
                if (dev_dir / "class").exists():
                    cls_val = int((dev_dir / "class").read_text(encoding="ascii").strip(), 16)
                    if ((cls_val >> 16) & 0xFF) != 0x03:
                        continue
                dev16 = int(dev_txt, 16) & 0xFFFF
                sub_ven16 = 0x10DE
                sub_dev16 = dev16
                subsys_from_hw = False
                if (dev_dir / "subsystem_vendor").exists() and (dev_dir / "subsystem_device").exists():
                    sv = int((dev_dir / "subsystem_vendor").read_text(encoding="ascii").strip(), 16) & 0xFFFF
                    sd = int((dev_dir / "subsystem_device").read_text(encoding="ascii").strip(), 16) & 0xFFFF
                    if sv or sd:
                        sub_ven16, sub_dev16 = sv, sd
                        subsys_from_hw = True
                drv_name = "unbound"
                drv_link = dev_dir / "driver"
                if drv_link.exists() or drv_link.is_symlink():
                    try:
                        drv_name = Path(os.readlink(drv_link)).name
                    except OSError:
                        drv_name = "bound"
                model_name = lspci_names.get(bdf_norm)
                if not model_name:
                    if dev16 in SUPPORT_MATRIX:
                        model_name = f"NVIDIA {SUPPORT_MATRIX[dev16][4]}"
                    else:
                        model_name = f"NVIDIA PCI 10de:{dev16:04x}"
                seen_bdfs.add(bdf_norm)
                results.append({
                    "gpu_name": model_name,
                    "dev16": dev16,
                    "pci_bdf": bdf_norm,
                    "board_id_hex": f"0x{(dev16 << 16) | 0x10de:08x}",
                    "subsystem_id_hex": f"0x{(sub_dev16 << 16) | sub_ven16:08x}",
                    "subsys_from_hw": subsys_from_hw,
                    "domain": dom,
                    "bus": bus,
                    "dev": dev,
                    "func": func,
                    "bus_hex": f"0x{bus:02x}",
                    "bound_driver": drv_name,
                })
            except Exception:
                continue

    for bdf_norm, dev16 in sorted(lspci_devs.items()):
        if bdf_norm in seen_bdfs:
            continue
        _, dom, bus, dev, func = _normalize_pci_bdf(bdf_norm)
        results.append({
            "gpu_name": lspci_names.get(bdf_norm, f"NVIDIA PCI 10de:{dev16:04x}"),
            "dev16": dev16,
            "pci_bdf": bdf_norm,
            "board_id_hex": f"0x{(dev16 << 16) | 0x10de:08x}",
            "subsystem_id_hex": f"0x{(dev16 << 16) | 0x10de:08x}",
            "subsys_from_hw": False,
            "domain": dom,
            "bus": bus,
            "dev": dev,
            "func": func,
            "bus_hex": f"0x{bus:02x}",
            "bound_driver": "unknown",
        })
    return results


def _query_nvidia_smi_gpus(raw_csv: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Fallback query via nvidia-smi CLI if ctypes NVML library is not directly loadable."""
    gpus: list[dict[str, Any]] = []
    drv_ver = "N/A"
    if raw_csv is None:
        smi_exe = (
            r"C:\Windows\System32\nvidia-smi.exe"
            if sys.platform.startswith("win") and Path(r"C:\Windows\System32\nvidia-smi.exe").exists()
            else (shutil.which("nvidia-smi") or "/usr/bin/nvidia-smi")
        )
        try:
            res = subprocess.run(
                [
                    smi_exe,
                    "--query-gpu=index,name,uuid,pci.bus_id,pci.device_id,pci.sub_device_id,memory.total,vbios_version,driver_version,power.default_limit,power.min_limit,power.max_limit",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode != 0 or not res.stdout.strip():
                return drv_ver, gpus
            raw_csv = res.stdout.strip()
        except Exception:
            return drv_ver, gpus

    for line in raw_csv.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 12:
            continue
        try:
            idx_s, name_s, uuid_s, bdf_s, dev_hex, sub_hex, vram_s, vbios_s, dver_s, pdef_s, pmin_s, pmax_s = parts[:12]
            bdf_norm, dom, bus, dev, func = _normalize_pci_bdf(bdf_s)
            if not bdf_norm:
                continue
            dev32 = int(dev_hex, 16)
            sub32 = int(sub_hex, 16)
            dev16 = (dev32 >> 16) & 0xFFFF
            vram_mib = int(round(float(vram_s)))
            low = max(1024, (vram_mib - 1024) & ~0xF)
            high = (vram_mib + 1024 + 0xF) & ~0xF
            drv_ver = dver_s or drv_ver

            def _flt(s: str) -> float:
                try:
                    return round(float(s), 1)
                except Exception:
                    return 0.0

            gpus.append({
                "index": int(idx_s),
                "gpu_name": _enrich_generic_gpu_name(name_s, dev16),
                "gpu_uuid": uuid_s,
                "pci_bdf": bdf_norm,
                "domain": dom,
                "bus": bus,
                "dev": dev,
                "func": func,
                "dev16": dev16,
                "board_id_hex": f"0x{dev32:08x}",
                "subsystem_id_hex": f"0x{sub32:08x}",
                "vram_mib": vram_mib,
                "vram_min_hex": f"0x{low:x}",
                "vram_max_hex": f"0x{high:x}",
                "vbios_version": vbios_s,
                "power_default_w": _flt(pdef_s),
                "power_min_w": _flt(pmin_s),
                "power_max_w": _flt(pmax_s),
            })
        except Exception:
            continue
    return drv_ver, gpus


def _parse_bdf_function(bus_id_bytes: bytes) -> int:
    try:
        s = bus_id_bytes.decode("ascii", errors="ignore").strip("\x00").strip()
        if "." in s:
            return int(s.rsplit(".", 1)[1], 16) & 0x7
    except Exception:
        pass
    return 0


def detect_host_environment() -> dict[str, Any]:
    """Detect GPU hardware via triple-source cross-verification (NVML + CUDA + Windows PnP)."""
    zst_ok, zst_method = check_zst_support()
    info: dict[str, Any] = {
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "gpu_detected": False,
        "support_tier": "unsupported",
        "verification_sources": [],
        "gpus": [],
        "gpu_name": "NOT DETECTED",
        "gpu_uuid": "",
        "pci_bdf": "",
        "board_id_hex": "",
        "subsystem_id_hex": "",
        "segment_hex": "0x0",
        "bus_hex": "",
        "device_hex": "0x0",
        "function_hex": "0x0",
        "die_name": "UNSUPPORTED",
        "chip_id_hex": "",
        "is_ada": False,
        "vram_mib": 0,
        "vram_min_hex": "",
        "vram_max_hex": "",
        "vbios_version": "N/A",
        "driver_version": "N/A",
        "power_default_w": 0.0,
        "power_min_w": 0.0,
        "power_max_w": 0.0,
        "esp_guid": "",
        "esp_part_num": 0,
        "esp_disk_part": "NOT DETECTED",
        "esp_ambiguous": False,
        "esp_candidates": [],
        "secure_boot_enabled": None,
        "bitlocker_protection_on": None,
        "clang_path": find_llvm_tool("clang"),
        "lld_path": find_llvm_tool("lld-link"),
        "zst_ok": zst_ok,
        "zst_method": zst_method,
    }

    cuda_by_loc = _query_cuda_sm_info()
    pnp_gpus = _query_windows_pnp_gpus()
    linux_pci_gpus = _query_linux_pci_gpus()
    nvml = _load_nvml_library()

    if nvml is not None:
        nvml_initialized = False
        try:
            if nvml.nvmlInit_v2() == 0:
                nvml_initialized = True
                drv_buf = ctypes.create_string_buffer(80)
                if nvml.nvmlSystemGetDriverVersion(drv_buf, 80) == 0:
                    info["driver_version"] = drv_buf.value.decode("utf-8", errors="replace")

                count = ctypes.c_uint(0)
                if nvml.nvmlDeviceGetCount_v2(ctypes.byref(count)) == 0 and count.value > 0:
                    class NvmlPciInfo(ctypes.Structure):
                        _fields_ = [
                            ("busIdLegacy", ctypes.c_char * 16),
                            ("domain", ctypes.c_uint),
                            ("bus", ctypes.c_uint),
                            ("device", ctypes.c_uint),
                            ("pciDeviceId", ctypes.c_uint),
                            ("pciSubSystemId", ctypes.c_uint),
                            ("busId", ctypes.c_char * 32),
                        ]

                    class NvmlMemory(ctypes.Structure):
                        _fields_ = [
                            ("total", ctypes.c_ulonglong),
                            ("free", ctypes.c_ulonglong),
                            ("used", ctypes.c_ulonglong),
                        ]

                    for idx in range(count.value):
                        handle = ctypes.c_void_p()
                        if nvml.nvmlDeviceGetHandleByIndex_v2(idx, ctypes.byref(handle)) != 0:
                            continue
                        pci = NvmlPciInfo()
                        if nvml.nvmlDeviceGetPciInfo_v3(handle, ctypes.byref(pci)) != 0:
                            continue

                        name_buf = ctypes.create_string_buffer(96)
                        gpu_name = "NVIDIA GPU"
                        if nvml.nvmlDeviceGetName(handle, name_buf, 96) == 0:
                            gpu_name = name_buf.value.decode("utf-8", errors="replace")

                        uuid_buf = ctypes.create_string_buffer(96)
                        gpu_uuid = ""
                        if hasattr(nvml, "nvmlDeviceGetUUID") and nvml.nvmlDeviceGetUUID(handle, uuid_buf, 96) == 0:
                            gpu_uuid = uuid_buf.value.decode("utf-8", errors="replace")

                        vbios_buf = ctypes.create_string_buffer(64)
                        vbios_ver = "N/A"
                        if nvml.nvmlDeviceGetVbiosVersion(handle, vbios_buf, 64) == 0:
                            vbios_ver = vbios_buf.value.decode("utf-8", errors="replace")

                        mem = NvmlMemory()
                        vram_mib = 0
                        vram_min_hex = ""
                        vram_max_hex = ""
                        if nvml.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)) == 0 and mem.total > 0:
                            vram_mib = int(round(mem.total / (1024 * 1024)))
                            low = max(1024, (vram_mib - 1024) & ~0xF)
                            high = (vram_mib + 1024 + 0xF) & ~0xF
                            vram_min_hex = f"0x{low:x}"
                            vram_max_hex = f"0x{high:x}"

                        def_pl = ctypes.c_uint(0)
                        min_pl = ctypes.c_uint(0)
                        max_pl = ctypes.c_uint(0)
                        p_def = 0.0
                        p_min = 0.0
                        p_max = 0.0
                        if nvml.nvmlDeviceGetPowerManagementDefaultLimit(handle, ctypes.byref(def_pl)) == 0:
                            p_def = round(def_pl.value / 1000.0, 1)
                        if nvml.nvmlDeviceGetPowerManagementLimitConstraints(handle, ctypes.byref(min_pl), ctypes.byref(max_pl)) == 0:
                            p_min = round(min_pl.value / 1000.0, 1)
                            p_max = round(max_pl.value / 1000.0, 1)

                        func_num = _parse_bdf_function(pci.busId or pci.busIdLegacy)
                        dev16 = (pci.pciDeviceId >> 16) & 0xFFFF
                        c_info = cuda_by_loc.get((pci.domain, pci.bus, pci.device), {})
                        sm_ver = c_info.get("sm_version", "")
                        sources = ["NVML"]
                        if sm_ver:
                            sources.append(f"CUDA ({sm_ver})")
                        board_hex = f"0x{pci.pciDeviceId:08x}"
                        nvml_subsys_hex = f"0x{pci.pciSubSystemId:08x}"
                        subsys_hex, subsys_alt_hex, subsys_mismatch, pci_sources, bound_driver = _reconcile_gpu_subsystem_from_os_pci(
                            pci.domain,
                            pci.bus,
                            pci.device,
                            func_num,
                            board_hex,
                            nvml_subsys_hex,
                            pnp_gpus,
                            linux_pci_gpus,
                        )
                        sources.extend(pci_sources)

                        gpu_name = _enrich_generic_gpu_name(gpu_name, dev16)
                        cls = classify_pci_device(dev16, gpu_name, sm_ver)
                        bdf_str = f"{pci.domain:04x}:{pci.bus:02x}:{pci.device:02x}.{func_num}"
                        gpu_entry = {
                            "index": idx,
                            "gpu_name": gpu_name,
                            "gpu_uuid": gpu_uuid,
                            "pci_bdf": bdf_str,
                            "board_id_hex": board_hex,
                            "subsystem_id_hex": subsys_hex,
                            "subsystem_alt_hex": subsys_alt_hex,
                            "nvml_subsystem_id_hex": nvml_subsys_hex,
                            "subsystem_mismatch": subsys_mismatch,
                            "segment_hex": f"0x{pci.domain:x}",
                            "bus_hex": f"0x{pci.bus:02x}",
                            "device_hex": f"0x{pci.device:x}",
                            "function_hex": f"0x{func_num:x}",
                            "die_name": cls["die_name"],
                            "chip_id_hex": f"0x{cls['chip_id']:08x}" if cls["chip_id"] else "",
                            "is_ada": cls["is_ada"],
                            "is_mobile": cls.get("is_mobile", False),
                            "support_tier": cls["support_tier"],
                            "supported": cls["supported"],
                            "vram_mib": vram_mib,
                            "vram_min_hex": vram_min_hex,
                            "vram_max_hex": vram_max_hex,
                            "vbios_version": vbios_ver,
                            "power_default_w": p_def,
                            "power_min_w": p_min,
                            "power_max_w": p_max,
                            "bound_driver": bound_driver,
                            "linux_boot_option": get_linux_boot_option_for_gpu({
                                "pci_bdf": bdf_str,
                                "board_id_hex": board_hex,
                                "gpu_name": gpu_name,
                            }),
                            "verification_sources": sources,
                        }
                        info["gpus"].append(gpu_entry)
        except Exception:
            pass
        finally:
            if nvml_initialized:
                try:
                    nvml.nvmlShutdown()
                except Exception:
                    pass

    # If any GPU is halted by Windows PnP with Code 12 after CSM handoff and missing from NVML,
    # attempt in-OS PnP self-recovery (csm-compat.en.md §3.2: disable/enable clears Code 12 without losing unlock)
    nvml_bdfs = {g["pci_bdf"].lower() for g in info["gpus"] if g.get("pci_bdf")}
    code12_missing = [
        g for g in pnp_gpus
        if g.get("pnp_problem_code") == 12
        and f"{g.get('domain', 0):04x}:{g['bus']:02x}:{g['dev']:02x}.{g['func']}" not in nvml_bdfs
    ]
    if code12_missing:
        info["code12_detected"] = True
        if _try_recover_windows_pnp_code12(code12_missing):
            pnp_gpus = _query_windows_pnp_gpus()
            cuda_by_loc = _query_cuda_sm_info()
            if not any(g.get("pnp_problem_code") == 12 for g in pnp_gpus):
                info["code12_auto_recovered"] = True

    # Fallback 1: If ctypes NVML failed to load (or a GPU just recovered from Code 12), try nvidia-smi CLI
    if not info["gpus"] or info.get("code12_auto_recovered"):
        smi_drv, smi_gpus = _query_nvidia_smi_gpus()
        if smi_drv != "N/A":
            info["driver_version"] = smi_drv
        seen_bdfs = {g["pci_bdf"].lower() for g in info["gpus"] if g.get("pci_bdf")}
        for sg in smi_gpus:
            if sg["pci_bdf"].lower() in seen_bdfs:
                continue
            c_info = cuda_by_loc.get((sg["domain"], sg["bus"], sg["dev"]), {})
            sm_ver = c_info.get("sm_version", "")
            cls = classify_pci_device(sg["dev16"], sg["gpu_name"], sm_ver)
            sources = ["nvidia-smi CLI"]
            if sm_ver:
                sources.append(f"CUDA ({sm_ver})")
            subsys_hex, subsys_alt_hex, subsys_mismatch, pci_sources, bound_drv = _reconcile_gpu_subsystem_from_os_pci(
                sg["domain"],
                sg["bus"],
                sg["dev"],
                sg["func"],
                sg["board_id_hex"],
                sg["subsystem_id_hex"],
                pnp_gpus,
                linux_pci_gpus,
            )
            sources.extend(pci_sources)
            info["gpus"].append({
                "index": len(info["gpus"]),
                "gpu_name": sg["gpu_name"],
                "gpu_uuid": sg["gpu_uuid"],
                "pci_bdf": sg["pci_bdf"],
                "board_id_hex": sg["board_id_hex"],
                "subsystem_id_hex": subsys_hex,
                "subsystem_alt_hex": subsys_alt_hex,
                "nvml_subsystem_id_hex": sg["subsystem_id_hex"],
                "subsystem_mismatch": subsys_mismatch,
                "segment_hex": f"0x{sg['domain']:x}",
                "bus_hex": f"0x{sg['bus']:02x}",
                "device_hex": f"0x{sg['dev']:x}",
                "function_hex": f"0x{sg['func']:x}",
                "die_name": cls["die_name"],
                "chip_id_hex": f"0x{cls['chip_id']:08x}" if cls["chip_id"] else "",
                "is_ada": cls["is_ada"],
                "is_mobile": cls.get("is_mobile", False),
                "support_tier": cls["support_tier"],
                "supported": cls["supported"],
                "vram_mib": sg["vram_mib"],
                "vram_min_hex": sg["vram_min_hex"],
                "vram_max_hex": sg["vram_max_hex"],
                "vbios_version": sg["vbios_version"],
                "power_default_w": sg["power_default_w"],
                "power_min_w": sg["power_min_w"],
                "power_max_w": sg["power_max_w"],
                "bound_driver": bound_drv,
                "linux_boot_option": get_linux_boot_option_for_gpu(sg),
                "verification_sources": sources,
            })
            seen_bdfs.add(sg["pci_bdf"].lower())

    # Merge any present Windows PnP / Linux sysfs GPUs absent from NVML (handles both no-NVML hosts
    # and multi-GPU rigs where a secondary GPU is Code-12 stopped or vfio-pci/unbound)
    seen_bdfs = {g["pci_bdf"].lower() for g in info["gpus"] if g.get("pci_bdf")}
    for pg in pnp_gpus:
        bdf_str = f"{pg.get('domain', 0):04x}:{pg['bus']:02x}:{pg['dev']:02x}.{pg['func']}"
        if bdf_str.lower() in seen_bdfs:
            continue
        c_info = cuda_by_loc.get((pg.get("domain", 0), pg["bus"], pg["dev"]), {})
        sm_ver = c_info.get("sm_version", "")
        cls = classify_pci_device(pg["dev16"], pg["gpu_name"], sm_ver)
        prob_code = int(pg.get("pnp_problem_code") or 0)
        sources = [f"Windows PCI.sys (PnP fallback, Code={prob_code} — VRAM/UUID require NVML)"]
        if prob_code == 12:
            info["code12_detected"] = True
        if sm_ver:
            sources.append(f"CUDA ({sm_ver})")
        info["gpus"].append({
            "index": len(info["gpus"]),
            "gpu_name": pg["gpu_name"],
            "gpu_uuid": "",
            "pci_bdf": bdf_str,
            "board_id_hex": pg["board_id_hex"],
            "subsystem_id_hex": pg["subsystem_id_hex"],
            "subsystem_alt_hex": pg["subsystem_id_hex"],
            "nvml_subsystem_id_hex": "",
            "subsystem_mismatch": False,
            "segment_hex": f"0x{pg.get('domain', 0):x}",
            "bus_hex": pg["bus_hex"],
            "device_hex": f"0x{pg['dev']:x}",
            "function_hex": f"0x{pg['func']:x}",
            "die_name": cls["die_name"],
            "chip_id_hex": f"0x{cls['chip_id']:08x}" if cls["chip_id"] else "",
            "is_ada": cls["is_ada"],
            "is_mobile": cls.get("is_mobile", False),
            "support_tier": cls["support_tier"],
            "supported": cls["supported"],
            "vram_mib": NOMINAL_VRAM_MIB.get(pg["dev16"], 0),
            "vram_min_hex": f"0x{max(1024, (NOMINAL_VRAM_MIB.get(pg['dev16'], 0) - 1024) & ~0xF):x}" if NOMINAL_VRAM_MIB.get(pg["dev16"], 0) else "",
            "vram_max_hex": f"0x{((NOMINAL_VRAM_MIB.get(pg['dev16'], 0) + 1024 + 0xF) & ~0xF):x}" if NOMINAL_VRAM_MIB.get(pg["dev16"], 0) else "",
            "vbios_version": "N/A",
            "power_default_w": 0.0,
            "power_min_w": 0.0,
            "power_max_w": 0.0,
            "bound_driver": "nvlddmkm",
            "linux_boot_option": get_linux_boot_option_for_gpu({
                "pci_bdf": bdf_str,
                "board_id_hex": pg["board_id_hex"],
                "gpu_name": pg["gpu_name"],
            }),
            "verification_sources": sources,
        })
        seen_bdfs.add(bdf_str.lower())

    for lg in linux_pci_gpus:
        if lg["pci_bdf"].lower() in seen_bdfs:
            continue
        c_info = cuda_by_loc.get((lg["domain"], lg["bus"], lg["dev"]), {})
        sm_ver = c_info.get("sm_version", "")
        cls = classify_pci_device(lg["dev16"], lg["gpu_name"], sm_ver)
        sources = ["Linux sysfs/PCI (lspci + /sys/bus/pci/devices)"]
        if sm_ver:
            sources.append(f"CUDA ({sm_ver})")
        nom_vram = NOMINAL_VRAM_MIB.get(lg["dev16"], 0)
        low = max(1024, (nom_vram - 1024) & ~0xF) if nom_vram else 0
        high = ((nom_vram + 1024 + 0xF) & ~0xF) if nom_vram else 0
        info["gpus"].append({
            "index": len(info["gpus"]),
            "gpu_name": lg["gpu_name"],
            "gpu_uuid": "",
            "pci_bdf": lg["pci_bdf"],
            "board_id_hex": lg["board_id_hex"],
            "subsystem_id_hex": lg["subsystem_id_hex"],
            "subsystem_alt_hex": lg["subsystem_id_hex"],
            "nvml_subsystem_id_hex": "",
            "subsystem_mismatch": False,
            "segment_hex": f"0x{lg['domain']:x}",
            "bus_hex": lg["bus_hex"],
            "device_hex": f"0x{lg['dev']:x}",
            "function_hex": f"0x{lg['func']:x}",
            "die_name": cls["die_name"],
            "chip_id_hex": f"0x{cls['chip_id']:08x}" if cls["chip_id"] else "",
            "is_ada": cls["is_ada"],
            "is_mobile": cls.get("is_mobile", False),
            "support_tier": cls["support_tier"],
            "supported": cls["supported"],
            "vram_mib": nom_vram,
            "vram_min_hex": f"0x{low:x}" if low else "",
            "vram_max_hex": f"0x{high:x}" if high else "",
            "vbios_version": "N/A (driver unbound)",
            "power_default_w": 0.0,
            "power_min_w": 0.0,
            "power_max_w": 0.0,
            "bound_driver": lg.get("bound_driver", "unbound"),
            "linux_boot_option": get_linux_boot_option_for_gpu(lg),
            "verification_sources": sources,
        })
        seen_bdfs.add(lg["pci_bdf"].lower())

    if info["gpus"]:
        chosen = next((g for g in info["gpus"] if g["supported"]), info["gpus"][0])
        info["gpu_detected"] = bool(chosen["board_id_hex"] and chosen["subsystem_id_hex"])
        for k in (
            "gpu_name", "gpu_uuid", "pci_bdf", "board_id_hex", "subsystem_id_hex",
            "subsystem_alt_hex", "nvml_subsystem_id_hex", "subsystem_mismatch",
            "segment_hex", "bus_hex", "device_hex", "function_hex", "die_name",
            "chip_id_hex", "is_ada", "is_mobile", "support_tier", "vram_mib", "vram_min_hex",
            "vram_max_hex", "vbios_version", "power_default_w", "power_min_w",
            "power_max_w", "bound_driver", "linux_boot_option", "verification_sources",
        ):
            if k in chosen:
                info[k] = chosen[k]

    if sys.platform.startswith("win"):
        esps = _detect_windows_esp_win32()
        if esps:
            ps_cmd = (
                "$sb = try { [bool](Confirm-SecureBootUEFI) } catch { $null }; "
                "$bl = try { $v = Get-BitLockerVolume -MountPoint 'C:' -ErrorAction Stop; ($v.ProtectionStatus -eq 'On' -or $v.VolumeStatus -ne 'FullyDecrypted') } catch { $null }; "
                "[PSCustomObject]@{ SecureBoot=$sb; BitLocker=$bl } | ConvertTo-Json -Compress"
            )
            ps_timeout = 4
        else:
            ps_cmd = (
                "$bootDisks = @(Get-Disk | Where-Object { $_.IsBoot -eq $true -or $_.IsSystem -eq $true } | Select-Object -ExpandProperty Number); "
                "$esps = @(Get-Partition | Where-Object { $_.GptType -eq '{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}' } | "
                "Select-Object DiskNumber, PartitionNumber, Guid, @{N='OnBootDisk';E={$bootDisks -contains $_.DiskNumber}}); "
                "$sb = try { [bool](Confirm-SecureBootUEFI) } catch { $null }; "
                "$bl = try { $v = Get-BitLockerVolume -MountPoint 'C:' -ErrorAction Stop; ($v.ProtectionStatus -eq 'On' -or $v.VolumeStatus -ne 'FullyDecrypted') } catch { $null }; "
                "[PSCustomObject]@{ Esps=$esps; SecureBoot=$sb; BitLocker=$bl } | ConvertTo-Json -Compress -Depth 4"
            )
            ps_timeout = 6
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=ps_timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and res.stdout.strip():
                payload = json.loads(res.stdout.strip())
                info["secure_boot_enabled"] = payload.get("SecureBoot")
                info["bitlocker_protection_on"] = payload.get("BitLocker")
                if not esps:
                    ps_esps = payload.get("Esps") or []
                    if isinstance(ps_esps, dict):
                        ps_esps = [ps_esps]
                    esps = ps_esps
        except Exception:
            pass

        info["esp_candidates"] = esps
        boot_esps = [e for e in esps if e.get("OnBootDisk") and e.get("Guid")]
        if len(boot_esps) == 1:
            chosen_esp = boot_esps[0]
        elif len(esps) == 1 and esps[0].get("Guid"):
            chosen_esp = esps[0]
        else:
            chosen_esp = boot_esps[0] if boot_esps else (esps[0] if esps else None)
            if len(esps) > 1:
                info["esp_ambiguous"] = True
        if chosen_esp and chosen_esp.get("Guid"):
            info["esp_guid"] = str(chosen_esp["Guid"])
            info["esp_part_num"] = int(chosen_esp.get("PartitionNumber") or 0)
            info["esp_disk_part"] = f"Disk {chosen_esp.get('DiskNumber')}, Part {chosen_esp.get('PartitionNumber')}"
        else:
            info["esp_guid"] = "AUTO"
            info["esp_part_num"] = 0
            info["esp_disk_part"] = "AUTO (UEFI scan)" 

    return info


def get_live_cli_verification_command() -> str:
    """Return the exact transparent CLI command string displayed to the user in the UI."""
    return (
        'nvidia-smi --query-gpu=index,name,uuid,pci.bus_id,pci.device_id,pci.sub_device_id,'
        'memory.total,vbios_version,power.default_limit,power.max_limit --format=csv,noheader,nounits'
    )


def run_live_cli_verification(log_fn: Callable[[str], None] = print) -> dict[str, Any]:
    """Execute the transparent nvidia-smi and Windows PowerShell hardware queries and print raw + parsed output."""
    smi_cmd_str = get_live_cli_verification_command()
    log_fn("=" * 76)
    log_fn(f"[CLI CHECK 1/2 | v{APP_VERSION}] $ {smi_cmd_str}")
    smi_exe = (
        r"C:\Windows\System32\nvidia-smi.exe"
        if sys.platform.startswith("win") and Path(r"C:\Windows\System32\nvidia-smi.exe").exists()
        else (shutil.which("nvidia-smi") or "nvidia-smi")
    )
    smi_args = [
        smi_exe,
        "--query-gpu=index,name,uuid,pci.bus_id,pci.device_id,pci.sub_device_id,memory.total,vbios_version,power.default_limit,power.max_limit",
        "--format=csv,noheader,nounits",
    ]
    parsed_gpus: list[dict[str, Any]] = []
    raw_smi = ""
    try:
        res = subprocess.run(
            smi_args,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw_smi = (res.stdout or res.stderr).strip()
        log_fn(raw_smi if raw_smi else "(empty output)")
        if res.returncode == 0 and res.stdout.strip():
            pnp_gpus_cli = _query_windows_pnp_gpus()
            linux_pci_cli = _query_linux_pci_gpus()
            for line in res.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 10:
                    idx_s, name_s, uuid_s, bdf_s, dev_hex, sub_hex, vram_s, vbios_s, pdef_s, pmax_s = parts[:10]
                    dev32 = int(dev_hex, 16)
                    dev16 = (dev32 >> 16) & 0xFFFF
                    board_hex = f"0x{dev32:08x}"
                    nvml_sub_low = sub_hex.lower() if sub_hex.lower().startswith("0x") else f"0x{sub_hex.lower()}"
                    _, dom_i, bus_i, dev_i, func_i = _normalize_pci_bdf(bdf_s)
                    eff_sub, alt_sub, sub_mis, _extra, _drv = _reconcile_gpu_subsystem_from_os_pci(
                        dom_i, bus_i, dev_i, func_i, board_hex, nvml_sub_low, pnp_gpus_cli, linux_pci_cli
                    )
                    name_s = _enrich_generic_gpu_name(name_s, dev16)
                    cls = classify_pci_device(dev16, name_s)
                    vram_mib = int(float(vram_s))
                    low = max(1024, (vram_mib - 1024) & ~0xF)
                    high = (vram_mib + 1024 + 0xF) & ~0xF
                    parsed_row = {
                        "index": idx_s,
                        "name": name_s,
                        "uuid": uuid_s,
                        "pci_bdf": bdf_s,
                        "GU_BOARD_ID": f"{board_hex}U",
                        "GU_BOARD_SUBSYSTEM": f"{eff_sub}U",
                        "GU_BOARD_SUBSYSTEM_ALT": f"{alt_sub}U",
                        "subsystem_mismatch": sub_mis,
                        "die": cls["die_name"],
                        "GU_BOARD_CHIP": f"0x{cls['chip_id']:08x}U" if cls["chip_id"] else "UNSUPPORTED",
                        "vram_mib": vram_mib,
                        "GU_VRAM_MIN_MIB": f"0x{low:x}U",
                        "GU_VRAM_MAX_MIB": f"0x{high:x}U",
                        "vbios": vbios_s,
                        "power_default_w": pdef_s,
                        "power_max_w": pmax_s,
                    }
                    parsed_gpus.append(parsed_row)
                    sub_note = f" (PCI.sys hardware 0x2C overrides nvidia-smi {nvml_sub_low})" if sub_mis else ""
                    log_fn(
                        f"  -> [GPU #{idx_s}] {name_s} | UUID={uuid_s}\n"
                        f"     BDF={bdf_s} | GU_BOARD_ID={parsed_row['GU_BOARD_ID']} | GU_BOARD_SUBSYSTEM={parsed_row['GU_BOARD_SUBSYSTEM']}{sub_note}\n"
                        f"     Die={parsed_row['die']} | GU_BOARD_CHIP={parsed_row['GU_BOARD_CHIP']} | "
                        f"VRAM={vram_mib} MiB [{parsed_row['GU_VRAM_MIN_MIB']}..{parsed_row['GU_VRAM_MAX_MIB']}] | "
                        f"VBIOS={vbios_s} | Power={pdef_s}W / Max {pmax_s}W"
                    )
    except Exception as exc:
        log_fn(f"[WARN] nvidia-smi execution error: {exc}")

    raw_ps = ""
    if sys.platform.startswith("win"):
        log_fn("-" * 76)
        win32_esps = _detect_windows_esp_win32()
        if win32_esps:
            lines_esp = [
                f"DiskNumber={e.get('DiskNumber')} PartitionNumber={e.get('PartitionNumber')} Guid={e.get('Guid')} OnBootDisk={e.get('OnBootDisk')}"
                for e in win32_esps
            ]
            raw_ps = "\n".join(lines_esp)
            log_fn(f"[CLI CHECK 2/2 | v{APP_VERSION}] Win32 IOCTL_DISK_GET_DRIVE_LAYOUT_EX / Partition Scan:")
            log_fn(raw_ps)
        else:
            ps_query = (
                "Get-Partition | Where-Object { $_.GptType -eq '{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}' } | "
                "Select-Object DiskNumber, PartitionNumber, Guid"
            )
            log_fn(f"[CLI CHECK 2/2] PS> {ps_query}")
            try:
                res_ps = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_query],
                    capture_output=True,
                    text=True,
                    timeout=6,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                raw_ps = (res_ps.stdout or res_ps.stderr).strip()
                log_fn(raw_ps if raw_ps else "(no GPT EFI System Partition found; AUTO UEFI scan will be used)")
            except Exception as exc:
                log_fn(f"[INFO] PowerShell Get-Partition unavailable ({exc}); AUTO UEFI ESP scan enabled.")
    log_fn("=" * 76)
    return {"command": smi_cmd_str, "raw_smi": raw_smi, "raw_ps": raw_ps, "gpus": parsed_gpus}


_STORAGE_BUS_TYPE_MAP: dict[str, str] = {
    "1": "SCSI",
    "2": "ATAPI",
    "3": "ATA",
    "7": "USB",
    "8": "RAID",
    "11": "SATA",
    "12": "SD",
    "13": "MMC",
    "14": "VIRTUAL",
    "15": "FILEBACKEDVIRTUAL",
    "16": "SPACES",
    "17": "NVME",
    "BUSTYPEUSB": "USB",
    "BUSTYPESD": "SD",
    "BUSTYPEMMC": "MMC",
    "USB": "USB",
    "SD": "SD",
    "MMC": "MMC",
}

_FAT_FILESYSTEMS: set[str] = {"FAT32", "FAT", "FAT16", "FAT12", "VFAT"}


def _normalize_bus_type(raw_bus: Any) -> str:
    if raw_bus is None:
        return ""
    s = str(raw_bus).strip().upper()
    return _STORAGE_BUS_TYPE_MAP.get(s, s)


def _normalize_drive_type(raw_dt: Any) -> str:
    if raw_dt is None:
        return ""
    s = str(raw_dt).strip().upper()
    if s in ("2", "REMOVABLE", "REMOVABLE DISK", "REMOVABLE MEDIA"):
        return "Removable"
    if s in ("3", "FIXED", "LOCAL DISK", "FIXED DISK"):
        return "Fixed"
    return str(raw_dt).strip()


def _normalize_filesystem(raw_fs: Any) -> tuple[str, bool]:
    fs = str(raw_fs or "").strip().upper() or "RAW"
    return fs, (fs in _FAT_FILESYSTEMS)


def _format_usb_drive_entry(
    dl: str,
    label: str,
    fs: str,
    dtype: str,
    bus_type: str,
    size_gb: float,
    unique_id: str = "",
    disk_number: int = -1,
) -> dict[str, Any]:
    norm_fs, is_fat32 = _normalize_filesystem(fs)
    clean_label = (label or "").strip() or "USB_DRIVE"
    tag = bus_type or dtype or "USB"
    fs_badge = norm_fs if is_fat32 else f"{norm_fs} - NEED FAT32"
    return {
        "letter": f"{dl}:\\",
        "label": clean_label,
        "filesystem": norm_fs,
        "drive_type": dtype or "Removable",
        "bus_type": bus_type,
        "unique_id": unique_id,
        "disk_number": disk_number,
        "size_gb": size_gb,
        "is_fat32": is_fat32,
        "display": f"{dl}:\\ [{clean_label} | {fs_badge} | {size_gb} GB | {tag}]",
    }


def _is_windows_system_or_esp_root(root_path: Path) -> bool:
    """Return True if root_path contains a Windows installation or the Windows EFI Boot Manager."""
    try:
        if (root_path / "Windows" / "System32").exists():
            return True
        if (root_path / "EFI" / "Microsoft" / "Boot" / "bootmgfw.efi").exists():
            return True
    except Exception:
        pass
    return False


def _extract_c_string(buf: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(buf):
        return ""
    end = buf.find(b"\x00", offset)
    raw = buf[offset:] if end < 0 else buf[offset:end]
    return raw.decode("ascii", errors="ignore").strip()


_INVALID_HANDLE_VALUES: tuple[Any, ...] = (
    None,
    0,
    -1,
    0xFFFFFFFF,
    0xFFFFFFFFFFFFFFFF,
    ctypes.c_void_p(-1).value,
)


def _configure_kernel32_win32(kernel32: Any) -> Any:
    """Set explicit 64-bit-safe argtypes/restype on real Win32 kernel32 functions so HANDLE / PVOID
    values (especially FindFirstVolumeW heap pointers >4 GiB and CreateFileW handles) are never
    truncated to 32-bit c_int on win-amd64, while remaining transparent to unit-test mocks."""
    cfunc_base = getattr(ctypes, "_CFuncPtr", None)
    if cfunc_base is None:
        return kernel32
    specs: tuple[tuple[str, list[Any], Any], ...] = (
        ("CreateFileW", [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p], ctypes.c_void_p),
        ("DeviceIoControl", [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p], ctypes.c_int),
        ("CloseHandle", [ctypes.c_void_p], ctypes.c_int),
        ("FindFirstVolumeW", [ctypes.c_wchar_p, ctypes.c_uint32], ctypes.c_void_p),
        ("FindNextVolumeW", [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32], ctypes.c_int),
        ("FindVolumeClose", [ctypes.c_void_p], ctypes.c_int),
        ("SetErrorMode", [ctypes.c_uint32], ctypes.c_uint32),
        ("GetLogicalDrives", [], ctypes.c_uint32),
        ("GetDriveTypeW", [ctypes.c_wchar_p], ctypes.c_uint32),
        ("GetVolumeNameForVolumeMountPointW", [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32], ctypes.c_int),
        ("GetVolumeInformationW", [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32], ctypes.c_int),
        ("GetDiskFreeSpaceExW", [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
        ("WaitForSingleObject", [ctypes.c_void_p, ctypes.c_uint32], ctypes.c_uint32),
        ("GetExitCodeProcess", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)], ctypes.c_int),
    )
    for fname, argtypes, restype in specs:
        try:
            fn = getattr(kernel32, fname, None)
            if fn is not None and isinstance(fn, cfunc_base):
                fn.argtypes = argtypes
                fn.restype = restype
        except Exception:
            pass
    return kernel32


def _query_win32_device_storage_info(device_path: str, kernel32: Any) -> dict[str, Any]:
    """Query STORAGE_DEVICE_NUMBER and STORAGE_DEVICE_DESCRIPTOR via DeviceIoControl with dwDesiredAccess=0 (no Admin needed)."""
    _configure_kernel32_win32(kernel32)
    info: dict[str, Any] = {
        "disk_number": -1,
        "partition_number": -1,
        "removable_media": False,
        "bus_type": "",
        "hw_model": "",
    }
    FILE_SHARE_RW = 0x00000001 | 0x00000002
    OPEN_EXISTING = 3
    IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080
    IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400

    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(device_path),
        0,  # dwDesiredAccess = 0 works without Administrator rights
        FILE_SHARE_RW,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle in _INVALID_HANDLE_VALUES:
        return info
    try:
        num_buf = ctypes.create_string_buffer(16)
        bytes_ret = ctypes.c_uint32(0)
        ok_num = kernel32.DeviceIoControl(
            handle,
            IOCTL_STORAGE_GET_DEVICE_NUMBER,
            None,
            0,
            num_buf,
            ctypes.sizeof(num_buf),
            ctypes.byref(bytes_ret),
            None,
        )
        if ok_num and bytes_ret.value >= 12:
            _dev_type, disk_num, part_num = struct.unpack_from("<III", num_buf.raw, 0)
            if disk_num != 0xFFFFFFFF:
                info["disk_number"] = int(disk_num)
            if part_num != 0xFFFFFFFF:
                info["partition_number"] = int(part_num)

        query_in = ctypes.create_string_buffer(struct.pack("<II4B", 0, 0, 0, 0, 0, 0), 12)
        desc_buf = ctypes.create_string_buffer(1024)
        bytes_ret = ctypes.c_uint32(0)
        ok_prop = kernel32.DeviceIoControl(
            handle,
            IOCTL_STORAGE_QUERY_PROPERTY,
            query_in,
            12,
            desc_buf,
            ctypes.sizeof(desc_buf),
            ctypes.byref(bytes_ret),
            None,
        )
        if ok_prop and bytes_ret.value >= 32:
            raw = desc_buf.raw[: bytes_ret.value]
            info["removable_media"] = bool(raw[10])
            vendor_off, prod_off, _rev_off, _ser_off, bus_code = struct.unpack_from("<IIIII", raw, 12)
            info["bus_type"] = _normalize_bus_type(bus_code)
            vendor = _extract_c_string(raw, vendor_off)
            product = _extract_c_string(raw, prod_off)
            hw_model = f"{vendor} {product}".strip()
            if hw_model:
                info["hw_model"] = hw_model
    except Exception:
        pass
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass
    return info


_ESP_TYPE_GUID_LE: bytes = b"\x28\x73\x2a\xc1\x1f\xf8\xd2\x11\xba\x4b\x00\xa0\xc9\x3e\xc9\x3b"


def _packed_bytes_to_guid_str(raw16: bytes) -> str:
    """Convert a 16-byte mixed-endian Microsoft/UEFI GUID buffer into '{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}'."""
    if len(raw16) != 16 or raw16 == b"\x00" * 16:
        return ""
    d1, d2, d3, *d4 = struct.unpack("<IHH8B", raw16)
    tail = "".join(f"{b:02x}" for b in d4[2:])
    return f"{{{d1:08x}-{d2:04x}-{d3:04x}-{d4[0]:02x}{d4[1]:02x}-{tail}}}"


def _query_win32_volume_esp_info(vol_device_path: str, kernel32: Any, boot_disk_num: int) -> dict[str, Any] | None:
    """Query IOCTL_DISK_GET_PARTITION_INFO_EX (0x00070048, FILE_ANY_ACCESS) and IOCTL_STORAGE_GET_DEVICE_NUMBER
    on a volume handle (with dwDesiredAccess=0, no Admin rights needed) to check if it is a GPT EFI System Partition."""
    _configure_kernel32_win32(kernel32)
    FILE_SHARE_RW = 0x00000001 | 0x00000002
    OPEN_EXISTING = 3
    IOCTL_DISK_GET_PARTITION_INFO_EX = 0x00070048
    IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080

    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(vol_device_path),
        0,
        FILE_SHARE_RW,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle in _INVALID_HANDLE_VALUES:
        return None
    try:
        pbuf = ctypes.create_string_buffer(256)
        bytes_ret = ctypes.c_uint32(0)
        ok_part = kernel32.DeviceIoControl(
            handle,
            IOCTL_DISK_GET_PARTITION_INFO_EX,
            None,
            0,
            pbuf,
            ctypes.sizeof(pbuf),
            ctypes.byref(bytes_ret),
            None,
        )
        if not ok_part or bytes_ret.value < 64:
            return None
        raw = pbuf.raw[: bytes_ret.value]
        part_style = struct.unpack_from("<I", raw, 0)[0]
        if part_style != 1:  # 1 == PARTITION_STYLE_GPT
            return None
        part_num = int(struct.unpack_from("<I", raw, 24)[0])
        part_type = raw[32:48]
        if part_type != _ESP_TYPE_GUID_LE:
            return None
        guid_str = _packed_bytes_to_guid_str(raw[48:64])
        if not guid_str:
            return None

        disk_num = -1
        nbuf = ctypes.create_string_buffer(16)
        nret = ctypes.c_uint32(0)
        if kernel32.DeviceIoControl(
            handle,
            IOCTL_STORAGE_GET_DEVICE_NUMBER,
            None,
            0,
            nbuf,
            ctypes.sizeof(nbuf),
            ctypes.byref(nret),
            None,
        ) and nret.value >= 12:
            _dt, dnum, _pnum = struct.unpack_from("<III", nbuf.raw, 0)
            if dnum != 0xFFFFFFFF:
                disk_num = int(dnum)

        on_boot = (disk_num == boot_disk_num) if boot_disk_num >= 0 else (disk_num == 0)
        return {
            "DiskNumber": disk_num if disk_num >= 0 else 0,
            "PartitionNumber": part_num,
            "Guid": guid_str,
            "OnBootDisk": bool(on_boot),
        }
    except Exception:
        return None
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def _query_win32_volume_partition_info(vol_device_path: str, kernel32: Any) -> dict[str, Any]:
    """Query GPT/MBR partition info (size, GUID, ESP type, disk/partition number, bus type)
    on a volume handle using dwDesiredAccess=0 (works without Administrator rights)."""
    _configure_kernel32_win32(kernel32)
    storage = _query_win32_device_storage_info(vol_device_path, kernel32)
    info: dict[str, Any] = {
        "disk_number": int(storage.get("disk_number", -1)),
        "partition_number": int(storage.get("partition_number", -1)),
        "removable_media": bool(storage.get("removable_media", False)),
        "bus_type": str(storage.get("bus_type") or ""),
        "partition_style": -1,
        "size_bytes": 0,
        "is_esp": False,
        "guid": "",
        "gpt_type": "",
    }
    FILE_SHARE_RW = 0x00000001 | 0x00000002
    OPEN_EXISTING = 3
    IOCTL_DISK_GET_PARTITION_INFO_EX = 0x00070048

    handle = kernel32.CreateFileW(
        ctypes.c_wchar_p(vol_device_path),
        0,
        FILE_SHARE_RW,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle in _INVALID_HANDLE_VALUES:
        return info
    try:
        pbuf = ctypes.create_string_buffer(256)
        bytes_ret = ctypes.c_uint32(0)
        ok_part = kernel32.DeviceIoControl(
            handle,
            IOCTL_DISK_GET_PARTITION_INFO_EX,
            None,
            0,
            pbuf,
            ctypes.sizeof(pbuf),
            ctypes.byref(bytes_ret),
            None,
        )
        if ok_part and bytes_ret.value >= 32:
            raw = pbuf.raw[: bytes_ret.value]
            part_style = int(struct.unpack_from("<I", raw, 0)[0])
            info["partition_style"] = part_style
            info["size_bytes"] = int(struct.unpack_from("<Q", raw, 16)[0])
            part_num = int(struct.unpack_from("<I", raw, 24)[0])
            if part_num > 0:
                info["partition_number"] = part_num
            if part_style == 1 and len(raw) >= 64:  # PARTITION_STYLE_GPT
                part_type = raw[32:48]
                info["gpt_type"] = _packed_bytes_to_guid_str(part_type)
                info["is_esp"] = bool(part_type == _ESP_TYPE_GUID_LE)
                info["guid"] = _packed_bytes_to_guid_str(raw[48:64])
    except Exception:
        pass
    finally:
        try:
            kernel32.CloseHandle(handle)
        except Exception:
            pass
    return info


def _detect_windows_esp_win32() -> list[dict[str, Any]]:
    """Fast (<1ms), zero-PowerShell, zero-Admin Win32 IOCTL detection of GPT EFI System Partitions.
    Uses IOCTL_DISK_GET_DRIVE_LAYOUT_EX (0x00070050, FILE_ANY_ACCESS) on PhysicalDrive0..15,
    falling back to FindFirstVolumeW/FindNextVolumeW + IOCTL_DISK_GET_PARTITION_INFO_EX (0x00070048)
    and mountvol.exe volume enumeration."""
    candidates: list[dict[str, Any]] = []
    seen_guids: set[str] = set()
    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "kernel32"):
        return candidates

    kernel32 = _configure_kernel32_win32(windll.kernel32)
    FILE_SHARE_RW = 0x00000001 | 0x00000002
    OPEN_EXISTING = 3
    IOCTL_DISK_GET_DRIVE_LAYOUT_EX = 0x00070050

    try:
        old_err_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    except Exception:
        old_err_mode = 0

    try:
        sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/:").upper() or "C"
        c_info = _query_win32_device_storage_info(f"\\\\.\\{sys_drive}:", kernel32)
        boot_disk_num = int(c_info.get("disk_number", -1))

        disk_order: list[int] = []
        if boot_disk_num >= 0:
            disk_order.append(boot_disk_num)
        for d in range(16):
            if d not in disk_order:
                disk_order.append(d)

        # Layer 1A: PhysicalDriveN layout table via IOCTL_DISK_GET_DRIVE_LAYOUT_EX (FILE_ANY_ACCESS)
        for dnum in disk_order:
            handle = kernel32.CreateFileW(
                ctypes.c_wchar_p(f"\\\\.\\PhysicalDrive{dnum}"),
                0,
                FILE_SHARE_RW,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle in _INVALID_HANDLE_VALUES:
                continue
            try:
                lbuf = ctypes.create_string_buffer(16384)
                bytes_ret = ctypes.c_uint32(0)
                ok = kernel32.DeviceIoControl(
                    handle,
                    IOCTL_DISK_GET_DRIVE_LAYOUT_EX,
                    None,
                    0,
                    lbuf,
                    ctypes.sizeof(lbuf),
                    ctypes.byref(bytes_ret),
                    None,
                )
                if not ok or bytes_ret.value < 48:
                    continue
                raw = lbuf.raw[: bytes_ret.value]
                part_style, part_count = struct.unpack_from("<II", raw, 0)
                if part_style != 1:  # 1 == PARTITION_STYLE_GPT
                    continue
                max_entries = min(int(part_count), (len(raw) - 48) // 144)
                for idx in range(max_entries):
                    off = 48 + idx * 144
                    entry_style = struct.unpack_from("<I", raw, off)[0]
                    if entry_style != 1:
                        continue
                    part_num = int(struct.unpack_from("<I", raw, off + 24)[0])
                    part_type = raw[off + 32 : off + 48]
                    if part_type != _ESP_TYPE_GUID_LE:
                        continue
                    guid_str = _packed_bytes_to_guid_str(raw[off + 48 : off + 64])
                    if guid_str and guid_str.lower() not in seen_guids:
                        seen_guids.add(guid_str.lower())
                        on_boot = (dnum == boot_disk_num) if boot_disk_num >= 0 else (dnum == 0)
                        candidates.append({
                            "DiskNumber": dnum,
                            "PartitionNumber": part_num,
                            "Guid": guid_str,
                            "OnBootDisk": bool(on_boot),
                        })
            except Exception:
                pass
            finally:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass

        # Layer 1B: FindFirstVolumeW / FindNextVolumeW + IOCTL_DISK_GET_PARTITION_INFO_EX (FILE_ANY_ACCESS)
        if not candidates:
            vbuf = ctypes.create_unicode_buffer(261)
            find_handle = kernel32.FindFirstVolumeW(vbuf, 260)
            if find_handle not in _INVALID_HANDLE_VALUES:
                try:
                    while True:
                        vol_str = (vbuf.value or "").strip().rstrip("\\")
                        if vol_str.startswith("\\?\Volume"):
                            cand = _query_win32_volume_esp_info(vol_str, kernel32, boot_disk_num)
                            if cand and cand["Guid"].lower() not in seen_guids:
                                seen_guids.add(cand["Guid"].lower())
                                candidates.append(cand)
                        if not kernel32.FindNextVolumeW(find_handle, vbuf, 260):
                            break
                finally:
                    try:
                        kernel32.FindVolumeClose(find_handle)
                    except Exception:
                        pass

        # Layer 1C: mountvol.exe volume enumeration + IOCTL_DISK_GET_PARTITION_INFO_EX
        if not candidates:
            mountvol_exe = r"C:\Windows\System32\mountvol.exe"
            if not Path(mountvol_exe).exists():
                mountvol_exe = shutil.which("mountvol") or "mountvol"
            res_mv = subprocess.run(
                [mountvol_exe],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res_mv.returncode == 0 and res_mv.stdout:
                for m in re.finditer(r"(\\\?\\Volume\{[0-9a-fA-F\-]+\})", res_mv.stdout):
                    vol_str = m.group(1).rstrip("\\")
                    cand = _query_win32_volume_esp_info(vol_str, kernel32, boot_disk_num)
                    if cand and cand["Guid"].lower() not in seen_guids:
                        seen_guids.add(cand["Guid"].lower())
                        candidates.append(cand)
    except Exception:
        pass
    finally:
        try:
            kernel32.SetErrorMode(old_err_mode)
        except Exception:
            pass

    return candidates


def _list_usb_drives_win32() -> tuple[list[dict[str, Any]], bool]:
    """Fast (<1ms), zero-PowerShell, zero-Admin Win32 API enumeration of removable / USB / SD / FAT32 volumes.
    Returns (drives, needs_ps_fallback)."""
    drives: list[dict[str, Any]] = []
    needs_ps_fallback = False
    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "kernel32"):
        return drives, True

    kernel32 = _configure_kernel32_win32(windll.kernel32)
    try:
        old_err_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    except Exception:
        old_err_mode = 0

    try:
        bitmask = int(kernel32.GetLogicalDrives())
        if bitmask <= 0:
            return drives, True

        sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/:").upper() or "C"
        c_info = _query_win32_device_storage_info(f"\\\\.\\{sys_drive}:", kernel32)
        boot_disk_num = c_info.get("disk_number", -1)

        for i in range(26):
            if not (bitmask & (1 << i)):
                continue
            dl = chr(ord("A") + i)
            if dl in ("C", sys_drive):
                continue
            root_w = f"{dl}:\\"
            dt_code = int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root_w)))
            # 2 = DRIVE_REMOVABLE, 3 = DRIVE_FIXED
            if dt_code not in (2, 3):
                continue

            st_info = _query_win32_device_storage_info(f"\\\\.\\{dl}:", kernel32)
            disk_num = st_info.get("disk_number", -1)
            bus_type = st_info.get("bus_type", "")
            removable_media = bool(st_info.get("removable_media", False))

            if not bus_type and disk_num >= 0:
                phys_info = _query_win32_device_storage_info(f"\\\\.\\PhysicalDrive{disk_num}", kernel32)
                bus_type = phys_info.get("bus_type", "")
                removable_media = removable_media or bool(phys_info.get("removable_media", False))
                if not st_info.get("hw_model") and phys_info.get("hw_model"):
                    st_info["hw_model"] = phys_info["hw_model"]

            # Skip legacy A:/B: floppy controllers unless backed by USB/SD/MMC bus
            if dl in ("A", "B") and bus_type not in ("USB", "SD", "MMC"):
                continue

            dtype = "Removable" if (dt_code == 2 or removable_media) else "Fixed"

            vol_buf = ctypes.create_unicode_buffer(261)
            fs_buf = ctypes.create_unicode_buffer(261)
            serial = ctypes.c_uint32(0)
            max_comp = ctypes.c_uint32(0)
            fs_flags = ctypes.c_uint32(0)
            vol_ok = bool(
                kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root_w),
                    vol_buf,
                    261,
                    ctypes.byref(serial),
                    ctypes.byref(max_comp),
                    ctypes.byref(fs_flags),
                    fs_buf,
                    261,
                )
            )
            total_bytes = ctypes.c_ulonglong(0)
            space_ok = bool(
                kernel32.GetDiskFreeSpaceExW(
                    ctypes.c_wchar_p(root_w),
                    None,
                    ctypes.byref(total_bytes),
                    None,
                )
            )
            if not vol_ok and not space_ok:
                # Empty multi-slot USB card reader drive letter with no media inserted
                continue

            fs_raw = fs_buf.value if vol_ok else "RAW"
            norm_fs, is_fat32 = _normalize_filesystem(fs_raw)
            size_gb = round(total_bytes.value / (1024**3), 1) if space_ok else 0.0

            is_usb_bus = bus_type in ("USB", "SD", "MMC")
            is_removable = dtype == "Removable"

            # Exclude internal boot disk partitions unless explicitly removable or on USB/SD/MMC bus
            if disk_num >= 0 and disk_num == boot_disk_num and not (is_usb_bus or is_removable):
                continue

            root_path = Path(root_w)
            if _is_windows_system_or_esp_root(root_path):
                continue

            # Accept if:
            # 1) Removable drive (GetDriveTypeW == DRIVE_REMOVABLE or STORAGE_DEVICE_DESCRIPTOR.RemovableMedia), OR
            # 2) USB / SD / MMC bus via IOCTL_STORAGE_QUERY_PROPERTY, OR
            # 3) Non-system, non-ESP mounted FAT32 volume (covers UASP / USB-to-NVMe / USB-to-SCSI bridge sticks)
            if not (is_removable or is_usb_bus or is_fat32):
                if dt_code == 3 and not bus_type:
                    needs_ps_fallback = True
                continue

            effective_bus = bus_type if bus_type else ("USB" if (is_removable or is_fat32) else "")
            label = (vol_buf.value.strip() if vol_ok else "") or st_info.get("hw_model") or "USB_DRIVE"
            drives.append(
                _format_usb_drive_entry(
                    dl=dl,
                    label=label,
                    fs=norm_fs,
                    dtype=dtype,
                    bus_type=effective_bus,
                    size_gb=size_gb,
                    unique_id=f"SERIAL:{serial.value:08X}" if serial.value else "",
                    disk_number=disk_num,
                )
            )
    except Exception:
        return drives, True
    finally:
        try:
            kernel32.SetErrorMode(old_err_mode)
        except Exception:
            pass

    return drives, (needs_ps_fallback or len(drives) == 0)


def _list_usb_drives_powershell() -> list[dict[str, Any]]:
    """PowerShell / CIM fallback for enumerating USB / SD / Removable / FAT32 drives on Windows."""
    drives: list[dict[str, Any]] = []
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$vols = @(Get-Volume -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter -ne $null }); "
        "if ($vols.Count -gt 0) { "
        "  $vols | ForEach-Object { "
        "    $v = $_; "
        "    $dl = ([string]$v.DriveLetter).Trim(' ', [char]0); "
        "    if ($dl -match '^[A-BD-Za-bd-z]$') { "
        "      $p = @(Get-Partition -DriveLetter $dl -ErrorAction SilentlyContinue) | Select-Object -First 1; "
        "      $d = if ($p -and $null -ne $p.DiskNumber) { Get-Disk -Number $p.DiskNumber -ErrorAction SilentlyContinue } else { $null }; "
        "      [PSCustomObject]@{ "
        "        DriveLetter=$dl; Label=[string]$v.FileSystemLabel; FileSystem=[string]$v.FileSystem; "
        "        DriveType=if($null -ne $v.DriveType){$v.DriveType.ToString()}else{''}; Size=$v.Size; UniqueId=[string]$v.UniqueId; "
        "        BusType=if($d -and $null -ne $d.BusType){$d.BusType.ToString()}else{''}; "
        "        IsBoot=if($d){[bool]$d.IsBoot}else{$false}; "
        "        IsSystem=if($d){[bool]$d.IsSystem}else{$false}; "
        "        DiskNumber=if($d -and $null -ne $d.Number){[int]$d.Number}elseif($p -and $null -ne $p.DiskNumber){[int]$p.DiskNumber}else{-1} "
        "      } "
        "    } "
        "  } | ConvertTo-Json -Compress "
        "} else { "
        "  Get-CimInstance Win32_LogicalDisk -ErrorAction SilentlyContinue | Where-Object { $_.DeviceID -and $_.DeviceID -notlike 'C*' } | ForEach-Object { "
        "    [PSCustomObject]@{ "
        "      DriveLetter=([string]$_.DeviceID).TrimEnd(':'); Label=[string]$_.VolumeName; FileSystem=[string]$_.FileSystem; "
        "      DriveType=[string]$_.DriveType; Size=$_.Size; UniqueId=[string]$_.VolumeSerialNumber; "
        "      BusType=''; IsBoot=$false; IsSystem=$false; DiskNumber=-1 "
        "    } "
        "  } | ConvertTo-Json -Compress "
        "}"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 and res.stdout and res.stdout.strip():
            raw_out = res.stdout.strip()
            idx_arr = raw_out.find("[")
            idx_obj = raw_out.find("{")
            if idx_arr >= 0 and (idx_obj < 0 or idx_arr < idx_obj):
                raw_out = raw_out[idx_arr:]
            elif idx_obj >= 0:
                raw_out = raw_out[idx_obj:]
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                parsed = [parsed]
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                dl = str(item.get("DriveLetter", "")).strip().rstrip(":\\/").upper()
                if len(dl) != 1 or not dl.isalpha() or dl == "C":
                    continue
                if item.get("IsBoot") or item.get("IsSystem"):
                    continue
                bus_type = _normalize_bus_type(item.get("BusType"))
                dtype = _normalize_drive_type(item.get("DriveType"))
                norm_fs, is_fat32 = _normalize_filesystem(item.get("FileSystem"))
                is_usb_bus = bus_type in ("USB", "SD", "MMC")
                is_removable = dtype == "Removable"
                if not (is_removable or is_usb_bus):
                    if not (is_fat32 and not bus_type and not _is_windows_system_or_esp_root(Path(f"{dl}:\\"))):
                        continue
                size_gb = round((item.get("Size") or 0) / (1024**3), 1)
                label = str(item.get("Label") or "").strip() or "USB_DRIVE"
                drives.append(
                    _format_usb_drive_entry(
                        dl=dl,
                        label=label,
                        fs=norm_fs,
                        dtype=dtype or ("Removable" if is_removable else "Fixed"),
                        bus_type=bus_type or ("USB" if (is_removable or is_fat32) else ""),
                        size_gb=size_gb,
                        unique_id=str(item.get("UniqueId") or ""),
                        disk_number=int(item.get("DiskNumber") if item.get("DiskNumber") is not None else -1),
                    )
                )
    except Exception:
        pass
    return drives


def list_usb_drives() -> list[dict[str, Any]]:
    """Enumerate verified removable USB / SD / FAT32 drives on Windows 10/11 using native Win32 APIs + PowerShell/CIM fallback."""
    if not sys.platform.startswith("win"):
        return []

    win32_drives, run_ps = _list_usb_drives_win32()
    by_letter: dict[str, dict[str, Any]] = {d["letter"].upper(): d for d in win32_drives}

    if run_ps:
        ps_drives = _list_usb_drives_powershell()
        for pd in ps_drives:
            key = pd["letter"].upper()
            if key not in by_letter:
                by_letter[key] = pd
            else:
                existing = by_letter[key]
                if not existing.get("unique_id") and pd.get("unique_id"):
                    existing["unique_id"] = pd["unique_id"]
                if existing.get("disk_number", -1) < 0 and pd.get("disk_number", -1) >= 0:
                    existing["disk_number"] = pd["disk_number"]

    merged = list(by_letter.values())
    merged.sort(key=lambda d: (0 if d.get("is_fat32") else 1, d["letter"]))
    return merged

def _verify_single_usb_drive_root(usb_root: Path) -> dict[str, Any] | None:
    """Directly inspect a single Windows drive root via Win32 APIs as a fallback when general enumeration misses it."""
    if not sys.platform.startswith("win"):
        return None
    raw_drive = usb_root.drive.rstrip(":\\/").upper()
    if len(raw_drive) != 1 or not raw_drive.isalpha():
        norm = re.sub(r"^\\\\\?\\", "", str(usb_root)).rstrip("\\/")
        if len(norm) == 2 and norm[0].isalpha() and norm[1] == ":":
            raw_drive = norm[0].upper()
        else:
            return None

    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/:").upper() or "C"
    if raw_drive in ("C", sys_drive):
        return None

    root_w = f"{raw_drive}:\\"
    root_path = Path(root_w)
    if _is_windows_system_or_esp_root(root_path):
        return None

    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "kernel32"):
        return None
    kernel32 = _configure_kernel32_win32(windll.kernel32)
    try:
        old_err_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    except Exception:
        old_err_mode = 0

    try:
        dt_code = int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root_w)))
        if dt_code not in (2, 3):
            return None

        c_info = _query_win32_device_storage_info(f"\\\\.\\{sys_drive}:", kernel32)
        boot_disk_num = c_info.get("disk_number", -1)

        st_info = _query_win32_device_storage_info(f"\\\\.\\{raw_drive}:", kernel32)
        disk_num = st_info.get("disk_number", -1)
        bus_type = st_info.get("bus_type", "")
        removable_media = bool(st_info.get("removable_media", False))
        if not bus_type and disk_num >= 0:
            phys_info = _query_win32_device_storage_info(f"\\\\.\\PhysicalDrive{disk_num}", kernel32)
            bus_type = phys_info.get("bus_type", "")
            removable_media = removable_media or bool(phys_info.get("removable_media", False))
            if not st_info.get("hw_model") and phys_info.get("hw_model"):
                st_info["hw_model"] = phys_info["hw_model"]

        vol_buf = ctypes.create_unicode_buffer(261)
        fs_buf = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_uint32(0)
        max_comp = ctypes.c_uint32(0)
        fs_flags = ctypes.c_uint32(0)
        vol_ok = bool(
            kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root_w),
                vol_buf,
                261,
                ctypes.byref(serial),
                ctypes.byref(max_comp),
                ctypes.byref(fs_flags),
                fs_buf,
                261,
            )
        )
        total_bytes = ctypes.c_ulonglong(0)
        space_ok = bool(
            kernel32.GetDiskFreeSpaceExW(
                ctypes.c_wchar_p(root_w),
                None,
                ctypes.byref(total_bytes),
                None,
            )
        )
        if not vol_ok and not space_ok:
            return None

        dtype = "Removable" if (dt_code == 2 or removable_media) else "Fixed"
        norm_fs, is_fat32 = _normalize_filesystem(fs_buf.value if vol_ok else "RAW")
        is_usb_bus = bus_type in ("USB", "SD", "MMC")
        is_removable = dtype == "Removable"

        if disk_num >= 0 and disk_num == boot_disk_num and not (is_usb_bus or is_removable):
            return None
        if not (is_removable or is_usb_bus or is_fat32):
            return None

        size_gb = round(total_bytes.value / (1024**3), 1) if space_ok else 0.0
        effective_bus = bus_type if bus_type else ("USB" if (is_removable or is_fat32) else "")
        label = (vol_buf.value.strip() if vol_ok else "") or st_info.get("hw_model") or "USB_DRIVE"
        return _format_usb_drive_entry(
            dl=raw_drive,
            label=label,
            fs=norm_fs,
            dtype=dtype,
            bus_type=effective_bus,
            size_gb=size_gb,
            unique_id=f"SERIAL:{serial.value:08X}" if serial.value else "",
            disk_number=disk_num,
        )
    except Exception:
        return None
    finally:
        try:
            kernel32.SetErrorMode(old_err_mode)
        except Exception:
            pass


def _is_reparse_or_symlink(path: Path) -> bool:
    """Check if path is a symlink, junction, or Windows reparse point.
    Return False ONLY when the path does not exist (FileNotFoundError); fail closed (True) on other OSErrors."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    import stat as stat_mod
    if stat_mod.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        return True
    return False


def _ensure_safe_directory_tree(base: Path) -> None:
    curr = base
    while True:
        if _is_reparse_or_symlink(curr):
            raise ValueError(f"Security violation: target or ancestor is a symlink/reparse point: {curr}")
        if curr.parent == curr:
            break
        curr = curr.parent

    if base.exists():
        for sub in ("EFI", "EFI/Boot", "EFI/GPU-UNLOCK", "GPU-UNLOCK", "GPU-UNLOCK/ASSETS"):
            candidate = base / sub
            if _is_reparse_or_symlink(candidate):
                raise ValueError(f"Security violation: {candidate} is a symlink/reparse point")
            if candidate.exists() and candidate.is_dir():
                for child in candidate.iterdir():
                    if _is_reparse_or_symlink(child):
                        raise ValueError(f"Security violation: {child} is a symlink/reparse point")


def _write_verified_file(dest: Path, data: bytes, expected_sha256: str) -> None:
    if _is_reparse_or_symlink(dest):
        raise ValueError(f"Refusing to write through symlink/reparse point: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(dest.parent):
        raise ValueError(f"Refusing to write inside symlink/reparse directory: {dest.parent}")

    fd, tmp_name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".stage", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        mv = memoryview(data)
        chunk_sz = 4 * 1024 * 1024
        with os.fdopen(fd, "wb") as fh:
            for offset in range(0, len(mv), chunk_sz):
                fh.write(mv[offset : offset + chunk_sz])
            fh.flush()
            os.fsync(fh.fileno())

        if dest.exists() and not _is_reparse_or_symlink(dest):
            try:
                os.chmod(dest, 0o666)
            except OSError:
                pass

        last_err: Exception | None = None
        for attempt in range(6):
            try:
                os.replace(tmp_path, dest)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt == 3 and dest.exists() and not _is_reparse_or_symlink(dest):
                    try:
                        os.chmod(dest, 0o666)
                        dest.unlink()
                    except OSError:
                        pass
                time.sleep(0.05 * (attempt + 1))
            except OSError as exc:
                last_err = exc
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if dest.stat().st_size != len(data) or sha256_file(dest) != expected_sha256:
        raise IOError(f"Readback verification failed for {dest}")


def _array_bytes(text: str, label: str) -> bytes:
    marker = f"BINDATA_LABEL_{label}_data[]"
    if text.count(marker) != 1 and label.endswith("_PROD"):
        alt_label = label[:-5]
        alt_marker = f"BINDATA_LABEL_{alt_label}_data[]"
        if text.count(alt_marker) == 1:
            label = alt_label
            marker = alt_marker
    if text.count(marker) != 1:
        raise ValueError(f"missing or duplicate {label}")
    start = text.index(marker)
    window = text[max(0, start - 400) : start]
    compression = re.findall(r"COMPRESSION: (YES|NO)", window)
    sizes = re.findall(r"DATA SIZE \(bytes\): (\d+)", window)
    expected = int(sizes[-1])
    compressed = compression[-1] == "YES"
    declaration = re.match(re.escape(marker) + r"\s*=\s*\{([^}]*)\};", text[start:], re.S)
    if not declaration:
        raise ValueError("malformed byte-array declaration")
    tokens = declaration[1].strip().rstrip(",").split(",")
    raw = bytes(int(item, 16) for item in tokens)
    if compressed:
        inflater = zlib.decompressobj(-15)
        data = inflater.decompress(raw, expected + 1)
        crc, size = struct.unpack("<II", inflater.unused_data)
        if size != expected or crc != zlib.crc32(data):
            raise ValueError(f"CRC/size mismatch in {label}")
    else:
        data = raw
    if len(data) != expected:
        raise ValueError(f"{label} size mismatch")
    return data


def build_booter_bundle(source_text: str) -> bytes:
    image = _array_bytes(source_text, "IMAGE_PROD")
    header = _array_bytes(source_text, "HEADER_PROD")
    signatures = _array_bytes(source_text, "SIG_PROD")
    patch_loc = _array_bytes(source_text, "PATCH_LOC")
    patch_meta = _array_bytes(source_text, "PATCH_META")
    num_sigs = _array_bytes(source_text, "NUM_SIGS")
    fields = struct.unpack_from("<9I", header, 0)
    loc = struct.unpack("<I", patch_loc)[0]
    _fuse, engine, ucode = struct.unpack("<3I", patch_meta)
    count = struct.unpack("<I", num_sigs)[0]
    hdr = struct.pack(
        "<14I",
        fields[0], fields[1], fields[2], fields[3], fields[4], fields[5], fields[6],
        fields[7], fields[8], loc, ucode, engine, count, len(signatures),
    )
    prefix = struct.pack("<II", 0x314C5442, 1) + hdr + struct.pack("<II", len(image), len(signatures))
    return prefix + image + signatures


BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

NVIDIA_RUN_URLS = (
    "https://download.nvidia.com/XFree86/Linux-x86_64/610.43.03/NVIDIA-Linux-x86_64-610.43.03.run",
    "https://us.download.nvidia.com/XFree86/Linux-x86_64/610.43.03/NVIDIA-Linux-x86_64-610.43.03.run",
)


def _safe_unlink(path: Path) -> None:
    """Remove a file safely on Windows where Defender (MsMpEng.exe) may briefly hold a scan lock."""
    for _ in range(6):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.25)
        except Exception:
            return


def _safe_replace(src: Path, dst: Path) -> None:
    """Atomically replace dst with src, retrying brief Windows Defender file-scan locks (WinError 32)."""
    last_err: Exception | None = None
    for _ in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.25)
    if last_err is not None:
        raise last_err


def _cleanup_stale_part_files(directory: Path) -> None:
    try:
        if directory.is_dir():
            for p in directory.glob("*.part"):
                _safe_unlink(p)
    except Exception:
        pass


def _find_shared_cached_file(filename: str, expected_sha256: str | None, log_fn: Callable[[str], None] | None = None) -> Path | None:
    """Check persistent user cache folders (~/.cache/gpu-tensor-unlock, ~/.cache/gpu-unlock/inputs,
    APP_ROOT, and ~/Downloads) so unpacking a new ZIP or manually downloading an archive reuses it."""
    for cand_dir in (
        CACHE_DIR,
        APP_ROOT,
        Path.home() / ".cache" / "gpu-tensor-unlock",
        Path.home() / ".cache" / "gpu-unlock" / "inputs",
        Path.home() / "Downloads",
    ):
        cand = cand_dir / filename
        try:
            if cand.is_file() and not _is_reparse_or_symlink(cand):
                if expected_sha256 is None or sha256_file(cand) == expected_sha256:
                    if log_fn and cand_dir != CACHE_DIR:
                        log_fn(f"[CACHE] Reusing verified {filename} from {cand_dir}")
                    return cand
        except Exception:
            continue
    return None


def _save_to_shared_cache(src_file: Path, expected_sha256: str | None = None) -> None:
    """Mirror verified large firmware files into ~/.cache/gpu-tensor-unlock for future runs."""
    try:
        shared_dir = Path.home() / ".cache" / "gpu-tensor-unlock"
        shared_dir.mkdir(parents=True, exist_ok=True)
        target = shared_dir / src_file.name
        if not target.exists() and not _is_reparse_or_symlink(shared_dir):
            shutil.copy2(src_file, target)
            if expected_sha256 and sha256_file(target) != expected_sha256:
                _safe_unlink(target)
    except Exception:
        pass


def _curl_download_fallback(url: str, tmp: Path, log_fn: Callable[[str], None], label: str) -> bool:
    """Use system curl (Windows System32/curl.exe with native Schannel TLS) when Python urllib
    is blocked by Cloudflare JA3 fingerprinting or ISP DPI."""
    curl_exe = (
        r"C:\Windows\System32\curl.exe"
        if sys.platform.startswith("win") and Path(r"C:\Windows\System32\curl.exe").exists()
        else (shutil.which("curl.exe") or shutil.which("curl"))
    )
    if not curl_exe:
        return False
    _safe_unlink(tmp)
    log_fn(f"[DOWNLOAD] Fetching {label} via native curl ({Path(curl_exe).name})...")
    res = subprocess.run(
        [
            curl_exe,
            "-fL",
            "--retry",
            "3",
            "--retry-delay",
            "2",
            "--connect-timeout",
            "30",
            "-A",
            BROWSER_USER_AGENT,
            "-o",
            str(tmp),
            url,
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0


def download_verified(url: str, dest: Path, expected_sha256: str | None, log_fn: Callable[[str], None]) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(dest.parent) or _is_reparse_or_symlink(dest):
        raise ValueError(f"Security violation: cache path {dest} is a symlink/reparse point")
    _cleanup_stale_part_files(dest.parent)
    if dest.exists() and dest.stat().st_size > 0 and (expected_sha256 is None or sha256_file(dest) == expected_sha256):
        log_fn(f"[OK] Cached: {dest.name}")
        return dest

    shared_hit = _find_shared_cached_file(dest.name, expected_sha256, log_fn)
    if shared_hit is not None:
        if shared_hit.resolve() == dest.resolve():
            return dest
        try:
            shutil.copy2(shared_hit, dest)
            if expected_sha256 is None or sha256_file(dest) == expected_sha256:
                return dest
        except Exception:
            return shared_hit

    # Never call tempfile.mkstemp() before urlopen(), which leaked an open OS file descriptor (fd)
    # on Windows whenever urlopen() raised an exception and caused WinError 32 on tmp.unlink()!
    tmp = dest.parent / f"{dest.name}.{os.getpid()}.{int(time.monotonic() * 1000)}.part"
    _safe_unlink(tmp)
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_USER_AGENT})
    total_read = 0
    urllib_err: Exception | None = None
    try:
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                content_len = 0
                try:
                    content_len = int(resp.headers.get("Content-Length") or 0)
                except Exception:
                    content_len = 0
                if content_len > 0:
                    log_fn(f"[DOWNLOAD] {dest.name} ({content_len / (1024 * 1024):.1f} MB) ...")
                else:
                    log_fn(f"[DOWNLOAD] {dest.name} ...")
                start_ts = time.monotonic()
                last_log_ts = start_ts
                with tmp.open("wb") as out:
                    while chunk := resp.read(256 * 1024):
                        total_read += len(chunk)
                        if total_read > MAX_DOWNLOAD_BYTES:
                            raise ValueError(f"Download exceeded safety limit of {MAX_DOWNLOAD_BYTES} bytes")
                        out.write(chunk)
                        now = time.monotonic()
                        if (now - last_log_ts) >= 2.0:
                            elapsed = max(0.001, now - start_ts)
                            speed_mb = (total_read / (1024 * 1024)) / elapsed
                            if content_len > 0:
                                pct = (total_read * 100.0) / content_len
                                log_fn(
                                    f"[DOWNLOAD] {dest.name}: {total_read / (1024 * 1024):.1f} / {content_len / (1024 * 1024):.1f} MB "
                                    f"({pct:.0f}%, {speed_mb:.1f} MB/s)"
                                )
                            else:
                                log_fn(f"[DOWNLOAD] {dest.name}: {total_read / (1024 * 1024):.1f} MB ({speed_mb:.1f} MB/s)")
                            last_log_ts = now
                    out.flush()
                    os.fsync(out.fileno())
        except Exception as exc:
            urllib_err = exc
            _safe_unlink(tmp)
            if not _curl_download_fallback(url, tmp, log_fn, dest.name):
                raise urllib_err

        actual = sha256_file(tmp)
        if expected_sha256 is not None and actual != expected_sha256:
            raise ValueError(f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}")
        _safe_replace(tmp, dest)
        _save_to_shared_cache(dest, expected_sha256)
    except Exception:
        _safe_unlink(tmp)
        raise
    log_fn(f"[OK] Verified: {dest.name}")
    return dest


ARCH_PACKAGE_URL = "https://archive.archlinux.org/packages/n/nvidia-utils/nvidia-utils-610.43.03-1-x86_64.pkg.tar.zst"


def _validate_gsp_elf_sections(path: Path, is_turing: bool, is_ada: bool = False) -> bool:
    """Verify that a GSP firmware file is a valid 64-bit ELF containing the required
    .fwimage section (<= 128 MiB) and 4096-byte .fwsignature_{tu10x,ga10x,ad10x} section,
    matching gpu_unlock_elf_section() in vendor/prep_610.c."""
    try:
        if not path.is_file() or _is_reparse_or_symlink(path):
            return False
        file_size = path.stat().st_size
        if file_size < 12 * 1024 * 1024 or file_size > 160 * 1024 * 1024:
            return False
        with path.open("rb") as fh:
            ehdr = fh.read(64)
            if len(ehdr) != 64 or ehdr[:4] != b"\x7fELF":
                return False
            if ehdr[4] != 2 or ehdr[5] != 1 or ehdr[6] != 1:
                return False
            e_version = struct.unpack_from("<I", ehdr, 20)[0]
            e_shoff = struct.unpack_from("<Q", ehdr, 40)[0]
            e_ehsize, _e_phentsize, _e_phnum, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHHHHH", ehdr, 52)
            if e_version != 1 or e_ehsize != 64 or e_shentsize != 64 or e_shnum == 0 or e_shnum > 512 or e_shstrndx >= e_shnum:
                return False
            if e_shoff > file_size or e_shnum * e_shentsize > file_size - e_shoff:
                return False
            fh.seek(e_shoff)
            sh_table = fh.read(e_shnum * e_shentsize)
            if len(sh_table) != e_shnum * e_shentsize:
                return False
            shstr_hdr = sh_table[e_shstrndx * 64 : (e_shstrndx + 1) * 64]
            shstr_off, shstr_size = struct.unpack_from("<QQ", shstr_hdr, 24)
            if shstr_off > file_size or shstr_size > file_size - shstr_off or shstr_size > 1024 * 1024:
                return False
            fh.seek(shstr_off)
            shstr = fh.read(shstr_size)
            sections: dict[str, tuple[int, int]] = {}
            for i in range(e_shnum):
                sh = sh_table[i * 64 : (i + 1) * 64]
                name_off = struct.unpack_from("<I", sh, 0)[0]
                s_off, s_size = struct.unpack_from("<QQ", sh, 24)
                if name_off >= len(shstr):
                    continue
                end_idx = shstr.find(b"\x00", name_off)
                if end_idx < 0:
                    continue
                sec_name = shstr[name_off:end_idx].decode("ascii", errors="ignore")
                if sec_name:
                    sections[sec_name] = (s_off, s_size)
        if ".fwimage" not in sections:
            return False
        fw_off, fw_sz = sections[".fwimage"]
        if fw_sz <= 0 or fw_sz > (128 << 20) or fw_off + fw_sz > file_size:
            return False
        req_sigs = (".fwsignature_tu10x",) if is_turing else ((".fwsignature_ad10x",) if is_ada else (".fwsignature_ga10x",))
        for sig_sec in req_sigs:
            if sig_sec not in sections:
                return False
            sig_off, sig_sz = sections[sig_sec]
            valid_sig_sz = (16 <= sig_sz <= 65536) if is_turing else (sig_sz == 4096)
            if not valid_sig_sz or sig_off + sig_sz > file_size:
                return False
        return True
    except Exception:
        return False


def _find_local_driverstore_gsp(
    gsp_fname: str,
    is_turing: bool,
    is_ada: bool = False,
    log_fn: Callable[[str], None] | None = None,
) -> Path | None:
    """Discover gsp_ga10x.bin or gsp_tu10x.bin from the local Windows DriverStore or Linux
    /lib/firmware/nvidia (upstream v2.1.11 'badge mode' — zero 430 MB download on hosts with
    an installed NVIDIA driver 525+)."""
    candidates: list[Path] = []
    try:
        if sys.platform.startswith("win"):
            sys_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            for repo_rel in (
                Path("System32") / "DriverStore" / "FileRepository",
                Path("System32") / "HostDriverStore" / "FileRepository",
            ):
                repo_dir = sys_root / repo_rel
                if repo_dir.is_dir():
                    for drv_dir in repo_dir.glob("nv*"):
                        if not drv_dir.is_dir():
                            continue
                        cand = drv_dir / gsp_fname
                        if cand.is_file():
                            candidates.append(cand)
        else:
            for fw_root in (
                Path("/usr/lib/firmware/nvidia"),
                Path("/lib/firmware/nvidia"),
                Path("/run/current-system/firmware/nvidia"),
            ):
                if fw_root.is_dir():
                    for ver_dir in fw_root.iterdir():
                        cand = ver_dir / gsp_fname
                        if cand.is_file():
                            candidates.append(cand)
    except Exception:
        pass

    if not candidates:
        return None

    # Prefer exact 610.43.03 match first if present, then newest driver store by mtime
    candidates.sort(
        key=lambda p: (1 if "610.43.03" in str(p) else 0, p.stat().st_mtime if p.exists() else 0.0),
        reverse=True,
    )
    for cand in candidates:
        if _validate_gsp_elf_sections(cand, is_turing=is_turing, is_ada=is_ada):
            if log_fn:
                log_fn(
                    f"[OK] Found verified local driver GSP firmware (badge mode, 0 MB download): "
                    f"{cand} ({cand.stat().st_size:,} bytes)"
                )
            return cand
    return None


def extract_gsp_from_zst(pkg_path: Path, dest_gsp: Path, member_name: str = "gsp_ga10x.bin") -> None:
    """Extract gsp_ga10x.bin or gsp_tu10x.bin from either a .pkg.tar.zst package or an
    official NVIDIA-Linux-x86_64-610.43.03.run Makeself archive.
    Handles Makeself 'skip=<N>' line headers and embedded zstd decoder binaries (which contain
    false-positive 0xFD2FB528 magic constants in their machine code) by probing all candidate
    offsets with max_window_size=2**31."""
    member_suffixes = (
        f"usr/lib/firmware/nvidia/610.43.03/{member_name}",
        f"firmware/{member_name}",
        f"./firmware/{member_name}",
        f"/{member_name}",
    )

    def _matches_member(name: str) -> bool:
        return name == member_name or any(name == s or name.endswith(s) for s in member_suffixes)

    with pkg_path.open("rb") as probe_fh:
        head = probe_fh.read(2 * 1024 * 1024)

    candidates: list[tuple[str, int]] = []
    seen_offsets: set[tuple[str, int]] = set()

    def _add_cand(kind: str, off: int) -> None:
        if off >= 0 and (kind, off) not in seen_offsets:
            seen_offsets.add((kind, off))
            candidates.append((kind, off))

    if head.startswith(b"\x28\xb5\x2f\xfd"):
        _add_cand("zst", 0)
    elif head.startswith(b"\xfd7zXZ\x00"):
        _add_cand("xz", 0)
    elif head.startswith(b"\x1f\x8b"):
        _add_cand("gz", 0)

    # 1. Exact Makeself 'skip=<N>' line-count offset (NVIDIA .run installers)
    m_skip = re.search(rb"^skip=(\d+)\b", head[:131072], re.M)
    if m_skip:
        skip_lines = int(m_skip.group(1))
        pos_nl = 0
        lines_seen = 0
        while lines_seen < skip_lines and pos_nl < len(head):
            nxt = head.find(b"\n", pos_nl)
            if nxt < 0:
                break
            pos_nl = nxt + 1
            lines_seen += 1
        if lines_seen == skip_lines and pos_nl < len(head):
            magic = head[pos_nl : pos_nl + 6]
            if magic.startswith(b"\x28\xb5\x2f\xfd"):
                _add_cand("zst", pos_nl)
            elif magic.startswith(b"\xfd7zXZ\x00"):
                _add_cand("xz", pos_nl)
            elif magic.startswith(b"\x1f\x8b"):
                _add_cand("gz", pos_nl)

    # 2. Scan all Zstd (\x28\xb5\x2f\xfd) and XZ (\xfd7zXZ\x00) occurrences in the first 2 MiB.
    # Prioritize Zstd frames whose Frame_Header_Descriptor byte has Dictionary_ID_Flag==0 & Reserved_bit==0.
    zst_primary: list[int] = []
    zst_secondary: list[int] = []
    search_pos = 0
    while True:
        idx = head.find(b"\x28\xb5\x2f\xfd", search_pos)
        if idx < 0:
            break
        if idx + 4 < len(head) and (head[idx + 4] & 0x0B) == 0:
            zst_primary.append(idx)
        else:
            zst_secondary.append(idx)
        search_pos = idx + 4

    for off in zst_primary + zst_secondary:
        _add_cand("zst", off)

    search_pos = 0
    while True:
        idx = head.find(b"\xfd7zXZ\x00", search_pos)
        if idx < 0:
            break
        _add_cand("xz", idx)
        search_pos = idx + 6

    last_err: Exception | None = None
    for kind, off in candidates:
        if kind == "xz":
            try:
                import lzma
                with pkg_path.open("rb") as fh:
                    fh.seek(off)
                    with lzma.open(fh) as xz_reader:
                        with tarfile.open(fileobj=xz_reader, mode="r|") as tf:
                            for m in tf:
                                if _matches_member(m.name):
                                    extracted_f = tf.extractfile(m)
                                    if extracted_f is None:
                                        raise ValueError(f"Member {m.name} has no file payload")
                                    dest_gsp.write_bytes(extracted_f.read())
                                    return
            except Exception as exc:
                last_err = exc
                continue
        elif kind == "gz":
            try:
                import gzip
                with pkg_path.open("rb") as fh:
                    fh.seek(off)
                    with gzip.GzipFile(fileobj=fh, mode="rb") as gz_reader:
                        with tarfile.open(fileobj=gz_reader, mode="r|") as tf:
                            for m in tf:
                                if _matches_member(m.name):
                                    extracted_f = tf.extractfile(m)
                                    if extracted_f is None:
                                        raise ValueError(f"Member {m.name} has no file payload")
                                    dest_gsp.write_bytes(extracted_f.read())
                                    return
            except Exception as exc:
                last_err = exc
                continue
        elif kind == "zst":
            try:
                import zstandard as zstd  # type: ignore
                with pkg_path.open("rb") as fh:
                    if off > 0:
                        fh.seek(off)
                    try:
                        dctx = zstd.ZstdDecompressor(max_window_size=2**31)
                    except TypeError:
                        dctx = zstd.ZstdDecompressor()
                    with dctx.stream_reader(fh) as reader:
                        with tarfile.open(fileobj=reader, mode="r|") as tf:
                            for m in tf:
                                if _matches_member(m.name):
                                    extracted_f = tf.extractfile(m)
                                    if extracted_f is None:
                                        raise ValueError(f"Member {m.name} has no file payload")
                                    data = extracted_f.read()
                                    dest_gsp.write_bytes(data)
                                    return
            except ImportError:
                break
            except Exception as exc:
                last_err = exc
                continue

    tar_exe = shutil.which("tar.exe") or shutil.which("tar")
    if tar_exe and any(k == "zst" and o == 0 for k, o in candidates):
        member = f"usr/lib/firmware/nvidia/610.43.03/{member_name}"
        with tempfile.TemporaryDirectory() as tmpd:
            res = subprocess.run(
                [tar_exe, "-xf", str(pkg_path), "-C", tmpd, member],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode != 0:
                raise RuntimeError(f"tar extraction failed: {res.stderr.strip() or res.stdout.strip()}")
            extracted = Path(tmpd) / member
            shutil.move(str(extracted), str(dest_gsp))
            return

    if last_err is not None:
        raise RuntimeError(f"Failed to unpack {member_name} from {pkg_path.name}: {last_err}") from last_err
    raise RuntimeError("Neither Python 'zstandard' nor Zstd-capable 'tar' is available to unpack firmware archive")


def ensure_cached_gsp_firmware(
    gsp_fname: str,
    exp_gsp_sz: int,
    exp_gsp_sha: str,
    is_turing: bool,
    log_fn: Callable[[str], None],
    is_ada: bool = False,
) -> tuple[Path, int, str]:
    """Ensure gsp_ga10x.bin or gsp_tu10x.bin is present in CACHE_DIR.
    Resolution order (upstream v2.1.11):
      1. Existing verified gsp_*.bin in CACHE_DIR or shared cache (~/.cache/gpu-tensor-unlock).
      2. Already-cached archive (NVIDIA-Linux-x86_64-610.43.03.run or nvidia-utils-*.pkg.tar.zst) in CACHE_DIR.
      3. Local Windows DriverStore (C:\Windows\System32\DriverStore\FileRepository\nv*) or Linux /lib/firmware/nvidia ('badge mode').
      4. Network download fallback: NVIDIA official .run CDN -> Arch Linux Archive -> CachyOS Archive."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_part_files(CACHE_DIR)
    cached_gsp = CACHE_DIR / gsp_fname

    def _valid_gsp(p: Path) -> bool:
        if not p.is_file() or _is_reparse_or_symlink(p):
            return False
        sz = p.stat().st_size
        if sz == exp_gsp_sz and sha256_file(p) == exp_gsp_sha:
            return True
        return _validate_gsp_elf_sections(p, is_turing=is_turing, is_ada=is_ada)

    # 1. Check CACHE_DIR and shared cache for an already-extracted gsp_*.bin
    if not _valid_gsp(cached_gsp):
        shared_gsp = _find_shared_cached_file(gsp_fname, None, log_fn)
        if shared_gsp is not None and _valid_gsp(shared_gsp):
            if shared_gsp.resolve() != cached_gsp.resolve():
                shutil.copy2(shared_gsp, cached_gsp)

    # 2. Check if an archive (.run or .pkg.tar.zst) is ALREADY downloaded in CACHE_DIR / shared cache
    if not _valid_gsp(cached_gsp):
        for arch_name, arch_sha in (
            ("nvidia-utils-610.43.03-1-x86_64_v3.pkg.tar.zst", PACKAGE_SHA256),
            ("nvidia-utils-610.43.03-1-x86_64.pkg.tar.zst", None),
            ("NVIDIA-Linux-x86_64-610.43.03.run", None),
        ):
            existing_arch = _find_shared_cached_file(arch_name, arch_sha, log_fn)
            if existing_arch is not None and existing_arch.stat().st_size > 32 * 1024 * 1024:
                try:
                    log_fn(f"[EXTRACT] Unpacking {gsp_fname} from cached {existing_arch.name}...")
                    extract_gsp_from_zst(existing_arch, cached_gsp, member_name=gsp_fname)
                    if _valid_gsp(cached_gsp):
                        _save_to_shared_cache(cached_gsp, None)
                        break
                    _safe_unlink(cached_gsp)
                except Exception as exc:
                    log_fn(f"[WARN] Could not unpack cached {existing_arch.name}: {exc}")
                    _safe_unlink(cached_gsp)

    # 3. Local Windows DriverStore / Linux /lib/firmware/nvidia ('badge mode', 0 MB download)
    if not _valid_gsp(cached_gsp):
        local_drv_gsp = _find_local_driverstore_gsp(gsp_fname, is_turing=is_turing, is_ada=is_ada, log_fn=log_fn)
        if local_drv_gsp is not None:
            shutil.copy2(local_drv_gsp, cached_gsp)
            if _valid_gsp(cached_gsp):
                _save_to_shared_cache(cached_gsp, None)

    # 4. Network download fallback (NVIDIA official CDN -> Arch Linux Archive -> CachyOS)
    if not _valid_gsp(cached_gsp):
        pkg_path: Path | None = None
        last_dl_err: Exception | None = None
        mirror_plan = [
            (NVIDIA_RUN_URLS[0], CACHE_DIR / "NVIDIA-Linux-x86_64-610.43.03.run", None),
            (NVIDIA_RUN_URLS[1], CACHE_DIR / "NVIDIA-Linux-x86_64-610.43.03.run", None),
            (ARCH_PACKAGE_URL, CACHE_DIR / "nvidia-utils-610.43.03-1-x86_64.pkg.tar.zst", None),
            (PACKAGE_URL, CACHE_DIR / "nvidia-utils-610.43.03-1-x86_64_v3.pkg.tar.zst", PACKAGE_SHA256),
        ]
        for m_url, m_dest, m_sha in mirror_plan:
            try:
                pkg_path = download_verified(m_url, m_dest, m_sha, log_fn)
                break
            except Exception as m_exc:
                last_dl_err = m_exc
                log_fn(f"[INFO] Mirror {m_url} unavailable ({m_exc}); trying next mirror...")
        if pkg_path is None:
            raise RuntimeError(
                f"Could not obtain {gsp_fname} from local DriverStore or download mirrors ({last_dl_err}). "
                f"You can also place {gsp_fname} into {CACHE_DIR}"
            ) from last_dl_err

        log_fn(f"[EXTRACT] Unpacking {gsp_fname} from {pkg_path.name}...")
        extract_gsp_from_zst(pkg_path, cached_gsp, member_name=gsp_fname)
        if not _valid_gsp(cached_gsp):
            _safe_unlink(cached_gsp)
            raise ValueError(f"Extracted {gsp_fname} failed ELF / section verification!")
        _save_to_shared_cache(cached_gsp, None)

    actual_sz = cached_gsp.stat().st_size
    actual_sha = sha256_file(cached_gsp)
    return cached_gsp, actual_sz, actual_sha


def build_and_stage_usb(
    config: dict[str, Any],
    usb_out: str | Path,
    log_fn: Callable[[str], None] = print,
    target_mode: str = "usb",
    chain_next: int = 0,
    stage_num: int = 1,
    efi_dest_rel: str | None = None,
) -> Path:
    """Validate profile, compile BOOTX64.EFI in an isolated build dir, and stage onto USB or export folder.

    Multi-GPU chain: stage_num=1 is EFI/Boot/BOOTX64.EFI (or efi_dest_rel when set, e.g.
    EFI/GPU-UNLOCK/unlockx64.efi for internal disk mode); stage_num=k>=2 is GPU-UNLOCK/STAGE<k>.EFI.
    chain_next=k makes this build start STAGE<k>.EFI instead of Windows (0 = start Windows).
    """
    if target_mode not in ("usb", "export"):
        raise ValueError(f"Invalid target_mode: {target_mode!r} (must be 'usb' or 'export')")

    custom_efi_parts: tuple[str, ...] | None = None
    if efi_dest_rel is not None:
        raw_rel = str(efi_dest_rel).strip().replace("\\", "/").lstrip("/")
        parts = tuple(p for p in raw_rel.split("/") if p and p != ".")
        if not parts or any(p == ".." or ":" in p for p in parts):
            raise ValueError(f"Invalid efi_dest_rel path: {efi_dest_rel!r}")
        custom_efi_parts = parts

    validated = validate_target_profile(config)

    raw_str = str(usb_out).strip().strip('"').strip("'")
    if not raw_str:
        raise ValueError("Target path cannot be empty")
    # Check root paths BEFORE rstrip('\\/') so '/' never collapses into '' -> Path('.')!
    if raw_str in ("/", "\\") or re.fullmatch(r"[cC]:[\\/]*", raw_str):
        raise ValueError(f"Refusing to write to system root volume: {raw_str}")

    raw_path = Path(raw_str)
    if _is_reparse_or_symlink(raw_path):
        raise ValueError(f"Security violation: target path is a symlink or reparse point: {raw_path}")

    cleaned_out = raw_str.rstrip("\\/")
    if len(cleaned_out) == 1 and cleaned_out.isalpha():
        cleaned_out = f"{cleaned_out}:\\"
    elif len(cleaned_out) == 2 and cleaned_out[0].isalpha() and cleaned_out[1] == ":":
        cleaned_out = f"{cleaned_out}\\"

    usb_root = Path(cleaned_out)
    _ensure_safe_directory_tree(usb_root)
    usb_root = usb_root.resolve()
    _ensure_safe_directory_tree(usb_root)

    if usb_root.drive.upper() == "C:" or str(usb_root) in ("/", "\\"):
        raise ValueError(f"Refusing to write to system root volume: {usb_root}")

    if target_mode == "usb":
        verified_drives = list_usb_drives()
        norm_root = re.sub(r"^\\\\\?\\", "", str(usb_root)).rstrip("\\/").upper()
        matched_drive = next(
            (d for d in verified_drives if d["letter"].rstrip("\\/").upper() == norm_root),
            None,
        )
        if matched_drive is None:
            matched_drive = _verify_single_usb_drive_root(usb_root)
        if matched_drive is None:
            raise ValueError(
                f"Target '{usb_root}' is not a verified removable USB/SD drive. "
                "Use 'export' mode to stage into a local folder."
            )
        if not matched_drive.get("is_fat32"):
            raise ValueError(f"USB drive {matched_drive['letter']} is formatted as {matched_drive['filesystem']}; FAT32 is required for UEFI boot.")

    is_ada = validated["is_ada"]
    is_turing = validated.get("is_turing", False)
    chip_tag = "tu102" if is_turing else ("ad102" if is_ada else "ga102")
    specs = ASSET_SPECS_TU if is_turing else (ASSET_SPECS_ADA if is_ada else ASSET_SPECS_GA)

    clang_bin = find_llvm_tool("clang")
    lld_bin = find_llvm_tool("lld-link")
    if not clang_bin or not lld_bin:
        raise FileNotFoundError("LLVM (clang / lld-link) not found. Install LLVM dependencies first.")

    with tempfile.TemporaryDirectory(prefix="gpu_unlock_build_") as tmp_build_root:
        tmp_root = Path(tmp_build_root)
        prof_dir = tmp_root / "profile"
        build_dir = tmp_root / "out"
        prof_dir.mkdir(parents=True, exist_ok=True)
        build_dir.mkdir(parents=True, exist_ok=True)

        log_fn(
            f"[OK] Validated profile: GPU={validated['gpu_name']} ({validated['die_name']}, tier={validated['support_tier']}) "
            f"BDF={validated['seg']:04x}:{validated['bus']:02x}:{validated['dev']:02x}.{validated['func']} "
            f"PCI=0x{validated['board_id']:08x} SUBSYS=0x{validated['subsys_id']:08x} ESP={validated['esp_guid']}"
        )

        specs = dict(specs)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        v67_name = "v67-tu102-610.43.03.bin" if is_turing else ("v67-ad102-610.43.03-four-plm.bin" if is_ada else "v67-ga102-610.43.03.bin")
        v67_bytes = build_v67_payload(is_ada=is_ada, arch="tu102" if is_turing else None)
        if len(v67_bytes) != specs[v67_name][0] or sha256_bytes(v67_bytes) != specs[v67_name][1]:
            raise ValueError(f"Generated {v67_name} failed SHA-256 verification")

        booter_c_name = f"g_bindata_kgspGetBinArchiveBooterLoadUcode_{chip_tag.upper()}.c"
        boot_c_name = f"g_bindata_kgspGetBinArchiveGspRmBoot_{chip_tag.upper()}.c"
        c_texts: dict[str, str] = {}
        for cname in (booter_c_name, boot_c_name):
            csha, curl = SOURCE_C_FILES[cname]
            cpath = CACHE_DIR / cname
            try:
                download_verified(curl, cpath, csha, log_fn)
                c_texts[cname] = cpath.read_text(encoding="ascii")
            except Exception as exc:
                log_fn(f"[INFO] GitHub fetch fallback ({exc}), using NVIDIA 610.43.03 source tarball...")
                tar_path = download_verified(
                    SOURCE_TARBALL_URL,
                    CACHE_DIR / "NVIDIA-kernel-module-source-610.43.03.tar.xz",
                    SOURCE_TARBALL_SHA256,
                    log_fn,
                )
                with tarfile.open(tar_path, mode="r:xz") as tf:
                    for m in tf:
                        for target_c in (booter_c_name, boot_c_name):
                            tsha, _ = SOURCE_C_FILES[target_c]
                            if m.name.endswith("/src/nvidia/generated/" + target_c):
                                extracted_f = tf.extractfile(m)
                                if extracted_f is None:
                                    continue
                                raw = extracted_f.read()
                                if sha256_bytes(raw) != tsha:
                                    raise ValueError(f"SHA-256 mismatch for {target_c}")
                                (CACHE_DIR / target_c).write_bytes(raw)
                                c_texts[target_c] = raw.decode("ascii")
                break

        booter_bin = build_booter_bundle(c_texts[booter_c_name])
        boot_bin = _array_bytes(c_texts[boot_c_name], "UCODE_IMAGE_PROD")
        desc_bin = _array_bytes(c_texts[boot_c_name], "UCODE_DESC_PROD")

        gsp_fname = "gsp_tu10x.bin" if is_turing else "gsp_ga10x.bin"
        exp_gsp_sz, exp_gsp_sha = specs[gsp_fname]
        assets_dir = usb_root / "GPU-UNLOCK" / "ASSETS"
        gsp_dest = assets_dir / gsp_fname
        cached_gsp: Path | None = None
        if (
            gsp_dest.exists()
            and not _is_reparse_or_symlink(gsp_dest)
            and (
                (gsp_dest.stat().st_size == exp_gsp_sz and sha256_file(gsp_dest) == exp_gsp_sha)
                or _validate_gsp_elf_sections(gsp_dest, is_turing=is_turing, is_ada=is_ada)
            )
        ):
            exp_gsp_sz = gsp_dest.stat().st_size
            exp_gsp_sha = sha256_file(gsp_dest)
            specs[gsp_fname] = (exp_gsp_sz, exp_gsp_sha)
        else:
            cached_gsp, exp_gsp_sz, exp_gsp_sha = ensure_cached_gsp_firmware(
                gsp_fname, exp_gsp_sz, exp_gsp_sha, is_turing, log_fn, is_ada=is_ada
            )
            specs[gsp_fname] = (exp_gsp_sz, exp_gsp_sha)

        tu_profile_defines = ""
        if is_turing:
            b_sz, b_sha = specs["booter_load_tu102.bin"]
            g_sz, g_sha = specs["gsp_tu10x.bin"]
            rm_sz, rm_sha = specs["gsp_boot_tu102.bin"]
            d_sz, d_sha = specs["gsp_boot_desc_tu102.bin"]
            tu_profile_defines = (
                f"#define GU_TU102_BOOTER_SIZE {b_sz}U\n"
                f"#define GU_TU102_BOOTER_HASH \"{b_sha}\"\n"
                f"#define GU_TU102_GSP_SIZE {g_sz}U\n"
                f"#define GU_TU102_GSP_HASH \"{g_sha}\"\n"
                f"#define GU_TU102_BOOT_SIZE {rm_sz}U\n"
                f"#define GU_TU102_BOOT_HASH \"{rm_sha}\"\n"
                f"#define GU_TU102_BOOT_DESC_SIZE {d_sz}U\n"
                f"#define GU_TU102_BOOT_DESC_HASH \"{d_sha}\"\n"
            )
        else:
            g_sz, g_sha = specs["gsp_ga10x.bin"]
            tu_profile_defines = (
                f"#define GU_GA102_GSP_SIZE {g_sz}U\n"
                f"#define GU_GA102_GSP_HASH \"{g_sha}\"\n"
            )

        local_profile_text = f"""/* SPDX-License-Identifier: GPL-2.0-only */
/* Auto-generated by Universal GPU Tensor Unlock UI */
#pragma once

#define GU_APP_VERSION "{APP_VERSION}"
#define GU_BOARD_ID 0x{validated['board_id']:08x}U
#define GU_BOARD_SUBSYSTEM 0x{validated['subsys_id']:08x}U
#define GU_BOARD_SUBSYSTEM_ALT 0x{validated['subsys_alt_id']:08x}U
#define GU_BOARD_CHIP 0x{validated['chip_id']:08x}U
#define GU_BOARD_SEGMENT 0x{validated['seg']:x}U
#define GU_BOARD_BUS 0x{validated['bus']:02x}U
#define GU_BOARD_DEVICE 0x{validated['dev']:x}U
#define GU_BOARD_FUNCTION 0x{validated['func']:x}U
#define GU_BOARD_CLASS_REV 0x030000a1U
#define GU_VRAM_MIN_MIB 0x{validated['vram_min']:x}U
#define GU_VRAM_MAX_MIB 0x{validated['vram_max']:x}U
#define GU_ARCH_ADA {1 if is_ada else 0}
#define GU_ARCH_TURING {1 if is_turing else 0}
#define GU_IS_MOBILE_GPU {1 if validated.get('is_mobile') else 0}
#define GU_EXPECTED_COLD_PLM 0xffffff8fU
#define GU_EXPECTED_POST_FLR_PLM 0xffffffffU
{tu_profile_defines}
#define KOH_WINDOWS_ESP_GUID {validated['esp_macro']}
#define KOH_WINDOWS_ESP_PART {validated['esp_part']}U
#define KOH_PAYLOAD_ESP_GUID {validated['payload_macro']}
#define KOH_AUTOCONFIRM_MS {validated['autoconfirm_ms']}
#define KOH_UNATTENDED_AUTOFIRE {validated['unattended']}
#define KOH_INTERNAL_DISK_MODE {validated['internal_disk_mode']}
"""
        prom_profile_text = f"""#ifndef GU_PROM_PROFILE_H
#define GU_PROM_PROFILE_H
#define GU_PROM_BAR_OFFSET 0x300000U
#define GU_PROM_VIEW_BYTES 0xd6c00U
#define GU_PROM_MAX_BYTES 0x100000U
#define GU_UEFI_ROM_BYTES 0x24a00U
#define GU_PROM_VIEW_SHA256 "{validated['prom_sha']}"
#define GU_UEFI_ROM_SHA256 "{validated['rom_sha']}"
#endif
"""
        (prof_dir / "local_profile.h").write_text(local_profile_text, encoding="utf-8")
        (prof_dir / "prom_profile.h").write_text(prom_profile_text, encoding="utf-8")

        # Pass --clang and --linker explicitly to build.py
        log_fn(f"[BUILD] Compiling BOOTX64.EFI in isolated build dir via {Path(clang_bin).name} + {Path(lld_bin).name}...")
        res = subprocess.run(
            [
                sys.executable,
                str(UEFI_DIR / "build.py"),
                "--clang",
                clang_bin,
                "--linker",
                lld_bin,
                "--enable-experiment",
                *(["--chain-next", str(chain_next)] if chain_next else []),
                *(["--chained-stage"] if stage_num >= 2 else []),
                "--profile-dir",
                str(prof_dir),
                "--build-dir",
                str(build_dir),
            ],
            cwd=UEFI_DIR,
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            err_detail = (res.stderr or "") + ("\n" + res.stdout if res.stdout else "")
            raise RuntimeError(f"UEFI compilation failed (exit {res.returncode}):\n{err_detail.strip()}")

        built_efi = build_dir / "BOOTX64.EFI"
        if not built_efi.exists():
            raise RuntimeError("Build succeeded but BOOTX64.EFI was not produced")
        efi_bytes = built_efi.read_bytes()
        verify_compiled_efi_profile(efi_bytes, validated)
        efi_sha = sha256_bytes(efi_bytes)

        assets_dir = usb_root / "GPU-UNLOCK" / "ASSETS"
        if custom_efi_parts is not None:
            target_efi = usb_root.joinpath(*custom_efi_parts)
            efi_rel_str = "/".join(custom_efi_parts)
            is_default_bootx64 = efi_rel_str.lower() == "efi/boot/bootx64.efi"
        else:
            target_efi = usb_root / "EFI" / "Boot" / "BOOTX64.EFI"
            efi_rel_str = "EFI/Boot/BOOTX64.EFI"
            is_default_bootx64 = True
        assets_dir.mkdir(parents=True, exist_ok=True)
        if stage_num == 1:
            target_efi.parent.mkdir(parents=True, exist_ok=True)
        _ensure_safe_directory_tree(usb_root)

        for fname, blob in (
            (v67_name, v67_bytes),
            (f"booter_load_{chip_tag}.bin", booter_bin),
            (f"gsp_boot_{chip_tag}.bin", boot_bin),
            (f"gsp_boot_desc_{chip_tag}.bin", desc_bin),
        ):
            exp_sz, exp_sha = specs[fname]
            if len(blob) != exp_sz or sha256_bytes(blob) != exp_sha:
                raise ValueError(f"Verification failed for {fname}")
            _write_verified_file(assets_dir / fname, blob, exp_sha)
            log_fn(f"[OK] Staged & verified {fname} ({exp_sz} bytes)")

        exp_gsp_sz, exp_gsp_sha = specs[gsp_fname]
        if gsp_dest.exists() and not _is_reparse_or_symlink(gsp_dest) and gsp_dest.stat().st_size == exp_gsp_sz and sha256_file(gsp_dest) == exp_gsp_sha:
            log_fn(f"[OK] Reused existing verified {gsp_fname} on target ({exp_gsp_sz:,} bytes)")
        else:
            if cached_gsp is None:
                cached_gsp, exp_gsp_sz, exp_gsp_sha = ensure_cached_gsp_firmware(
                    gsp_fname, exp_gsp_sz, exp_gsp_sha, is_turing, log_fn
                )
                specs[gsp_fname] = (exp_gsp_sz, exp_gsp_sha)
            log_fn(f"[USB] Writing {gsp_fname} ({exp_gsp_sz / (1024 * 1024):.1f} MB) to target drive (may take 10-30s on FAT32)...")
            _write_verified_file(gsp_dest, cached_gsp.read_bytes(), exp_gsp_sha)
            log_fn(f"[OK] Staged & verified {gsp_fname} ({exp_gsp_sz:,} bytes)")

        if stage_num >= 2:
            stage2_dir = usb_root / "GPU-UNLOCK"
            stage2_dir.mkdir(parents=True, exist_ok=True)
            stage2_efi = stage2_dir / f"STAGE{stage_num}.EFI"
            _write_verified_file(stage2_efi, efi_bytes, efi_sha)
            log_fn(f"[OK] Published {stage2_efi} ({len(efi_bytes)} bytes, SHA256={efi_sha[:16]}...)")
            return usb_root

        # Backup any pre-existing foreign BOOTX64.EFI and verify backup SHA-256 even if backup file already exists!
        journal_path = usb_root / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON"
        known_own_shas: set[str] = set()
        if journal_path.exists() and not _is_reparse_or_symlink(journal_path):
            try:
                old_j = json.loads(journal_path.read_text(encoding="utf-8"))
                if isinstance(old_j, dict) and isinstance(old_j.get("bootx64_sha256"), str):
                    known_own_shas.add(old_j["bootx64_sha256"])
            except Exception:
                pass

        if _is_reparse_or_symlink(target_efi.parent) or _is_reparse_or_symlink(target_efi):
            raise ValueError(f"Security violation: {target_efi} is a symlink/reparse point")

        backup_name: str | None = None
        if is_default_bootx64 and target_efi.exists():
            existing_bytes = target_efi.read_bytes()
            existing_sha = sha256_bytes(existing_bytes)
            if existing_sha != efi_sha and existing_sha not in known_own_shas:
                backup_name = f"BOOTX64.BACKUP_{existing_sha[:16]}.EFI"
                backup_path = target_efi.parent / backup_name
                need_write_backup = True
                if backup_path.exists():
                    if _is_reparse_or_symlink(backup_path):
                        raise ValueError(f"Security violation: backup path {backup_path} is a symlink/reparse point")
                    if backup_path.stat().st_size == len(existing_bytes) and sha256_file(backup_path) == existing_sha:
                        need_write_backup = False
                if need_write_backup:
                    _write_verified_file(backup_path, existing_bytes, existing_sha)
                    log_fn(f"[BACKUP] Verified & preserved existing foreign bootloader as {backup_name}")

        _write_verified_file(target_efi, efi_bytes, efi_sha)
        journal_data = {
            "schema_version": 2,
            "app_version": APP_VERSION,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "target_mode": target_mode,
            "efi_rel_path": efi_rel_str,
            "profile": {
                "gpu_name": validated["gpu_name"],
                "die_name": validated["die_name"],
                "support_tier": validated["support_tier"],
                "board_id_hex": f"0x{validated['board_id']:08x}",
                "subsystem_id_hex": f"0x{validated['subsys_id']:08x}",
                "subsystem_alt_hex": f"0x{validated['subsys_alt_id']:08x}",
                "bdf": f"{validated['seg']:04x}:{validated['bus']:02x}:{validated['dev']:02x}.{validated['func']}",
            },
            "bootx64_sha256": efi_sha,
            "bootx64_size": len(efi_bytes),
            "foreign_bootloader_backup": backup_name,
            "assets": {k: {"size": v[0], "sha256": v[1]} for k, v in specs.items()},
        }
        journal_bytes = json.dumps(journal_data, indent=2, ensure_ascii=False).encode("utf-8")
        _write_verified_file(journal_path, journal_bytes, sha256_bytes(journal_bytes))
        log_fn(f"[OK] Published {target_efi} ({len(efi_bytes)} bytes, SHA256={efi_sha[:16]}...)")
        return usb_root


def build_and_stage_usb_multi(
    configs: list[dict[str, Any]],
    usb_out: str | Path,
    log_fn: Callable[[str], None] = print,
    target_mode: str = "usb",
    efi_dest_rel: str | None = None,
) -> Path:
    """Stage an unlock chain for N GPUs: BOOTX64.EFI (or efi_dest_rel, card 1) -> STAGE2.EFI (card 2) -> ... -> Windows."""
    n = len(configs)
    if n == 1:
        extra_kw: dict[str, Any] = {"efi_dest_rel": efi_dest_rel} if efi_dest_rel is not None else {}
        return build_and_stage_usb(configs[0], usb_out, log_fn=log_fn, target_mode=target_mode, **extra_kw)
    if not 2 <= n <= 8:
        raise ValueError("Between 1 and 8 GPU profiles are supported")
    keys = [(c.get("segment_hex"), c.get("bus_hex"), c.get("device_hex"), c.get("function_hex")) for c in configs]
    if len(set(keys)) != n:
        raise ValueError("Two profiles point to the same PCI address")
    # Build the tail of the chain first so a failure leaves no half-chained stage-1 EFI on the target.
    root: Path | None = None
    for idx in range(n - 1, -1, -1):
        log_fn(f"[MULTI] Building stage {idx + 1}/{n}: {configs[idx].get('gpu_name', '?')}")
        extra_kw = {"efi_dest_rel": efi_dest_rel} if (efi_dest_rel is not None and idx == 0) else {}
        root = build_and_stage_usb(
            configs[idx],
            usb_out,
            log_fn=log_fn,
            target_mode=target_mode,
            chain_next=(idx + 2 if idx < n - 1 else 0),
            stage_num=idx + 1,
            **extra_kw,
        )
    assert root is not None
    # Enrich INSTALL_JOURNAL.JSON with all chained stage profiles so read_latest_usb_report()
    # validates RUNxx reports from any stage in the multi-GPU chain.
    journal_path = root / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON"
    if journal_path.is_file() and not _is_reparse_or_symlink(journal_path):
        try:
            jdata = json.loads(journal_path.read_text(encoding="utf-8"))
            if isinstance(jdata, dict):
                stage_profiles: list[dict[str, Any]] = []
                for idx, cfg in enumerate(configs):
                    v = validate_target_profile(cfg)
                    stage_profiles.append({
                        "stage": idx + 1,
                        "gpu_name": v["gpu_name"],
                        "die_name": v["die_name"],
                        "board_id_hex": f"0x{v['board_id']:08x}",
                        "subsystem_id_hex": f"0x{v['subsys_id']:08x}",
                        "subsystem_alt_hex": f"0x{v['subsys_alt_id']:08x}",
                        "bdf": f"{v['seg']:04x}:{v['bus']:02x}:{v['dev']:02x}.{v['func']}",
                    })
                jdata["profiles"] = stage_profiles
                jbytes = json.dumps(jdata, indent=2, ensure_ascii=False).encode("utf-8")
                _write_verified_file(journal_path, jbytes, sha256_bytes(jbytes))
        except Exception:
            pass
    return root


def read_latest_usb_report(usb_out: str | Path, expected_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Find and parse RUNxx/REPORT.TXT from the target USB drive or export folder,
    enforcing a 1 MiB size limit and cross-checking profile identity against INSTALL_JOURNAL.JSON."""
    cleaned_out = str(usb_out).strip().strip('"').strip("'").rstrip("\\/")
    if len(cleaned_out) == 1 and cleaned_out.isalpha():
        cleaned_out = f"{cleaned_out}:\\"
    elif len(cleaned_out) == 2 and cleaned_out[0].isalpha() and cleaned_out[1] == ":":
        cleaned_out = f"{cleaned_out}\\"
    usb_root = Path(cleaned_out)

    discovered_runs: list[dict[str, Any]] = []
    for folder_name in ("GPU-UNLOCK",):
        parent = usb_root / folder_name
        if not parent.exists() or _is_reparse_or_symlink(parent):
            continue
        folder_runs: list[dict[str, Any]] = []
        for run_dir in parent.iterdir():
            if not run_dir.is_dir() or _is_reparse_or_symlink(run_dir):
                continue
            m = re.fullmatch(r"RUN(\d{2,})", run_dir.name)
            if not m:
                continue
            rep = run_dir / "REPORT.TXT"
            if rep.exists() and rep.is_file() and not _is_reparse_or_symlink(rep):
                st = rep.stat()
                if st.st_size > 1048576:
                    continue
                folder_runs.append({
                    "slot": int(m.group(1)),
                    "run_name": run_dir.name,
                    "folder": folder_name,
                    "path": rep,
                    "mtime": st.st_mtime,
                })
        if folder_runs:
            folder_runs.sort(key=lambda r: (r["slot"], r["mtime"]))
            discovered_runs = folder_runs
            break

    if not discovered_runs:
        return {"found": False, "error": f"No valid REPORT.TXT (<= 1 MiB) found on {usb_root}", "runs": []}

    chosen = discovered_runs[-1]
    latest: Path = chosen["path"]
    with latest.open("rb") as fh:
        raw_bytes = fh.read(1048576)
    text = raw_bytes.decode("utf-8", errors="replace")

    final_lines: list[str] = []
    ss0_line = ""
    ss1_line = ""
    handoff_prepared = False
    rep_board_id: int | None = None
    rep_subsys_id: int | None = None
    rep_version: str = "unknown"

    for line in text.splitlines():
        s = line.strip()
        if s.startswith("NVIDIA GPU TENSOR UNLOCK / UEFI PRE-BOOT TRANSACTION"):
            m_ver_hdr = re.search(r"\bv([0-9]+\.[0-9]+\.[0-9]+)\b", s)
            if m_ver_hdr:
                rep_version = m_ver_hdr.group(1)
        if s.startswith("RUN_ID="):
            m_ver = re.search(r"VERSION=([0-9]+\.[0-9]+\.[0-9]+)", s)
            if m_ver:
                rep_version = m_ver.group(1)
            m_hdr = re.search(r"BOARD_ID=(0x[0-9a-fA-F]+)\s+SUBSYSTEM=(0x[0-9a-fA-F]+)", s)
            if m_hdr:
                rep_board_id = int(m_hdr.group(1), 16)
                rep_subsys_id = int(m_hdr.group(2), 16)
        elif s.startswith("config[00]="):
            m_cfg0 = re.match(r"config\[00\]=([0-9a-fA-F]{8})", s)
            if m_cfg0 and rep_board_id is None:
                rep_board_id = int(m_cfg0.group(1), 16)
        elif s.startswith("config[20]="):
            parts = s.split()
            if len(parts) >= 4 and rep_subsys_id is None:
                try:
                    rep_subsys_id = int(parts[3], 16)
                except ValueError:
                    pass
        elif s.startswith("FINAL "):
            final_lines.append(s)
        elif s.startswith("SELECTOR RESULT: SS0"):
            ss0_line = s
        elif s.startswith("SELECTOR RESULT: SS1"):
            ss1_line = s
        elif s == "HANDOFF_STATE stage=handoff_prepared" or s.startswith("stage=before_StartImage"):
            handoff_prepared = True

    # Cross-check report identity against INSTALL_JOURNAL.JSON (all stages in multi-GPU chains) and/or expected_profile
    profile_matched = True
    journal_profiles: list[dict[str, Any]] = []
    journal_path = usb_root / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON"
    if journal_path.exists() and not _is_reparse_or_symlink(journal_path):
        try:
            jdata = json.loads(journal_path.read_text(encoding="utf-8"))
            if isinstance(jdata.get("profiles"), list) and jdata["profiles"]:
                journal_profiles = [p for p in jdata["profiles"] if isinstance(p, dict)]
            elif isinstance(jdata.get("profile"), dict):
                journal_profiles = [jdata["profile"]]
            if journal_profiles:
                matched_any = False
                for jp in journal_profiles:
                    j_board = int(str(jp.get("board_id_hex", "0")), 16)
                    j_subsys = int(str(jp.get("subsystem_id_hex", "0")), 16)
                    j_alt = int(str(jp.get("subsystem_alt_hex", "0") or "0"), 16)
                    if j_board and rep_board_id == j_board and (rep_subsys_id == j_subsys or (j_alt and rep_subsys_id == j_alt)):
                        matched_any = True
                        break
                if not matched_any:
                    profile_matched = False
        except Exception:
            profile_matched = False

    if expected_profile and expected_profile.get("board_id_hex") and expected_profile.get("subsystem_id_hex"):
        # For multi-GPU journals where latest RUNxx is Stage 2+, a valid match against journal["profiles"]
        # suffices even if the UI dropdown currently shows Stage 1's card.
        if not (len(journal_profiles) >= 2 and profile_matched):
            try:
                e_board = int(str(expected_profile["board_id_hex"]).rstrip("uUlL"), 16)
                e_subsys = int(str(expected_profile["subsystem_id_hex"]).rstrip("uUlL"), 16)
                e_alt_raw = str(expected_profile.get("subsystem_alt_hex") or "").strip().rstrip("uUlL")
                e_alt = int(e_alt_raw, 16) if e_alt_raw else 0
                if rep_board_id != e_board or (rep_subsys_id != e_subsys and not (e_alt and rep_subsys_id == e_alt)):
                    profile_matched = False
            except Exception:
                profile_matched = False

    final_line = final_lines[-1] if final_lines else ""
    final_ok = bool(
        len(final_lines) == 1
        and re.fullmatch(
            r"FINAL status=(0x0|0) stage=post-unlock-handoff attempted=1 driver_release=[01] clean=1",
            final_line,
        )
    )
    selectors_ok = ("matched=1 status=0" in ss0_line) and ("matched=1 status=0" in ss1_line)
    has_identity = (rep_board_id is not None and rep_subsys_id is not None)

    return {
        "found": True,
        "path": str(latest),
        "folder": chosen["folder"],
        "run_name": chosen["run_name"],
        "report_version": rep_version,
        "runs": [r["run_name"] for r in discovered_runs],
        "board_id_hex": f"0x{rep_board_id:08x}" if rep_board_id is not None else None,
        "subsystem_id_hex": f"0x{rep_subsys_id:08x}" if rep_subsys_id is not None else None,
        "profile_matched": profile_matched and has_identity,
        "success": final_ok and selectors_ok and handoff_prepared and profile_matched and has_identity,
        "final_line": final_line,
        "ss0_line": ss0_line,
        "ss1_line": ss1_line,
        "text": text,
    }


INTERNAL_BOOT_ENTRY_DESC = "GPU Tensor Unlock"
INTERNAL_BOOT_EFI_REL = r"\EFI\GPU-UNLOCK\unlockx64.efi"


def _internal_boot_state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "GPU-Tensor-Unlock"
    return Path.home() / ".local" / "share" / "GPU-Tensor-Unlock"


def _internal_boot_manifest_path() -> Path:
    return _internal_boot_state_dir() / "internal_boot_manifest.json"


def is_windows_admin() -> bool:
    if not sys.platform.startswith("win"):
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    if not sys.platform.startswith("win"):
        return False
    try:
        params = " ".join(f'"{arg}"' for arg in sys.argv)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, str(APP_ROOT), 1)
        return int(rc) > 32
    except Exception:
        return False


def parse_bcdedit_fwbootmgr(raw_text: str) -> dict[str, Any]:
    """Language-independent parser for `bcdedit /enum {fwbootmgr}` output."""
    guid_re = re.compile(r"\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}")
    displayorder: list[str] = []
    bootsequence: list[str] = []
    timeout: int | None = None
    section = None
    for raw_ln in raw_text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("-"):
            continue
        low = ln.lower()
        if low.startswith(("displayorder", "порядок", "显示顺序")):
            section = "displayorder"
        elif low.startswith(("bootsequence", "последовательность", "启动顺序")):
            section = "bootsequence"
        elif low.startswith(("timeout", "время", "超时")):
            section = None
            m_t = re.search(r"(\d+)", ln)
            if m_t:
                timeout = int(m_t.group(1))
            continue
        elif not ln.startswith("{") and len(ln.split()) >= 2 and not guid_re.match(ln):
            # Another BCD attribute header
            if "{fwbootmgr}" not in low:
                section = None
        guids = [g.lower() for g in guid_re.findall(ln)]
        if guids:
            if section == "displayorder":
                for g in guids:
                    if g not in displayorder:
                        displayorder.append(g)
            elif section == "bootsequence":
                for g in guids:
                    if g not in bootsequence:
                        bootsequence.append(g)
    return {
        "displayorder": displayorder,
        "bootsequence": bootsequence,
        "timeout": timeout,
    }


def parse_bcdedit_unlock_entries(raw_all_text: str) -> list[dict[str, str]]:
    """Language-independent search for GPU Tensor Unlock entries in `bcdedit /enum all`."""
    guid_re = re.compile(r"\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}")
    blocks = re.split(r"(?m)^-{5,}.*$", raw_all_text)
    entries: list[dict[str, str]] = []
    for blk in blocks:
        if INTERNAL_BOOT_ENTRY_DESC.lower() not in blk.lower() and "unlockx64.efi" not in blk.lower():
            continue
        m_g = guid_re.search(blk)
        if not m_g:
            continue
        entries.append({"guid": m_g.group(0).lower(), "raw": blk.strip()})
    return entries


def parse_manage_bde_status(raw_text: str) -> dict[str, Any]:
    """Parse `manage-bde -status` output (EN/RU/ZH) for BitLocker protection status."""
    low = raw_text.lower()
    protection_on = any(
        tok in low
        for tok in (
            "protection on",
            "защита включена",
            "保护已开启",
            "fully encrypted",
            "полностью зашифрован",
        )
    )
    protection_off = any(
        tok in low
        for tok in (
            "protection off",
            "защита отключена",
            "保护已关闭",
            "fully decrypted",
            "полностью расшифрован",
        )
    )
    suspended = "0" in low and ("key protectors" not in low or protection_off)
    if protection_on:
        state = "on"
    elif protection_off:
        state = "off"
    else:
        state = "unknown"
    return {"state": state, "protection_on": protection_on, "suspended_hint": suspended}


def _find_free_drive_letter() -> str:
    used = {f"{chr(c)}:" for c in range(ord("A"), ord("Z") + 1) if Path(f"{chr(c)}:\\").exists()}
    for c in range(ord("Z"), ord("M"), -1):
        cand = f"{chr(c)}:"
        if cand not in used:
            return cand
    raise RuntimeError("No free drive letter available to temporarily mount EFI System Partition")


def _mount_windows_esp_temp() -> tuple[str, bool]:
    """Mount the Windows EFI System Partition to a free drive letter; returns (letter, mounted_by_us)."""
    letter = _find_free_drive_letter()
    res = subprocess.run(
        ["mountvol", letter, "/S"],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise RuntimeError(f"Failed to mount Windows ESP via mountvol {letter} /S: {(res.stderr or res.stdout).strip()}")
    return letter, True


def _unmount_windows_esp_temp(letter: str) -> None:
    if not letter:
        return
    subprocess.run(
        ["mountvol", letter, "/D"],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _load_internal_boot_manifest() -> dict[str, Any] | None:
    mp = _internal_boot_manifest_path()
    if not mp.is_file():
        return None
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def check_windows_boot_prerequisites() -> dict[str, Any]:
    """Inspect UEFI mode, admin privileges, Secure Boot, BitLocker, Fast Startup, and existing {fwbootmgr} entry."""
    info: dict[str, Any] = {
        "is_windows": sys.platform.startswith("win"),
        "is_admin": is_windows_admin(),
        "is_uefi": None,
        "secure_boot": None,
        "bitlocker_on": False,
        "bitlocker_state": "unknown",
        "fast_startup_enabled": None,
        "installed": False,
        "entry_guid": None,
        "in_displayorder": False,
        "is_first_boot": False,
        "in_bootsequence": False,
        "attempt_flag_active": False,
        "manifest": _load_internal_boot_manifest(),
    }
    if not sys.platform.startswith("win"):
        return info

    # 1. UEFI firmware check via GetFirmwareType (2 == FirmwareTypeUefi)
    try:
        fw_type = ctypes.c_uint(0)
        if ctypes.windll.kernel32.GetFirmwareType(ctypes.byref(fw_type)):
            info["is_uefi"] = (fw_type.value == 2)
    except Exception:
        pass

    # 2. Secure Boot state via registry (works without admin)
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\SecureBoot\State") as k:
            val, _ = winreg.QueryValueEx(k, "UEFISecureBootEnabled")
            info["secure_boot"] = bool(int(val) != 0)
    except Exception:
        pass

    # 3. Fast Startup state via registry (works without admin)
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Power") as k:
            val, _ = winreg.QueryValueEx(k, "HiberbootEnabled")
            info["fast_startup_enabled"] = bool(int(val) != 0)
    except Exception:
        pass

    # 4. BitLocker status (PowerShell Get-BitLockerVolume first, fallback manage-bde)
    sys_drive = os.environ.get("SystemDrive", "C:")
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"(Get-BitLockerVolume -MountPoint '{sys_drive}').ProtectionStatus"],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (ps.stdout or "").strip().lower()
        if out in ("on", "1"):
            info["bitlocker_on"] = True
            info["bitlocker_state"] = "on"
        elif out in ("off", "0"):
            info["bitlocker_on"] = False
            info["bitlocker_state"] = "off"
    except Exception:
        pass

    if info["bitlocker_state"] == "unknown" and info["is_admin"]:
        try:
            mb = subprocess.run(
                ["manage-bde", "-status", sys_drive],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            parsed_mb = parse_manage_bde_status(mb.stdout or "")
            info["bitlocker_on"] = parsed_mb["protection_on"]
            info["bitlocker_state"] = parsed_mb["state"]
        except Exception:
            pass

    # 5. bcdedit {fwbootmgr} status (requires admin)
    if info["is_admin"]:
        try:
            r_fw = subprocess.run(
                ["bcdedit", "/enum", "{fwbootmgr}"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            fw_parsed = parse_bcdedit_fwbootmgr(r_fw.stdout or "")
            r_all = subprocess.run(
                ["bcdedit", "/enum", "all"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            found_entries = parse_bcdedit_unlock_entries(r_all.stdout or "")
            manifest_guid = ((info.get("manifest") or {}).get("entry_guid") or "").lower()
            active_guid = manifest_guid if manifest_guid else (found_entries[0]["guid"] if found_entries else None)
            if active_guid and any(e["guid"] == active_guid for e in found_entries):
                info["installed"] = True
                info["entry_guid"] = active_guid
                order = fw_parsed["displayorder"]
                info["in_displayorder"] = active_guid in order
                info["is_first_boot"] = bool(order and order[0] == active_guid)
                info["in_bootsequence"] = active_guid in fw_parsed["bootsequence"]
        except Exception:
            pass

    # 6. ATTEMPT.FLG check if manifest knows payload drive
    man = info.get("manifest") or {}
    pay_root = man.get("payload_root")
    if pay_root and Path(pay_root).exists():
        info["attempt_flag_active"] = (Path(pay_root) / "GPU-UNLOCK" / "ATTEMPT.FLG").exists()

    return info


def _extract_drive_letter_from_paths(paths: Any) -> str:
    """Extract a normalized Windows drive letter (e.g. 'S:') from a string or AccessPaths list."""
    if not paths:
        return ""
    items = [paths] if isinstance(paths, str) else (list(paths) if isinstance(paths, (list, tuple)) else [])
    for raw in items:
        s = str(raw or "").strip()
        m = re.fullmatch(r"([A-Za-z]):?[\\/]*", s)
        if m:
            return f"{m.group(1).upper()}:"
    return ""


def _parse_mountvol_letter_map(mountvol_stdout: str) -> dict[str, str]:
    """Parse read-only `mountvol` output into {normalized_volume_id_lower: 'S:'}."""
    mapping: dict[str, str] = {}
    current_vol = ""
    for line in (mountvol_stdout or "").splitlines():
        s = line.strip()
        m_vol = re.search(r"(\\\\\?\\Volume\{[0-9a-fA-F\-]+\})", s)
        if m_vol:
            current_vol = m_vol.group(1).rstrip("\\").lower()
            continue
        if current_vol:
            dl = _extract_drive_letter_from_paths(s)
            if dl:
                mapping.setdefault(current_vol, dl)
    return mapping


def _list_internal_boot_targets_win32() -> list[dict[str, Any]]:
    """Fast Win32 discovery of mounted fixed volumes (including ESPs mounted via `mountvol S: /S`
    whose transient drive letters are omitted by PowerShell `Get-Volume`)."""
    items: list[dict[str, Any]] = []
    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "kernel32"):
        return items

    kernel32 = _configure_kernel32_win32(windll.kernel32)
    sys_drive = (os.environ.get("SystemDrive", "C:").strip().rstrip("\\/:").upper() or "C") + ":"
    try:
        old_err_mode = kernel32.SetErrorMode(0x0001 | 0x8000)
    except Exception:
        old_err_mode = 0

    try:
        bitmask = int(kernel32.GetLogicalDrives())
        for bit in range(26):
            if not (bitmask & (1 << bit)):
                continue
            dl = chr(ord("A") + bit)
            letter = f"{dl}:"
            if letter in ("C:", sys_drive):
                continue
            root = f"{dl}:\\"
            try:
                dtype = int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)))
            except Exception:
                continue
            if dtype != 3:  # DRIVE_FIXED
                continue

            part_info = _query_win32_volume_partition_info(f"\\\\.\\{dl}:", kernel32)
            is_esp = bool(part_info.get("is_esp"))
            bus_type = str(part_info.get("bus_type") or "")
            removable_media = bool(part_info.get("removable_media", False))
            disk_num = int(part_info.get("disk_number", -1))
            if not bus_type and disk_num >= 0:
                phys_info = _query_win32_device_storage_info(f"\\\\.\\PhysicalDrive{disk_num}", kernel32)
                bus_type = str(phys_info.get("bus_type") or "")
                removable_media = removable_media or bool(phys_info.get("removable_media", False))
            if not is_esp and (removable_media or bus_type.upper() == "USB"):
                continue

            unique_id = ""
            try:
                vpath_buf = ctypes.create_unicode_buffer(261)
                if kernel32.GetVolumeNameForVolumeMountPointW(ctypes.c_wchar_p(root), vpath_buf, 260):
                    unique_id = (vpath_buf.value or "").strip().rstrip("\\")
            except Exception:
                pass

            label = ""
            fs_norm = ""
            is_fat32 = False
            has_fs_info = False
            try:
                vol_name = ctypes.create_unicode_buffer(261)
                fs_name = ctypes.create_unicode_buffer(261)
                if kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root),
                    vol_name,
                    260,
                    None,
                    None,
                    None,
                    fs_name,
                    260,
                ):
                    label = (vol_name.value or "").strip()
                    fs_norm, is_fat32 = _normalize_filesystem(fs_name.value or "")
                    has_fs_info = True
            except Exception:
                pass

            size_mb = int(part_info.get("size_bytes", 0) // (1024 * 1024))
            free_mb = -1
            try:
                free_avail = ctypes.c_uint64(0)
                total_bytes = ctypes.c_uint64(0)
                total_free = ctypes.c_uint64(0)
                if kernel32.GetDiskFreeSpaceExW(
                    ctypes.c_wchar_p(root),
                    ctypes.byref(free_avail),
                    ctypes.byref(total_bytes),
                    ctypes.byref(total_free),
                ):
                    size_mb = int(total_bytes.value // (1024 * 1024))
                    free_mb = int(free_avail.value // (1024 * 1024))
            except Exception:
                pass

            # Keep confirmed FAT32 fixed volumes, plus partial ESP entries (e.g. non-admin
            # mounted ESP whose filesystem metadata can be merged from PowerShell Get-Volume).
            if has_fs_info and not is_fat32:
                continue
            if not has_fs_info and not is_esp:
                continue

            items.append({
                "Letter": letter,
                "Label": label,
                "FileSystem": fs_norm,
                "SizeMB": size_mb,
                "FreeMB": free_mb,
                "Guid": str(part_info.get("guid") or ""),
                "UniqueId": unique_id,
                "DiskNumber": int(part_info.get("disk_number", -1)),
                "PartitionNumber": int(part_info.get("partition_number", -1)),
                "GptType": str(part_info.get("gpt_type") or ""),
                "IsEsp": is_esp,
                "HasFsInfo": has_fs_info,
            })
    except Exception:
        pass
    finally:
        try:
            kernel32.SetErrorMode(old_err_mode)
        except Exception:
            pass

    return items


def _merge_internal_boot_targets(
    ps_items: list[dict[str, Any]],
    win32_items: list[dict[str, Any]],
    esp_entries: list[dict[str, Any]],
    mountvol_map: dict[str, str] | None = None,
    system_drive: str = "C:",
) -> list[dict[str, Any]]:
    """Merge PowerShell Get-Volume/Get-Partition records with Win32 logical-drive & mountvol records,
    resolving transient `mountvol S: /S` letters and enforcing FAT32 + free-space safety gates."""
    blocked_letters = {"C:", (system_drive.strip().rstrip("\\/:").upper() or "C") + ":"}
    esp_guids = {str(e.get("Guid") or "").strip().lower() for e in esp_entries if e.get("Guid")}
    mv_map = {k.rstrip("\\").lower(): v.upper() for k, v in (mountvol_map or {}).items() if k and v}

    win32_by_guid: dict[str, dict[str, Any]] = {}
    win32_by_uid: dict[str, dict[str, Any]] = {}
    win32_by_dp: dict[tuple[int, int], dict[str, Any]] = {}
    win32_by_letter: dict[str, dict[str, Any]] = {}
    for w in win32_items:
        w_letter = _extract_drive_letter_from_paths(w.get("Letter"))
        w_guid = str(w.get("Guid") or "").strip().lower()
        w_uid = str(w.get("UniqueId") or "").strip().rstrip("\\").lower()
        w_dn = int(w.get("DiskNumber", -1))
        w_pn = int(w.get("PartitionNumber", -1))
        if w_guid:
            win32_by_guid.setdefault(w_guid, w)
        if w_uid:
            win32_by_uid.setdefault(w_uid, w)
        if w_dn >= 0 and w_pn > 0:
            win32_by_dp.setdefault((w_dn, w_pn), w)
        if w_letter:
            win32_by_letter.setdefault(w_letter, w)

    merged_raw: list[dict[str, Any]] = []
    consumed_letters: set[str] = set()
    consumed_guids: set[str] = set()

    for it in ps_items:
        guid = str(it.get("Guid") or "").strip()
        guid_low = guid.lower()
        uid = str(it.get("UniqueId") or "").strip().rstrip("\\")
        uid_low = uid.lower()
        dn = int(it.get("DiskNumber", -1)) if it.get("DiskNumber") is not None else -1
        pn = int(it.get("PartitionNumber", -1)) if it.get("PartitionNumber") is not None else -1

        letter = (
            _extract_drive_letter_from_paths(it.get("Letter"))
            or _extract_drive_letter_from_paths(it.get("AccessPaths"))
            or (mv_map.get(uid_low, "") if uid_low else "")
        )
        matched_w = (
            (win32_by_guid.get(guid_low) if guid_low else None)
            or (win32_by_uid.get(uid_low) if uid_low else None)
            or (win32_by_dp.get((dn, pn)) if (dn >= 0 and pn > 0) else None)
            or (win32_by_letter.get(letter) if letter else None)
        )
        if not letter and matched_w:
            letter = _extract_drive_letter_from_paths(matched_w.get("Letter"))
        if not letter:
            continue

        if matched_w:
            if not guid and matched_w.get("Guid"):
                guid = str(matched_w["Guid"]).strip()
                guid_low = guid.lower()
            if dn < 0 and int(matched_w.get("DiskNumber", -1)) >= 0:
                dn = int(matched_w["DiskNumber"])
            if pn <= 0 and int(matched_w.get("PartitionNumber", -1)) > 0:
                pn = int(matched_w["PartitionNumber"])

        fs_raw = str(it.get("FileSystem") or (matched_w.get("FileSystem") if matched_w else "") or "FAT32")
        gpt_type = str(it.get("GptType") or (matched_w.get("GptType") if matched_w else "") or "")
        is_esp = bool(
            (matched_w and matched_w.get("IsEsp"))
            or (guid_low in esp_guids)
            or ("c12a7328-f81f-11d2-ba4b-00a0c93ec93b" in gpt_type.lower())
        )
        size_mb = int(it.get("SizeMB") or (matched_w.get("SizeMB") if matched_w else 0) or 0)
        free_mb = int(it.get("FreeMB") if it.get("FreeMB") is not None else (matched_w.get("FreeMB", -1) if matched_w else -1))
        label = str(it.get("Label") or (matched_w.get("Label") if matched_w else "") or "").strip()

        merged_raw.append({
            "letter": letter,
            "guid": guid,
            "label": label,
            "filesystem": fs_raw,
            "size_mb": size_mb,
            "free_mb": free_mb,
            "disk_number": max(0, dn),
            "partition_number": max(0, pn),
            "is_esp": is_esp,
        })
        consumed_letters.add(letter)
        if guid_low:
            consumed_guids.add(guid_low)

    for w in win32_items:
        letter = _extract_drive_letter_from_paths(w.get("Letter"))
        guid = str(w.get("Guid") or "").strip()
        guid_low = guid.lower()
        if not letter or letter in consumed_letters or (guid_low and guid_low in consumed_guids):
            continue
        if not w.get("HasFsInfo"):
            continue
        gpt_type = str(w.get("GptType") or "")
        is_esp = bool(
            w.get("IsEsp")
            or (guid_low in esp_guids)
            or ("c12a7328-f81f-11d2-ba4b-00a0c93ec93b" in gpt_type.lower())
        )
        merged_raw.append({
            "letter": letter,
            "guid": guid,
            "label": str(w.get("Label") or "").strip(),
            "filesystem": str(w.get("FileSystem") or ""),
            "size_mb": int(w.get("SizeMB") or 0),
            "free_mb": int(w.get("FreeMB") if w.get("FreeMB") is not None else -1),
            "disk_number": max(0, int(w.get("DiskNumber", 0))),
            "partition_number": max(0, int(w.get("PartitionNumber", 0))),
            "is_esp": is_esp,
        })
        consumed_letters.add(letter)
        if guid_low:
            consumed_guids.add(guid_low)

    targets: list[dict[str, Any]] = []
    seen_letters: set[str] = set()
    for cand in merged_raw:
        letter = cand["letter"].upper()
        if letter in blocked_letters or letter in seen_letters:
            continue
        _, is_fat32 = _normalize_filesystem(cand["filesystem"])
        if not is_fat32:
            continue
        size_mb = int(cand["size_mb"])
        free_mb = int(cand["free_mb"])
        is_esp = bool(cand["is_esp"])
        if size_mb < 150:
            continue
        if is_esp and free_mb < 220:
            continue
        if not is_esp and free_mb < 95:
            continue
        seen_letters.add(letter)
        mode_tag = "esp_single" if is_esp else "dedicated_fat32"
        label = cand["label"] or ("Windows ESP" if is_esp else "FAT32")
        targets.append({
            "mode": mode_tag,
            "letter": letter,
            "guid": cand["guid"],
            "label": label,
            "size_mb": size_mb,
            "free_mb": max(0, free_mb),
            "disk_number": cand["disk_number"],
            "partition_number": cand["partition_number"],
            "display": f"{letter} [{label}] ({max(0, free_mb)} MB free / {size_mb} MB) - {'Large ESP' if is_esp else 'Dedicated FAT32 (Recommended)'}",
        })

    targets.sort(key=lambda t: (0 if t["mode"] == "dedicated_fat32" else 1, -t["free_mb"], t["letter"]))
    return targets


def list_internal_boot_targets() -> list[dict[str, Any]]:
    """Discover safe internal FAT32 volumes (dedicated partitions or spacious ESPs, including
    ESPs mounted via `mountvol S: /S`) for USB-less unlock."""
    if not sys.platform.startswith("win"):
        return []
    esp_entries = _detect_windows_esp_win32()
    win32_items = _list_internal_boot_targets_win32()
    ps_items: list[dict[str, Any]] = []
    mountvol_map: dict[str, str] = {}

    # Query fixed FAT32 volumes via PowerShell Get-Volume + Get-Partition (including AccessPaths & UniqueId)
    ps_script = (
        "$vols = Get-Volume | Where-Object { $_.DriveType -eq 'Fixed' -and $_.FileSystem -eq 'FAT32' -and $_.Size -ge 150MB }; "
        "$out = @(); "
        "foreach ($v in $vols) { "
        "  $p = Get-Partition -Volume $v -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "  $out += [PSCustomObject]@{ "
        "    Letter = if ($v.DriveLetter) { ($v.DriveLetter + ':') } else { '' }; "
        "    AccessPaths = if ($null -ne $p -and $p.AccessPaths) { @($p.AccessPaths) } else { @() }; "
        "    UniqueId = [string]$v.UniqueId; "
        "    Label = [string]$v.FileSystemLabel; "
        "    FileSystem = [string]$v.FileSystem; "
        "    SizeMB = [int64]($v.Size / 1MB); "
        "    FreeMB = [int64]($v.SizeRemaining / 1MB); "
        "    Guid = if ($null -ne $p) { [string]$p.Guid } else { '' }; "
        "    DiskNumber = if ($null -ne $p) { [int]$p.DiskNumber } else { -1 }; "
        "    PartitionNumber = if ($null -ne $p) { [int]$p.PartitionNumber } else { -1 }; "
        "    GptType = if ($null -ne $p) { [string]$p.GptType } else { '' }; "
        "  } "
        "}; "
        "$out | ConvertTo-Json -Compress -Depth 3"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = (res.stdout or "").strip()
        if raw:
            parsed = json.loads(raw)
            ps_items = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        pass

    # If any PowerShell FAT32 volume has no DriveLetter, consult read-only `mountvol` output as an extra map
    if any(not _extract_drive_letter_from_paths(it.get("Letter")) for it in ps_items):
        try:
            mountvol_exe = r"C:\Windows\System32\mountvol.exe"
            if not Path(mountvol_exe).exists():
                mountvol_exe = shutil.which("mountvol") or "mountvol"
            res_mv = subprocess.run(
                [mountvol_exe],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res_mv.returncode == 0 and res_mv.stdout:
                mountvol_map = _parse_mountvol_letter_map(res_mv.stdout)
        except Exception:
            pass

    sys_drive = (os.environ.get("SystemDrive", "C:").strip().rstrip("\\/:").upper() or "C") + ":"
    return _merge_internal_boot_targets(
        ps_items=ps_items,
        win32_items=win32_items,
        esp_entries=esp_entries,
        mountvol_map=mountvol_map,
        system_drive=sys_drive,
    )


def disable_windows_fast_startup() -> bool:
    if not sys.platform.startswith("win"):
        return False
    import winreg
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Power",
        0,
        winreg.KEY_SET_VALUE,
    ) as k:
        winreg.SetValueEx(k, "HiberbootEnabled", 0, winreg.REG_DWORD, 0)
    return True


def suspend_bitlocker_for_reboot(drive: str = "C:", reboot_count: int = 1) -> None:
    if not sys.platform.startswith("win"):
        raise RuntimeError("BitLocker management is only available on Windows")
    res = subprocess.run(
        ["manage-bde", "-protectors", "-disable", drive, "-RebootCount", str(max(1, int(reboot_count)))],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise RuntimeError(f"manage-bde suspend failed: {(res.stderr or res.stdout).strip()}")


def install_internal_boot_unlock(
    config: dict[str, Any],
    target_info: dict[str, Any],
    boot_mode: str = "persistent",
    log_fn: Callable[[str], None] = print,
    multi_configs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build KOH_INTERNAL_DISK_MODE=1 EFI, stage assets onto an internal FAT32 volume, and register {fwbootmgr}."""
    if not sys.platform.startswith("win"):
        raise RuntimeError("Internal disk boot installation is only supported on Windows")
    if not is_windows_admin():
        raise PermissionError("Administrator privileges are required to register UEFI boot entries (bcdedit).")
    if boot_mode not in ("persistent", "oneshot"):
        raise ValueError(f"Invalid boot_mode: {boot_mode!r}")

    prereq = check_windows_boot_prerequisites()
    if prereq.get("is_uefi") is False:
        raise RuntimeError("System is booted in Legacy BIOS/CSM mode; UEFI GPT boot is required.")

    target_letter = str(target_info.get("letter") or "").strip().rstrip("\\/")
    sys_drive = (os.environ.get("SystemDrive", "C:").strip().rstrip("\\/:").upper() or "C") + ":"
    if not target_letter or target_letter.upper() in ("C:", sys_drive):
        raise ValueError("Refusing to target system drive directly; select a dedicated FAT32 partition or spacious ESP.")

    state_dir = _internal_boot_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    backup_bcd = state_dir / f"bcd_backup_{time.strftime('%Y%m%d_%H%M%S')}.bcd"
    r_exp = subprocess.run(
        ["bcdedit", "/export", str(backup_bcd)],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r_exp.returncode != 0:
        raise RuntimeError(f"BCD backup failed: {(r_exp.stderr or r_exp.stdout).strip()}")
    log_fn(f"[BACKUP] Exported BCD store backup to {backup_bcd}")

    def _prep_internal_cfg(base_c: dict[str, Any]) -> dict[str, Any]:
        c = dict(base_c)
        c["internal_disk_mode"] = True
        c.setdefault("autoconfirm_ms", 5000)
        if target_info.get("guid"):
            c["payload_esp_guid"] = target_info["guid"]
        return c

    internal_efi_rel = "EFI/GPU-UNLOCK/unlockx64.efi"
    if multi_configs and len(multi_configs) >= 2:
        prepared_multi = [_prep_internal_cfg(c) for c in multi_configs]
        staged_root = build_and_stage_usb_multi(
            prepared_multi,
            f"{target_letter}\\",
            log_fn=log_fn,
            target_mode="export",
            efi_dest_rel=internal_efi_rel,
        )
    else:
        cfg = _prep_internal_cfg(config)
        staged_root = build_and_stage_usb(
            cfg,
            f"{target_letter}\\",
            log_fn=log_fn,
            target_mode="export",
            efi_dest_rel=internal_efi_rel,
        )

    # Verify staged \EFI\GPU-UNLOCK\unlockx64.efi directly (stock \EFI\Boot\BOOTX64.EFI is never modified)
    unlock_efi = staged_root / "EFI" / "GPU-UNLOCK" / "unlockx64.efi"
    if not unlock_efi.is_file() or _is_reparse_or_symlink(unlock_efi):
        raise RuntimeError(f"Expected staged internal loader missing: {unlock_efi}")
    efi_sha = sha256_file(unlock_efi)

    # Clear any stale ATTEMPT.FLG before enabling
    attempt_file = staged_root / "GPU-UNLOCK" / "ATTEMPT.FLG"
    if attempt_file.exists():
        attempt_file.unlink()

    # Reuse existing entry GUID if present, otherwise /copy {bootmgr}
    guid_re = re.compile(r"\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}")
    existing_guid = prereq.get("entry_guid")
    if not existing_guid:
        r_copy = subprocess.run(
            ["bcdedit", "/copy", "{bootmgr}", "/d", INTERNAL_BOOT_ENTRY_DESC],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        m_g = guid_re.search((r_copy.stdout or "") + " " + (r_copy.stderr or ""))
        if r_copy.returncode != 0 or not m_g:
            raise RuntimeError(f"bcdedit /copy {{bootmgr}} failed: {(r_copy.stderr or r_copy.stdout).strip()}")
        existing_guid = m_g.group(0).lower()
        log_fn(f"[BCD] Created UEFI firmware entry {existing_guid}")

    for cmd in (
        ["bcdedit", "/set", existing_guid, "device", f"partition={target_letter}"],
        ["bcdedit", "/set", existing_guid, "path", INTERNAL_BOOT_EFI_REL],
        ["bcdedit", "/set", existing_guid, "description", INTERNAL_BOOT_ENTRY_DESC],
    ):
        rc_cmd = subprocess.run(cmd, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if rc_cmd.returncode != 0:
            raise RuntimeError(f"Command {' '.join(cmd)} failed: {(rc_cmd.stderr or rc_cmd.stdout).strip()}")

    if boot_mode == "persistent":
        r_ord = subprocess.run(
            ["bcdedit", "/set", "{fwbootmgr}", "displayorder", existing_guid, "/addfirst"],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r_ord.returncode != 0:
            raise RuntimeError(f"Failed to set displayorder /addfirst: {(r_ord.stderr or r_ord.stdout).strip()}")
        r_chk = subprocess.run(
            ["bcdedit", "/enum", "{fwbootmgr}"],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        parsed_fw = parse_bcdedit_fwbootmgr(r_chk.stdout or "")
        is_first = bool(parsed_fw["displayorder"] and parsed_fw["displayorder"][0] == existing_guid)
        if is_first:
            log_fn(f"[OK] Verified {existing_guid} is now #1 in {{fwbootmgr}} displayorder (auto-unlock on every boot).")
        else:
            log_fn(f"[WARN] Added {existing_guid} to {{fwbootmgr}}, but firmware did not report it first. Some motherboards require moving '{INTERNAL_BOOT_ENTRY_DESC}' to #1 manually in BIOS Boot Order.")
    else:
        r_seq = subprocess.run(
            ["bcdedit", "/set", "{fwbootmgr}", "bootsequence", existing_guid],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r_seq.returncode != 0:
            raise RuntimeError(f"Failed to set bootsequence (BootNext): {(r_seq.stderr or r_seq.stdout).strip()}")
        log_fn(f"[OK] Scheduled one-shot BootNext ({existing_guid}) for the next reboot.")

    manifest = {
        "schema_version": 1,
        "app_version": APP_VERSION,
        "entry_guid": existing_guid,
        "boot_mode": boot_mode,
        "target_letter": target_letter,
        "payload_root": str(staged_root),
        "payload_guid": target_info.get("guid") or "",
        "efi_rel_path": INTERNAL_BOOT_EFI_REL,
        "efi_sha256": efi_sha,
        "bcd_backup": str(backup_bcd),
    }
    man_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    _write_verified_file(_internal_boot_manifest_path(), man_bytes, sha256_bytes(man_bytes))
    return manifest


def trigger_oneshot_boot_unlock(log_fn: Callable[[str], None] = print) -> dict[str, Any]:
    if not is_windows_admin():
        raise PermissionError("Administrator privileges are required for bcdedit.")
    prereq = check_windows_boot_prerequisites()
    guid = prereq.get("entry_guid")
    if not guid:
        raise RuntimeError("No GPU Tensor Unlock UEFI entry found. Install onto an internal FAT32 volume first.")
    res = subprocess.run(
        ["bcdedit", "/set", "{fwbootmgr}", "bootsequence", guid],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise RuntimeError(f"bcdedit bootsequence failed: {(res.stderr or res.stdout).strip()}")
    log_fn(f"[OK] One-shot BootNext set for {guid}. Reboot to run unlock once.")
    return {"entry_guid": guid, "bootsequence_set": True}


def clear_internal_attempt_flag(log_fn: Callable[[str], None] = print) -> bool:
    man = _load_internal_boot_manifest()
    if not man or not man.get("payload_root"):
        return False
    flg = Path(man["payload_root"]) / "GPU-UNLOCK" / "ATTEMPT.FLG"
    if flg.exists():
        flg.unlink()
        log_fn(f"[OK] Cleared safeguard marker {flg}")
        return True
    log_fn("[INFO] No ATTEMPT.FLG safeguard marker present.")
    return False


def uninstall_internal_boot_unlock(log_fn: Callable[[str], None] = print) -> dict[str, Any]:
    if not sys.platform.startswith("win"):
        raise RuntimeError("Uninstall is only supported on Windows")
    if not is_windows_admin():
        raise PermissionError("Administrator privileges are required to remove UEFI boot entries.")

    prereq = check_windows_boot_prerequisites()
    removed_guids: list[str] = []
    r_all = subprocess.run(
        ["bcdedit", "/enum", "all"],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    for ent in parse_bcdedit_unlock_entries(r_all.stdout or ""):
        g = ent["guid"]
        subprocess.run(
            ["bcdedit", "/delete", g],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        removed_guids.append(g)
        log_fn(f"[OK] Removed UEFI boot entry {g}")

    man = _load_internal_boot_manifest()
    if man and man.get("payload_root"):
        proot = Path(man["payload_root"])
        efi_dir = proot / "EFI"
        efi_boot_dir = efi_dir / "Boot"
        if any(_is_reparse_or_symlink(p) for p in (proot, efi_dir, efi_boot_dir)):
            log_fn(f"[WARN] Refusing to modify symlink/reparse path under {proot}")
        else:
            # Read INSTALL_JOURNAL.JSON BEFORE removing GPU-UNLOCK so legacy v1.3.4 installs that
            # overwrote EFI\Boot\BOOTX64.EFI can cleanly restore their backed-up original bootloader.
            journal_backup_name: str | None = None
            journal_own_sha = ""
            journal_path = proot / "GPU-UNLOCK" / "INSTALL_JOURNAL.JSON"
            if journal_path.is_file() and not _is_reparse_or_symlink(journal_path):
                try:
                    jdata = json.loads(journal_path.read_text(encoding="utf-8"))
                    if isinstance(jdata, dict):
                        bname = jdata.get("foreign_bootloader_backup")
                        if isinstance(bname, str) and bname.strip():
                            journal_backup_name = bname.strip()
                        jsha = jdata.get("bootx64_sha256")
                        if isinstance(jsha, str):
                            journal_own_sha = jsha.strip().lower()
                except Exception:
                    pass

            own_shas = {s for s in (str(man.get("efi_sha256") or "").strip().lower(), journal_own_sha) if s}
            fallback_efi = efi_boot_dir / "BOOTX64.EFI"
            if own_shas and fallback_efi.is_file() and not _is_reparse_or_symlink(fallback_efi):
                try:
                    if sha256_file(fallback_efi).lower() in own_shas:
                        restored = False
                        backup_candidates: list[Path] = []
                        if journal_backup_name and "/" not in journal_backup_name and "\\" not in journal_backup_name:
                            cand = efi_boot_dir / journal_backup_name
                            if cand.is_file() and not _is_reparse_or_symlink(cand):
                                backup_candidates.append(cand)
                        if not backup_candidates and efi_boot_dir.is_dir() and not _is_reparse_or_symlink(efi_boot_dir):
                            globbed = [
                                p for p in efi_boot_dir.glob("BOOTX64.BACKUP_*.EFI")
                                if p.is_file() and not _is_reparse_or_symlink(p)
                            ]
                            if len(globbed) == 1:
                                backup_candidates.append(globbed[0])

                        for bpath in backup_candidates:
                            m_b = re.fullmatch(r"BOOTX64\.BACKUP_([0-9a-fA-F]{16})\.EFI", bpath.name)
                            if not m_b:
                                continue
                            b_bytes = bpath.read_bytes()
                            b_sha = sha256_bytes(b_bytes).lower()
                            if b_sha.startswith(m_b.group(1).lower()):
                                _write_verified_file(fallback_efi, b_bytes, b_sha)
                                bpath.unlink()
                                restored = True
                                log_fn(f"[OK] Restored original bootloader from {bpath.name} to {fallback_efi}")
                                break
                        if not restored:
                            fallback_efi.unlink()
                            log_fn(f"[OK] Removed our legacy staged fallback {fallback_efi}")
                except Exception:
                    pass

            for sub in (efi_dir / "GPU-UNLOCK", proot / "GPU-UNLOCK"):
                if sub.exists() and not _is_reparse_or_symlink(sub):
                    shutil.rmtree(sub, ignore_errors=True)
                    log_fn(f"[OK] Cleaned staged directory {sub}")

    mp = _internal_boot_manifest_path()
    if mp.exists():
        mp.unlink()
    return {"removed_guids": removed_guids}


def _readback_nvml_power_limit_watts(gpu_uuid: str) -> float | None:
    nvml = _load_nvml_library()
    if nvml is None:
        return None
    inited = False
    try:
        if nvml.nvmlInit_v2() != 0:
            return None
        inited = True
        handle = ctypes.c_void_p()
        if hasattr(nvml, "nvmlDeviceGetHandleByUUID"):
            rc = nvml.nvmlDeviceGetHandleByUUID(gpu_uuid.encode("ascii"), ctypes.byref(handle))
            if rc != 0:
                return None
        else:
            return None
        pl_mw = ctypes.c_uint(0)
        if nvml.nvmlDeviceGetPowerManagementLimit(handle, ctypes.byref(pl_mw)) == 0:
            return round(pl_mw.value / 1000.0, 1)
    except Exception:
        return None
    finally:
        if inited:
            try:
                nvml.nvmlShutdown()
            except Exception:
                pass
    return None


def set_gpu_power_limit(
    gpu_uuid: str,
    target_watts: float,
    min_watts: float,
    max_watts: float,
    log_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Set GPU power limit bound to a specific GPU UUID, using ShellExecuteExW elevation when required,
    and verifying the applied limit via NVML or nvidia-smi readback (F16 / M-07 / U09)."""
    if not gpu_uuid or not re.fullmatch(r"GPU-[0-9a-fA-F-]{32,40}", gpu_uuid.strip()):
        raise ValueError("Refusing to set power limit without a verified GPU UUID")
    if min_watts <= 0 or max_watts <= 0:
        raise ValueError("Manual power limit control is locked by firmware on this GPU (Laptop Dynamic Boost / [N/A]); power is managed automatically by the EC.")
    if not (min_watts <= target_watts <= max_watts):
        raise ValueError(f"Requested power limit {target_watts} W is outside verified hardware constraints [{min_watts}..{max_watts}] W")

    watts_int = int(round(target_watts))
    smi_path = (
        r"C:\Windows\System32\nvidia-smi.exe"
        if sys.platform.startswith("win") and Path(r"C:\Windows\System32\nvidia-smi.exe").exists()
        else (shutil.which("nvidia-smi") or "")
    )
    if not smi_path:
        raise FileNotFoundError("nvidia-smi executable not found")

    args = ["-i", gpu_uuid.strip(), "-pl", str(watts_int)]
    log_fn(f"[POWER] Executing: {smi_path} {' '.join(args)}")
    res = subprocess.run(
        [smi_path, *args],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    if res.returncode != 0 and sys.platform.startswith("win"):
        log_fn("[POWER] Requesting Administrator privilege (UAC) for nvidia-smi...")
        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        SW_HIDE = 0

        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("fMask", ctypes.c_uint32),
                ("hwnd", ctypes.c_void_p),
                ("lpVerb", ctypes.c_wchar_p),
                ("lpFile", ctypes.c_wchar_p),
                ("lpParameters", ctypes.c_wchar_p),
                ("lpDirectory", ctypes.c_wchar_p),
                ("nShow", ctypes.c_int),
                ("hInstApp", ctypes.c_void_p),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", ctypes.c_wchar_p),
                ("hkeyClass", ctypes.c_void_p),
                ("dwHotKey", ctypes.c_uint32),
                ("hIcon", ctypes.c_void_p),
                ("hProcess", ctypes.c_void_p),
            ]

        sei = SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(sei)
        sei.fMask = SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "runas"
        sei.lpFile = smi_path
        sei.lpParameters = f"-i {gpu_uuid.strip()} -pl {watts_int}"
        sei.nShow = SW_HIDE

        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        kernel32 = _configure_kernel32_win32(ctypes.windll.kernel32)  # type: ignore[attr-defined]
        if not shell32.ShellExecuteExW(ctypes.byref(sei)) or not sei.hProcess:
            raise RuntimeError("Administrator elevation cancelled or failed")
        try:
            wait_rc = kernel32.WaitForSingleObject(sei.hProcess, 15000)
            if wait_rc != 0:
                raise RuntimeError(f"Elevated nvidia-smi timed out (WaitForSingleObject={wait_rc})")
            exit_code = ctypes.c_uint32(1)
            kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
            if exit_code.value != 0:
                raise RuntimeError(f"Elevated nvidia-smi exited with code {exit_code.value}")
        finally:
            kernel32.CloseHandle(sei.hProcess)
    elif res.returncode != 0:
        raise RuntimeError(f"nvidia-smi failed (exit {res.returncode}): {(res.stderr or res.stdout).strip()}")

    # Mandatory readback verification via NVML or nvidia-smi --query-gpu=power.limit
    readback_w = _readback_nvml_power_limit_watts(gpu_uuid.strip())
    if readback_w is None:
        q_res = subprocess.run(
            [smi_path, "-i", gpu_uuid.strip(), "--query-gpu=power.limit", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if q_res.returncode == 0 and q_res.stdout.strip():
            try:
                readback_w = round(float(q_res.stdout.strip().splitlines()[0].strip()), 1)
            except ValueError:
                readback_w = None

    if readback_w is None or abs(readback_w - watts_int) > 1.5:
        raise RuntimeError(
            f"Power limit readback verification failed: requested {watts_int} W, hardware reported {readback_w} W"
        )

    return {"ok": True, "status": "APPLIED", "gpu_uuid": gpu_uuid.strip(), "target_watts": watts_int, "readback_watts": readback_w}


def format_markdown_report(
    hw_info: dict[str, Any] | None,
    bench_rows: list[tuple[Any, ...]] | None,
    log_text: str,
    platform_mode: str = "windows",
    bench_banner: str = "",
) -> str:
    """Build a structured, GitHub-Issues-ready Markdown diagnostic report combining hardware profile,
    Tensor Core benchmark results, and execution log / REPORT.TXT / dmesg output."""
    info = hw_info or {}
    mode_label = "Windows Pre-Boot UEFI" if platform_mode == "windows" else "Linux Kernel Module (gpu_unlock.ko)"
    gpu_name = info.get("gpu_name") or "NOT DETECTED"
    die_name = info.get("die_name") or "UNKNOWN"
    tier = info.get("support_tier") or "unknown"
    is_mobile = bool(info.get("is_mobile"))
    form_factor = "Laptop / Mobile dGPU" if is_mobile else "Desktop GPU"
    board_id = info.get("board_id_hex") or "N/A"
    subsys_id = info.get("subsystem_id_hex") or "N/A"
    if info.get("subsystem_mismatch") and info.get("nvml_subsystem_id_hex"):
        subsys_display = f"`{subsys_id}` (PCI.sys 0x2C; NVML reported `{info['nvml_subsystem_id_hex']}`)"
    else:
        subsys_display = f"`{subsys_id}`"
    pci_bdf = info.get("pci_bdf") or info.get("bus_hex") or "N/A"
    chip_id = info.get("chip_id_hex") or "N/A"
    vram_mib = info.get("vram_mib") or 0
    vram_min = info.get("vram_min_hex") or "N/A"
    vram_max = info.get("vram_max_hex") or "N/A"
    vbios_ver = info.get("vbios_version") or "N/A"

    lines = [
        f"## NVIDIA GPU Tensor Unlock — Diagnostic Report (`v{APP_VERSION}`)",
        "",
        "### 1. Hardware & Environment Profile",
        "| Parameter | Value |",
        "| :--- | :--- |",
        f"| **Platform Mode** | {mode_label} |",
        f"| **GPU Model** | `{gpu_name}` ({form_factor}) |",
        f"| **Silicon Die / Tier** | `{die_name}` (`{chip_id}`, `{tier}`) |",
        f"| **PCI ID / Subsystem** | `{board_id}` / {subsys_display} |",
        f"| **PCIe BDF** | `{pci_bdf}` |",
        f"| **VRAM Volume / Window** | `{vram_mib} MiB` (`[{vram_min}..{vram_max}]`) |",
        f"| **VBIOS Version** | `{vbios_ver}` |",
    ]
    if platform_mode == "windows":
        esp_guid = info.get("esp_guid") or "AUTO"
        llvm_ok = bool(info.get("clang_path") and info.get("lld_path"))
        zst_method = info.get("zst_method") or ("ok" if info.get("zst_ok") else "missing")
        lines.append(f"| **Windows ESP GUID** | `{esp_guid}` |")
        lines.append(f"| **Build Toolchain** | LLVM=`{'OK' if llvm_ok else 'MISSING'}`, Zstd=`{zst_method}` |")
    else:
        krel = info.get("kernel_release") or "N/A"
        distro = info.get("distro_pretty") or "N/A"
        drv = info.get("bound_driver") or "N/A"
        mod_cmd = info.get("linux_modprobe_cmd") or "N/A"
        lines.append(f"| **Linux Kernel / Distro** | `{krel}` ({distro}) |")
        lines.append(f"| **Bound Driver** | `{drv}` |")
        lines.append(f"| **Module Command** | `{mod_cmd}` |")

    if bench_rows:
        lines.extend([
            "",
            "### 2. Tensor Core Throughput Benchmark",
        ])
        if bench_banner:
            lines.append(f"> **{bench_banner}**")
            lines.append("")
        lines.extend([
            "| Instruction / Precision | Fuse | Before (Stock) | After (Unlocked) | Live Current | Speedup |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ])
        for row in bench_rows:
            if len(row) >= 6:
                lines.append(f"| `{row[0]}` | `{row[1]}` | {row[2]} | {row[3]} | {row[4]} | **{row[5]}** |")

    clean_log = (log_text or "").strip() or "(No log output recorded)"
    lines.extend([
        "",
        "### 3. Execution Log / Report Output",
        "<details open>",
        "<summary>Click to expand/collapse full execution log</summary>",
        "",
        "```text",
        clean_log,
        "```",
        "</details>",
        "",
    ])
    return "\n".join(lines)
