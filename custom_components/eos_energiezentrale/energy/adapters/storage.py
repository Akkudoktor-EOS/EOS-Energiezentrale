"""Atomic JSON files in the integration's storage directory."""
from contextlib import suppress
import json
import os


def save_json(path, value, *, durable=False):
    """Write a sibling temporary file first, so a crash never leaves a half-written file.

    ``durable`` returns only once the content is on the medium, so it survives a power cut right
    after the call; without it the operating system writes it up to about half a minute later.
    """
    pending = path.with_suffix('.tmp')
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    with pending.open('w', encoding='utf-8') as file:
        file.write(text)
        if durable:
            file.flush()
            os.fsync(file.fileno())
    pending.replace(path)
    if durable and os.name != 'nt':
        # The new name is part of the directory; not every file system can sync one.
        with suppress(OSError):
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
