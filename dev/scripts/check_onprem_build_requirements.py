"""Check pins shared by the combined and split on-prem build manifests."""
import re
from pathlib import Path


# These environments resolve separately and use the toolchain pins below.
# Keep this list in sync with the split-manifest overrides in renovate.json.
SPLIT_OVERRIDES = {
    "requirements-build-1.txt": {"cython", "flit-core", "meson-python", "setuptools-scm"},
    "requirements-build-2.txt": {"setuptools-scm"},
}
PIN = re.compile(r"([\w.-]+)\s*==\s*([^\s;]+)(?:\s*;.+)?")


def read_pins(path):
    pins = {}
    for raw_line in path.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "--index-url ")):
            continue
        requirement, *hashes = re.split(r"\s+--hash=", line)
        match = PIN.fullmatch(requirement)
        if not match or not hashes:
            raise ValueError(f"{path}: expected a hashed exact pin in {line.split()[0]}")
        name, version = match.groups()
        name = re.sub(r"[-_.]+", "-", name).lower()
        if name in pins:
            raise ValueError(f"{path}: duplicate pin for {name}")
        pins[name] = (version, frozenset(hashes))
    return pins


def main():
    combined = Path("requirements-build.txt")
    combined_pins = read_pins(combined)
    mismatches = []
    for filename, overrides in SPLIT_OVERRIDES.items():
        for name, pin in read_pins(Path(filename)).items():
            if name not in overrides and combined_pins.get(name) != pin:
                mismatches.append(f"{filename}: {name} must use the same version and hashes as {combined}")
    if mismatches:
        raise SystemExit("\n".join(mismatches))


if __name__ == "__main__":
    main()
