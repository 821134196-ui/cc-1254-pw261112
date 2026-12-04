#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -I tests/run_tests.py
python3 -I scripts/verify_migration.py
python3 -I -c "import sys; sys.path.insert(0, \".\"); from fk2mig.demo import main; main()"
