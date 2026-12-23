"""Print the pins of 1 model for ``sanctum_cli/model_pins.py``.

    python3 tools/pin_model.py mlx-community/Qwen3.5-9B-4bit 8b2b98c00a6b4d291155e4890773ca8f769aee53

Hugging Face gives the SHA-256 of the large files. It gives only the git name of the small files,
so this script downloads these, compares them with their git name, and hashes them itself.
"""

from __future__ import annotations

import hashlib
import json
import sys
import urllib.request

SITE = "https://huggingface.co"


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return bytes(response.read())


def main(repo: str, revision: str) -> None:
    tree = json.loads(_get(f"{SITE}/api/models/{repo}/tree/{revision}?recursive=true"))
    print(f'    Model(\n        "{repo}",\n        "{revision}",\n        (')
    for entry in tree:
        name, size = entry["path"], entry["size"]
        if entry["type"] != "file" or name.startswith("."):
            continue
        if "lfs" in entry:
            sha256 = entry["lfs"]["oid"]
        else:
            data = _get(f"{SITE}/{repo}/resolve/{revision}/{name}")
            git_name = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
            if (len(data), git_name) != (size, entry["oid"]):
                raise SystemExit(f"{name}: the download is not the file of this revision")
            sha256 = hashlib.sha256(data).hexdigest()
        print(f'            File("{name}", {size:_}, "{sha256}"),')
    print("        ),\n    ),")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2])
