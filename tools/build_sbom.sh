#!/usr/bin/env bash
# Build the release SBOM files into sbom/dist/. Run from the repository root:
#
#     bash tools/build_sbom.sh
#     bash tools/build_sbom.sh --write-notices
#     bash tools/build_sbom.sh --generate-only
#
# --write-notices rewrites THIRD_PARTY_NOTICES.md from the installed packages,
# then runs every check. Use it after you change a requirements.txt or a
# constraints.txt file.
# --generate-only writes the SBOMs and skips the licence and notices checks.
# Never use it for a release.
#
# Needs Python 3.14 on Linux, the platform of the images (python:3.14-slim on
# linux/amd64). Makes throwaway virtual environments in a temp folder: one per
# image with only what the image installs, and one with the pinned SBOM tools.
# Nothing is installed into your own environment.
set -euo pipefail

mode="${1:-}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
out="$root/sbom/dist"
rm -rf "$out"
mkdir -p "$out"

bin() { if [ -d "$1/bin" ]; then echo "$1/bin"; else echo "$1/Scripts"; fi; }
py() { if [ -e "$(bin "$1")/python.exe" ]; then echo "$(bin "$1")/python.exe"; else echo "$(bin "$1")/python"; fi; }

# Pinned SBOM tools in their own environment.
python -m venv "$work/tools"
"$(py "$work/tools")" -m pip install -q -r "$root/tools/requirements-sbom.txt"

env_args=()
sbom_args=()
for c in agent tool; do
  # Same install as the image: requirements.txt held to constraints.txt. No
  # pip in the environment, so it holds only shipped packages.
  python -m venv --without-pip "$work/$c"
  python -m pip --python "$(py "$work/$c")" install -q \
    -r "$root/$c/requirements.txt" -c "$root/$c/constraints.txt"
  "$(bin "$work/tools")/cyclonedx-py" environment "$work/$c" \
    --spec-version 1.6 --output-format JSON --mc-type application \
    --output-reproducible --validate \
    --output-file "$out/reservation-$c.cdx.json"
  site="$("$(py "$work/$c")" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
  env_args+=(--env "$c=$site")
  sbom_args+=(--sbom "$c=$out/reservation-$c.cdx.json")
done

if [ "$mode" = "--write-notices" ]; then
  python "$root/tools/notices.py" --write "${env_args[@]}"
fi

cp "$root/LICENSE" "$root/THIRD_PARTY_NOTICES.md" "$out/"

if [ "$mode" = "--generate-only" ]; then
  ls -l "$out"
  echo "generate-only: licence and notices checks skipped"
  exit 0
fi

# Fail if a licence is not accepted or the notices do not match the packages.
for c in agent tool; do
  echo "licence check: $c"
  "$(py "$work/$c")" -I "$root/tools/check_licenses.py"
done
python "$root/tools/notices.py" --check "${env_args[@]}" "${sbom_args[@]}"
ls -l "$out"
