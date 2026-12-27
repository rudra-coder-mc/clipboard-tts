"""Clipboard reading across Wayland (wl-paste) and X11 (xclip)."""

import logging
import subprocess

LOG = logging.getLogger("clipboard-tts")


def get_clipboard_text(timeout: float = 1.5) -> str:
    """Retrieve copied text using wl-paste (Wayland) or xclip (X11)."""
    for cmd in (["wl-paste", "--no-newline"], ["wl-paste", "-t", "text/plain"]):
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                text=True,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
            if res.returncode != 0:
                err = (res.stderr or "").strip()
                if err and "nothing is copied" not in err.lower() and "no selection" not in err.lower():
                    LOG.warning("Clipboard read failed (%s rc=%s): %s", " ".join(cmd), res.returncode, err)
        except FileNotFoundError:
            break
        except subprocess.SubprocessError as exc:
            LOG.warning("Clipboard read error (%s): %s", " ".join(cmd), exc)

    try:
        res = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            text=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        if res.returncode != 0:
            err = (res.stderr or "").strip()
            if err and "not available" not in err.lower() and "nothing" not in err.lower():
                LOG.warning("Clipboard read failed (xclip rc=%s): %s", res.returncode, err)
    except FileNotFoundError:
        pass
    except subprocess.SubprocessError as exc:
        LOG.warning("Clipboard read error (xclip): %s", exc)

    return ""
