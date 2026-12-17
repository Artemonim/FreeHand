"""Asynchronous turn notifications for the Windows terminal."""
import sys
from pathlib import Path


def play_turn_end(ok: bool) -> bool:
    """Return whether Windows accepted the recording for playback."""
    if sys.platform != "win32":
        return False
    try:
        path = Path(__file__).resolve().parent / "web" / ("notify-done.wav" if ok else "notify-question.wav")
        if not path.is_file():
            return False
        import winsound

        winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except (ImportError, OSError, RuntimeError):
        return False
    return True
