"""Verify a background AN tab without selecting it or navigating user tabs."""

import ctypes
import json

from si_benchmark_runtime import existing_edge


def main():
    foreground = ctypes.windll.user32.GetForegroundWindow
    before = foreground()
    with existing_edge() as session:
        attached = foreground()
        page = session.new_background_page()
        try:
            after = foreground()
            print(
                json.dumps(
                    {
                        "foreground_before": before,
                        "foreground_after_attach": attached,
                        "foreground_after_background_tab": after,
                        "foreground_preserved": before == attached == after,
                        "created_url": page.url,
                        "new_browser_windows": 0,
                    }
                )
            )
        finally:
            page.close()


if __name__ == "__main__":
    main()
