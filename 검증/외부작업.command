#!/bin/zsh
set -eu
cd -- "${0:A:h:h}"
out="${AIRAM_BUILD_DIR:-$PWD/.build}/checks"
out="${out:A}"
mkdir -p "$out"
python="${AIRAM_PYTHON:-python3}"
swiftc -swift-version 5 -j 4 -D AIRAM_TESTING -target arm64-apple-macos14.0 \
    -module-cache-path "$out/ModuleCache" Sources/*.swift 검증/OutsideWorkCheck.swift \
    -lsqlite3 -o "$out/OutsideWorkCheck"
if [[ "${1:-}" == "--bridge" ]]; then
    "$python" -B -c 'import sys, aiohttp; assert sys.version_info >= (3, 11)' || {
        echo "Install Python 3.11+ and aiohttp to test the relay." >&2
        exit 1
    }
    "$python" -B 검증/outside_work_check.py "$out/OutsideWorkCheck"
    "$python" -B 검증/external_lease_check.py
    "$python" -B 검증/automatic_lease_check.py
elif [[ $# == 0 ]]; then
    "$out/OutsideWorkCheck"
else
    echo "Usage  ./검증/외부작업.command [--bridge]" >&2
    exit 2
fi
