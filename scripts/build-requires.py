"""What the package's builds need (scripts/pack-packages.sh; RT-6.20 step 1): the
project's own `build-system.requires` and those of each dependency the lock offers only as
a source distribution, one requirement per line on stdout, for `uv pip compile
--generate-hashes` into the package's `build-pins.txt`.

    python3 -I scripts/build-requires.py <mcp/pyproject.toml> <mcp/uv.lock> <pins.txt>

A dependency's sdist is downloaded from the lock's URL and checked against the lock's
hash before its pyproject.toml is read. One without `build-system` builds with
`setuptools>=40.8.0` (PEP 518's default). A dependency with wheels is never built on a
platform they cover; on one they do not, its build finds no hashed pin and refuses.
The standard library only.
"""

from __future__ import annotations

import hashlib
import io
import re
import sys
import tarfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

DEFAULT = ["setuptools>=40.8.0"]


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _sdist_pyproject(data: bytes, url: str) -> dict:
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.count("/") == 1 and n.endswith("/pyproject.toml")]
            return tomllib.loads(z.read(names[0]).decode()) if names else {}
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t.getmembers():
            if m.name.count("/") == 1 and m.name.endswith("/pyproject.toml"):
                f = t.extractfile(m)
                return tomllib.loads(f.read().decode()) if f else {}
    return {}


def requires(pyproject: Path, lock: Path, pins: Path) -> list[str]:
    out = list(tomllib.loads(pyproject.read_text())["build-system"]["requires"])
    wanted: dict[str, str] = {}
    for m in re.finditer(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", pins.read_text(), re.M):
        wanted[_norm(m[1])] = m[2]
    for pkg in tomllib.loads(lock.read_text()).get("package", []):
        if wanted.get(_norm(pkg.get("name", ""))) != pkg.get("version") or pkg.get("wheels") or "sdist" not in pkg:
            continue
        sdist = pkg["sdist"]
        with urllib.request.urlopen(sdist["url"], timeout=60) as r:  # noqa: S310 (the lock's https URL)
            data = r.read()
        algo, _, want = sdist["hash"].partition(":")
        if hashlib.new(algo, data).hexdigest() != want:
            raise SystemExit(f"build-requires: {pkg['name']} {pkg['version']}: the sdist's hash is not the lock's")
        out += _sdist_pyproject(data, sdist["url"]).get("build-system", {}).get("requires", DEFAULT)
    seen: list[str] = []
    for r in out:
        if r not in seen:
            seen.append(r)
    return seen


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("usage: build-requires.py <pyproject.toml> <uv.lock> <pins.txt>")
    print("\n".join(requires(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))))
