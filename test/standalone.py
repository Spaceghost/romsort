"""Exercise cross-device imports, conflicting preservation paths and rename recovery."""

import errno
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import library

work = Path(sys.argv[1])
source = work / "import.dat"
dest = work / "cross-device.dat"
source.write_bytes(b"original")
with patch.object(os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
    library.import_file(source, dest)
assert not source.samefile(dest) and source.read_bytes() == dest.read_bytes()
library.import_file(source, dest)
dest.write_bytes(b"conflict")
try:
    library.import_file(source, dest)
except ValueError:
    pass
else:
    raise AssertionError("occupied destination accepted")
assert dest.read_bytes() == b"conflict" and source.read_bytes() == b"original"

root = work / "roms/sorted/LaunchBox"
library.state = str(root.parent / ".romsort")
old = "Games/Nintendo Game Boy/Homebrew.gb"
new = "Games/Nintendo Game Boy/Homebrew Renamed.gb"
with sqlite3.connect(root / ".romsort-library.sqlite3") as db:
    with patch.object(library, "write_document", side_effect=OSError("interrupted")):
        try:
            library.reserve_renames(db, root, [(old, new)])
        except OSError:
            pass
        else:
            raise AssertionError("test failed to interrupt rename")
    assert (root / new).is_file() and not (root / old).exists()
with sqlite3.connect(root / ".romsort-library.sqlite3") as db:
    library.finish_renames(db, root)
    assert not db.execute("SELECT 1 FROM pending").fetchone()
    assert db.execute("SELECT id FROM files WHERE path=?", (new,)).fetchone()
assert (
    b"Homebrew Renamed.gb</ApplicationPath>"
    in (root / "Data/Platforms/Nintendo Game Boy.xml").read_bytes()
)
