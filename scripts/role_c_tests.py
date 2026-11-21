"""Run from repository root; only Python 3.12+ standard library is required."""
import pathlib
import sys
import unittest

root = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root), str(root / "sdk/python")]
suite = unittest.defaultTestLoader.discover(str(root / "tests/role_c"), pattern="test_*.py")
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
