#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -euo pipefail
task_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$task_root"
export PYTHONPATH="$task_root/postprocess/src:$task_root/testdrive/src${PYTHONPATH:+:$PYTHONPATH}"
task_python=$(command -v "${KPI_PYTHON:-python3}")
task_python_dir=$(cd -- "$(dirname -- "$task_python")" && pwd)
export PATH="$task_python_dir:$PATH"
exec "$task_python" -m vse_sync_pp.kpi_execute "$@"
