"""Render every task utterance to audio with macOS TTS (deterministic, reproducible input)."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.tasks import TASKS  # noqa: E402

AUDIO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audio")
VOICE = os.environ.get("BLINKER_VOICE", "Samantha")


def path_for(task_id: str) -> str:
    return os.path.join(AUDIO, f"{task_id}.aiff")


def main() -> None:
    os.makedirs(AUDIO, exist_ok=True)
    for t in TASKS:
        subprocess.run(["say", "-v", VOICE, "-r", "185", "-o", path_for(t.id), t.say], check=True)
        print("wrote", path_for(t.id))


if __name__ == "__main__":
    main()
