"""Write or check THIRD_PARTY_NOTICES.md.

    python tools/notices.py --write --env agent=<site-packages> --env tool=<site-packages>
    python tools/notices.py --check --env agent=<site-packages> --env tool=<site-packages> [--sbom agent=<file> --sbom tool=<file>]

An env is the site-packages folder of a virtual environment that holds only
what the image installs: `pip install -r requirements.txt -c constraints.txt`
for that component. tools/build_sbom.sh builds both.

The notices list every installed package (direct and transitive) with its
declared licence and the licence files that ship in the package, in full.
--check rebuilds the text and fails if the file differs. It also fails when
an environment holds a package that constraints.txt does not pin, or lacks
one it pins, and, with --sbom, when an SBOM differs from its environment.
It needs no SBOM tools.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_licenses  # noqa: E402

NOTICES = ROOT / "THIRD_PARTY_NOTICES.md"
COMPONENTS = ("agent", "tool")

# Dual licences: the licence we use the package under.
USED_UNDER = {
    "cryptography": "BSD-3-Clause",
    "packaging": "BSD-2-Clause",
    "sniffio": "MIT",
}

# What each package that statically links another project's library carries,
# by exact version. A new version fails the check until this is looked at.
STATIC_LIBS = {
    ("cryptography", "51.0.1"): "OpenSSL 4.1.1, linked statically: Apache-2.0",
}

HEADER = """# Third-party notices

## Product licence

example_reservation_agent is licensed under the Apache License 2.0. See
`LICENSE`.

## What this covers

The repository ships two container images, `reservation-agent` and
`reservation-tool`. Each is `python:3.14-slim` plus the Python packages
below. `agent/requirements.txt` and `tool/requirements.txt` name the direct
dependencies. `agent/constraints.txt` and `tool/constraints.txt` pin every
direct and transitive package to an exact version, and the Dockerfiles install
with them. This file lists each of those packages, its licence, and the
licence files it ships, in full.

Each release carries CycloneDX 1.6 JSON files, `reservation-agent.cdx.json`
and `reservation-tool.cdx.json`, built from the same installs. `sbom/README.md`
explains how to build and check them.

Do not edit the tables or texts by hand. Run `bash tools/build_sbom.sh
--write-notices`. `python tools/notices.py --check` fails when this file does
not match the installed packages.

## Known gap

This is a Level 1 inventory. It lists the Python packages in each image and
the licence files those packages ship. It does not inventory the native
libraries compiled into wheels per platform (for example the Rust crates in
`pydantic_core`, `rpds-py`, `jiter` and `watchfiles`, `libuv` in `uvloop` and
`llhttp` in `httptools`). The texts below are the Python packages' own files.
They do not show that every bundled native library's licence is covered. It
also does not cover the contents of the `python:3.14-slim` base image (Python
itself and the Debian packages, with their source offers) or download hashes.
Those belong to the Level 2 work (item 89).

* OPEN: image contents: native libraries in wheels, the `python:3.14-slim` base image packages and their source offers, and download hashes are not inventoried (Level 2, item 89). Images must not be published until this is closed or Grant and Cliff rule otherwise.

## Licence terms that need attention

* Apache-2.0 packages are used unmodified. Their NOTICE files, where a
  package has one, are in the texts below.
* MPL-2.0: `certifi` is used unmodified as an installed package. Source:
  https://github.com/certifi/python-certifi. Changes to MPL files, if ever
  made, must be published.
* `cryptography` is dual licensed Apache-2.0 or BSD-3-Clause. We use it under
  BSD-3-Clause. Both texts are below.

## Bundled libraries

`tools/check_licenses.py` fails if a wheel with a `*.libs` or `*.dylibs`
folder, or a known static bundle, has no section here.

### cryptography

* OpenSSL 4.1.1, linked statically: Apache-2.0. Version read with
  `cryptography.hazmat.backends.openssl.backend.openssl_version_text()` on
  cryptography 51.0.1 in `python:3.14-slim` on Linux x86-64 ("OpenSSL 4.1.1 1
  Dec 2026"). Licence text from the `openssl-4.1.1` tag:
  `sbom/licenses/openssl-4.1.1-apache-2.0.txt`, also reproduced below.
* Compiled Rust crates, listed with their licences in the `sboms` folder of
  the installed package.
"""


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def constraint_rows(path: Path) -> set[tuple[str, str]]:
    rows = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z0-9_.\-]+)==([^\s;]+)", line)
        if not m:
            raise SystemExit(f"{path.name}: not an exact pin: {line!r}")
        rows.add((norm(m.group(1)), m.group(2)))
    return rows


def installed(site: Path) -> list[metadata.Distribution]:
    return list(metadata.distributions(path=[str(site)]))


def licence_files(dist) -> list[tuple[str, str]]:
    """(relative path, text) for each licence file in the distribution."""
    out = []
    for f in sorted(dist.files or [], key=str):
        parts = str(f).replace("\\", "/").split("/")
        if not parts[0].endswith(".dist-info"):
            continue
        rest = parts[1:]
        if rest[0] == "sboms":
            continue
        name = rest[-1]
        if not re.match(r"(LICEN[CS]E|COPYING|NOTICE|AUTHORS)", name, re.IGNORECASE):
            continue
        text = Path(dist.locate_file(f)).read_text(encoding="utf-8", errors="replace")
        text = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip("\n")
        out.append(("/".join(rest), text))
    return out


def declared(dist) -> str:
    usable, texts = check_licenses.declarations(dist)
    if usable:
        return "; ".join(dict.fromkeys(usable))
    return "see licence text" if texts else "none declared"


def fence(text: str) -> str:
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return ticks


def render(envs: dict[str, list]) -> str:
    pkgs: dict[tuple[str, str], dict] = {}
    for comp, dists in envs.items():
        for d in dists:
            name = d.metadata.get("Name") or ""
            key = (norm(name), d.version)
            entry = pkgs.setdefault(key, {"name": name, "dist": d, "images": []})
            entry["images"].append(comp)
    out = [HEADER, "## Packages\n",
           "| Name | Version | Declared licence | Used under | Images |",
           "| --- | --- | --- | --- | --- |"]
    for key in sorted(pkgs):
        e = pkgs[key]
        d = e["dist"]
        out.append(f"| {e['name']} | {key[1]} | {declared(d).replace('|', '/')} | "
                   f"{USED_UNDER.get(key[0], '')} | {', '.join(sorted(e['images']))} |")
    out += ["", "## Reviewed packages", "",
            "Each entry is in `REVIEWED_PACKAGES` in `tools/check_licenses.py`, "
            "by exact version.", ""]
    for (name, ver), why in sorted(check_licenses.REVIEWED_PACKAGES.items()):
        out.append(f"* `{name} {ver}`: {why}")
    out += ["", "## Licence texts", "",
            "Each text is copied unchanged from the installed package (trailing "
            "spaces trimmed). A text that is byte for byte the same as an earlier "
            "one is named, not repeated.", ""]
    seen: dict[str, str] = {}
    openssl = ROOT / "sbom" / "licenses" / "openssl-4.1.1-apache-2.0.txt"
    extra = [("cryptography", "51.0.1", [("sbom/licenses/" + openssl.name,
              openssl.read_text(encoding="utf-8").replace("\r\n", "\n").strip("\n"))])]
    for key in sorted(pkgs):
        e = pkgs[key]
        files = licence_files(e["dist"])
        for name, ver, more in extra:
            if key == (name, ver):
                files += more
        out.append(f"### {e['name']} {key[1]}\n")
        if not files:
            out.append("No licence file ships in this package.\n")
        for path, text in files:
            digest = hashlib.sha256(text.encode()).hexdigest()
            label = f"`{path}`"
            if digest in seen:
                out.append(f"{label}: same text as {seen[digest]}.\n")
                continue
            seen[digest] = f"`{path}` of {e['name']} {key[1]}"
            f = fence(text)
            out.append(f"{label}\n\n{f}text\n{text}\n{f}\n")
    return "\n".join(out).rstrip("\n") + "\n"


def sbom_set(path: Path) -> set[tuple[str, str]]:
    bom = json.loads(path.read_text(encoding="utf-8"))
    return {(norm(c["name"]), c.get("version", "")) for c in bom["components"]}


def check(envs: dict[str, list], sboms: dict[str, Path], notices: Path = NOTICES,
          constraints_dir: Path = ROOT) -> list[str]:
    problems = []
    for comp, dists in envs.items():
        have = {(norm(d.metadata.get("Name") or ""), d.version) for d in dists}
        pinned = constraint_rows(constraints_dir / comp / "constraints.txt")
        problems += [f"{comp}: installed but not in constraints.txt: {n} {v}"
                     for n, v in sorted(have - pinned)]
        problems += [f"{comp}: in constraints.txt but not installed: {n} {v}"
                     for n, v in sorted(pinned - have)]
        for n, v in sorted(have):
            if n in check_licenses.KNOWN_BUNDLES and (n, v) not in STATIC_LIBS:
                problems.append(f"{comp}: {n} {v} statically links other libraries; "
                                "look at the new version and update STATIC_LIBS and the notices")
        if comp in sboms and sbom_set(sboms[comp]) != have:
            problems.append(f"{comp}: the SBOM does not match the installed packages")
    if not notices.exists():
        return problems + ["THIRD_PARTY_NOTICES.md is missing"]
    if not problems and notices.read_text(encoding="utf-8") != render(envs):
        problems.append("THIRD_PARTY_NOTICES.md is out of date; run "
                        "bash tools/build_sbom.sh --write-notices")
    return problems


def _pairs(items: list[str], what: str) -> dict[str, Path]:
    out = {}
    for item in items or []:
        name, _, value = item.partition("=")
        if name not in COMPONENTS or not value:
            raise SystemExit(f"{what} must look like agent=<path> or tool=<path>: {item!r}")
        out[name] = Path(value)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--env", action="append", help="agent=<site-packages> or tool=<site-packages>")
    ap.add_argument("--sbom", action="append", help="agent=<file> or tool=<file> (check only)")
    args = ap.parse_args(argv)
    if args.write == args.check:
        ap.error("give exactly one of --write or --check")
    sites = _pairs(args.env, "--env")
    if set(sites) != set(COMPONENTS):
        ap.error("give --env for both agent and tool")
    envs = {c: installed(p) for c, p in sites.items()}
    if args.write:
        NOTICES.write_text(render(envs), encoding="utf-8", newline="\n")
        print(f"wrote {NOTICES.name}")
        return 0
    problems = check(envs, _pairs(args.sbom, "--sbom"))
    for p in problems:
        print(p)
    if problems:
        return 1
    print("THIRD_PARTY_NOTICES.md matches the installed packages and constraints.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
