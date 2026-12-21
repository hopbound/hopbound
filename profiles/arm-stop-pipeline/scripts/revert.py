#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""TIP verb `revert` of the arm-stop-pipeline integration profile (see arm_stop_tip.py)."""

import sys

from arm_stop_tip import main

sys.exit(main("revert", sys.argv[1:]))
