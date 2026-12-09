#!/usr/bin/env bash
# The release image's dist directory, /opt/nare-dist/: the release wheel and a
# requirements.txt of its base runtime dependencies, each pinned with its
# hashes. A caller building its own image on another Python copies the two
# files out of a digest-pinned nare image and installs from the package index
# alone, with no fetch from github.com (README, "Other ways to install").
#
#   .github/scripts/image_dist.sh requirements OUT
#   .github/scripts/image_dist.sh check DIR VERSION [PYTHON...]
#
# requirements writes OUT from this checkout's uv.lock: no dev group, no
# extras, not the project itself (that is the wheel), and no resolution, so
# the file is the lock's own pins and hashes.
#
# check installs DIR the way the README tells a caller to, into a fresh
# environment for each PYTHON (default 3.12 and 3.14): the requirements with
# --require-hashes, then the wheel with --no-deps. Each environment has to pass
# `uv pip check` and report VERSION from `nare --version`. It refuses a
# directory without the wheel of VERSION, or with a requirement that names a
# URL, before it installs anything.
set -euo pipefail

usage='usage: image_dist.sh requirements OUT | check DIR VERSION [PYTHON...]'
root=$(cd "$(dirname "$0")/../.." && pwd)

case "${1:-}" in
    requirements)
        out=${2:?$usage}
        uv export --project "$root" --frozen --no-dev --no-emit-project \
            --format requirements-txt --quiet --output-file "$out"
        ;;
    check)
        dir=${2:?$usage}
        version=${3:?$usage}
        shift 3
        [ "$#" -gt 0 ] || set -- 3.12 3.14
        wheel="$dir/nare-$version-py3-none-any.whl"
        requirements="$dir/requirements.txt"
        if [ ! -f "$wheel" ]; then
            echo "no nare-$version-py3-none-any.whl in $dir" >&2
            exit 1
        fi
        if [ ! -f "$requirements" ]; then
            echo "no requirements.txt in $dir" >&2
            exit 1
        fi
        # A URL would be a fetch from somewhere other than the index: the
        # point of the file is that there is none.
        if grep -v '^[[:space:]]*#' "$requirements" | grep -q '://'; then
            echo "$requirements names a URL; every requirement must come from the index" >&2
            exit 1
        fi
        for python in "$@"; do
            venv="$(mktemp -d)/venv"
            uv venv --quiet --python "$python" "$venv"
            uv pip install --quiet --python "$venv/bin/python" \
                --require-hashes -r "$requirements"
            uv pip install --quiet --python "$venv/bin/python" --no-deps "$wheel"
            uv pip check --python "$venv/bin/python"
            printed=$("$venv/bin/nare" --version)
            if [ "$printed" != "$version" ]; then
                echo "Python $python: nare reports $printed, expected $version" >&2
                exit 1
            fi
            echo "Python $python: nare $printed from $dir"
            rm -rf "$(dirname "$venv")"
        done
        ;;
    *)
        echo "$usage" >&2
        exit 2
        ;;
esac
