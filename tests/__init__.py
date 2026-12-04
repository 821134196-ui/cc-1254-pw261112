"""Test bootstrap: a minimal pytest-compatible runner is used when pytest is
absent; the suites themselves only need plain ``assert`` and fixtures.

Run ``python3 tests/run_tests.py`` or ``python3 -m pytest tests``.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
               if os.path.basename(os.path.dirname(os.path.abspath(__file__))).startswith("fk2mig")
               else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
