"""Zero-dependency test runner (pytest is not installed in this image).

Discovers ``test_*.py`` modules under ``tests/`` and runs every top-level
``test_*`` function.  Functions are plain asserts; no fixtures are needed.

Usage: ``python3 tests/run_tests.py``
"""

from __future__ import annotations

import importlib
import inspect
import pathlib
import sys
import traceback

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def discover() -> list[pathlib.Path]:
    return sorted((ROOT / "tests").glob("test_*.py"))


def main() -> int:
    passed = 0
    failed = 0
    failures: list[tuple[str, str]] = []
    for path in discover():
        module_name = f"tests.{path.stem}"
        try:
            module = importlib.import_module(module_name)
        except Exception:
            failed += 1
            failures.append((module_name, traceback.format_exc()))
            continue
        for name, fn in sorted(inspect.getmembers(module, inspect.isfunction)):
            if not name.startswith("test_"):
                continue
            if fn.__module__ != module.__name__:
                continue
            try:
                fn()
            except Exception:
                failed += 1
                failures.append((f"{module_name}.{name}", traceback.format_exc()))
                print(f"FAIL {module_name}.{name}")
            else:
                passed += 1
                print(f"ok   {module_name}.{name}")
    print()
    for name, detail in failures:
        print("=" * 70)
        print(name)
        print(detail)
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
