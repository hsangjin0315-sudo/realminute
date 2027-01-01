from __future__ import annotations

import errno
import os
from pathlib import Path
from unittest import mock


def unreadable(matches):
    real_open = os.open

    def broken_open(path, flags, *args, **kwargs):
        if not flags & (os.O_WRONLY | os.O_RDWR) and matches(Path(os.fsdecode(path)).name):
            raise OSError(errno.EIO, "unreadable file")
        return real_open(path, flags, *args, **kwargs)

    return mock.patch.object(os, "open", broken_open)
