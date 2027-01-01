"""Host-only build artifacts, shared by publishers and HTTP readers."""
from __future__ import annotations

import re
from urllib.parse import unquote


def is_private_artifact(path: str, *, allow_encoded_percent: bool = False) -> bool:
    """Reject the SQL manifest and URL/Windows filename aliases of it.

    Malformed URL escapes also fail closed at the serving boundary. Local
    preview can treat a percent from a valid URL escape as part of a filename.
    """
    path = path.split("?", 1)[0].split("#", 1)[0]
    errors = "strict"
    while "%" in path:
        if errors == "strict" and re.search(r"%(?![0-9a-fA-F]{2})", path):
            return True
        try:
            decoded = unquote(path, errors=errors)
        except UnicodeDecodeError:
            return True
        if decoded == path:
            break
        path = decoded
        if allow_encoded_percent:
            errors = "replace"
    for name in path.replace("\\", "/").split("/"):
        # NTFS stream suffixes such as ::$DATA can address the same file.
        name = name.split(":", 1)[0].rstrip(" .").casefold()
        if name.endswith(".gz"):
            name = name[:-3].rstrip(" .")
        if name == "_live_queries.json":
            return True
    return False
