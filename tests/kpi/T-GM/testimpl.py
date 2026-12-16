#!/usr/bin/env python3
### SPDX-License-Identifier: GPL-2.0-or-later

"""Shared reference implementation for the passive CNF-26447 T-GM KPIs."""

from os.path import dirname, join

from vse_sync_pp.kpi_baseline import main


if __name__ == "__main__":
    main(join(dirname(__file__), "config.yaml"))
