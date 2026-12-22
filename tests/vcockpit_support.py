# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What the vCockpit profile's tests share: its scripts on the import path, and its files."""

from __future__ import annotations

import sys
from pathlib import Path

PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "vcockpit"
if str(PROFILE / "scripts") not in sys.path:
    sys.path.insert(0, str(PROFILE / "scripts"))
