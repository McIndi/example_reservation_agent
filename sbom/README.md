# Software bill of materials

Each release carries CycloneDX 1.6 JSON SBOMs, `LICENSE` and
`THIRD_PARTY_NOTICES.md`.

| File | Source |
| --- | --- |
| `reservation-agent.cdx.json` | Built by `cyclonedx-py` from an environment that holds only what the agent image installs. Not committed. |
| `reservation-tool.cdx.json` | The same for the tool image. Not committed. |

Scope: the Python packages in each image. Not covered (Level 2, item 89):
native libraries compiled into wheels, the contents of the `python:3.14-slim`
base image, Debian source offers and download hashes. The notices file says so.

## Build

    bash tools/build_sbom.sh

Needs Python 3.14 on Linux, the platform of the images. On another system run
it in a container:

    podman run --rm -v "$PWD:/src" -w /src python:3.14-slim bash tools/build_sbom.sh

The script installs each image's packages the way its Dockerfile does
(`-r requirements.txt -c constraints.txt`), writes `sbom/dist/`, then runs the
licence check and the notices check. The SBOM tool versions are pinned in
`tools/requirements-sbom.txt`.

CI runs it in the `licences` job on every push and pull request.
`release-sbom.yml` runs it when a release is published and attaches the four
files with `tools/upload_release_assets.sh`. There is no `--clobber`: an asset
that exists is never replaced silently.

`python tools/check_notices_open.py` fails while the notices hold an OPEN line.
OPEN lines are allowed in a pull request. `build-and-push.yml` runs the check
before any image is pushed, and `release-sbom.yml` runs it before attaching.

## Check

    python -m unittest discover -s tools -p "test_*.py"

The licence check fails on a blocked licence, a missing licence, or an LGPL,
MPL-2.0 or native-bundling package without a `REVIEWED_PACKAGES` entry for its
exact version in `tools/check_licenses.py`.

## When you change a dependency

1. Edit `requirements.txt`.
2. Regenerate `constraints.txt` from a clean install in `python:3.14-slim`
   (`pip install -r requirements.txt`, then `pip freeze`).
3. Run `bash tools/build_sbom.sh --write-notices`, in the container if you are
   not on Linux. Add a `REVIEWED_PACKAGES` entry, with the reason, if the
   licence check asks.
4. Commit `constraints.txt` and `THIRD_PARTY_NOTICES.md`.
