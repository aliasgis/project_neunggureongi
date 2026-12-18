"""Launch admin reset with a console fallback for Python without Tk."""
from __future__ import annotations

import sys
from pathlib import Path

# Embedded Python may exclude the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> None:
    from admin_auth import AdminAuth  # Check dependencies before prompting.

    try:
        import tkinter as tk
    except ImportError:
        tk = None

    if '--check' in sys.argv:
        print('Admin reset dependencies OK.')
        print('Interface: ' + ('GUI (Tk available)' if tk else 'console (Tk unavailable)'))
        return

    if tk is not None:
        try:
            from reset_admin_gui import ResetAdminWindow
            window = ResetAdminWindow()
        except tk.TclError as error:
            print('[INFO] Cannot open GUI; using console: ' + str(error))
        else:
            window.run()
            return
    else:
        print('[INFO] Tkinter is unavailable; using console reset.')

    from manage_admin import main as reset_main
    sys.argv = [sys.argv[0], 'reset']
    reset_main()


if __name__ == '__main__':
    main()
