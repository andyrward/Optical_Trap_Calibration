"""Local web app for the experiment database (PR 7): settings, the import staging screen and the calibration screen.

Start it with ``otc-gui`` (installed by ``pip install -e '.[web]'``) or ``python -m optical_trap_gui.server``. It listens on
``127.0.0.1`` only and opens Chrome at ``http://127.0.0.1:8000``. Every route calls the same library functions as the
command line (``Database``, ``StagingImport``, ``Session``); no import or calibration rule is reimplemented here.
"""

from .app import DEFAULT_PORT, HOST, create_app, main

__all__ = ["DEFAULT_PORT", "HOST", "create_app", "main"]
