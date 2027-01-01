"""Stops app2.py from running against an older copy of its own modules.

After a push, Streamlit Cloud can run the new app2.py while modules like
handicapping_engine are still the old ones in memory, which fails as an ImportError
until someone reboots the app.
"""

import glob
import os
import sys
import threading

_lock = threading.Lock()
_seen = {}  # path -> file stamp when app2.py last ran


def drop_changed(folder):
  """Forgets the folder's modules if their files changed, so the next import reads them again."""
  with _lock:
    stamps = {}
    for path in glob.glob(os.path.join(folder, "*.py")):
      info = os.stat(path)
      stamps[path] = (info.st_mtime_ns, info.st_size)

    loaded = {}
    for name, module in list(sys.modules.items()):
      path = getattr(module, "__file__", None)
      if path and name not in ("__main__", __name__) and os.path.abspath(path) in stamps:
        loaded[name] = os.path.abspath(path)
    changed = {name for name, path in loaded.items() if _seen.get(path) != stamps[path]}
    if changed:
      for name in loaded:
        # The others may hold on to parts of a changed module. cloud_mode doesn't, and
        # it keeps track of the running analysis, so it only goes if it changed itself.
        if name != "cloud_mode" or name in changed:
          sys.modules.pop(name, None)
    _seen.clear()
    _seen.update(stamps)
    return changed
