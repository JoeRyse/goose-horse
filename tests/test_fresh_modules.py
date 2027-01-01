"""Run with: python -m pytest tests/test_fresh_modules.py (or python tests/test_fresh_modules.py)"""
import importlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fresh_modules


class FreshModulesTest(unittest.TestCase):

  def test_only_changed_modules_are_read_again(self):
    with tempfile.TemporaryDirectory() as folder:
      def write(name, text):
        with open(os.path.join(folder, f"{name}.py"), "w", encoding="utf-8") as f:
          f.write(text)

      write("fm_engine", "OLD = 1\n")
      write("fm_user", "from fm_engine import *\n")
      sys.path.insert(0, folder)
      try:
        fresh_modules.drop_changed(folder)
        user = importlib.import_module("fm_user")
        self.assertEqual(fresh_modules.drop_changed(folder), set())
        self.assertIs(importlib.import_module("fm_user"), user)

        write("fm_engine", "OLD = 1\nNEW = 2\n")
        importlib.invalidate_caches()
        self.assertEqual(fresh_modules.drop_changed(folder), {"fm_engine"})
        self.assertEqual(importlib.import_module("fm_user").NEW, 2)
      finally:
        sys.path.remove(folder)
        for name in ("fm_engine", "fm_user"):
          sys.modules.pop(name, None)


if __name__ == "__main__":
  unittest.main()
