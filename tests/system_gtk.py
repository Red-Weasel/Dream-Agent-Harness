"""Whether this machine's system Python can load GTK 3, the desktop window's own requirement.

The window tests run the real window code under /usr/bin/python3. A machine with that Python but without the
GTK libraries (a hosted CI runner: "ValueError: Namespace Gtk not available") cannot run them; they skip there
and say why, as their skip reasons always said."""
import functools
import subprocess
from pathlib import Path

PYTHON = Path('/usr/bin/python3')
REASON = 'needs the system Python with GTK 3 (python3-gi and gir1.2-gtk-3.0)'


@functools.lru_cache(maxsize=None)
def available() -> bool:
    if not PYTHON.exists():
        return False
    try:
        probe = subprocess.run([str(PYTHON), '-c', "import gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk"],
                               capture_output=True, timeout=30, env={'PATH': '/usr/bin:/bin', 'NO_AT_BRIDGE': '1'})
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0
