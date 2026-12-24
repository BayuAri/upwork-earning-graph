"""Entry point for PyInstaller (which runs a script, not a module)."""

import sys

from desktop.app import main

sys.exit(main())
