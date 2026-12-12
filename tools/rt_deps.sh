#!/bin/sh
# SPDX-License-Identifier: MIT
# tools/rt_deps.sh <com.boschrexroth.sdk.control.rt-4.6.4/public> <folder with wasmtime-v51.0.0-<arch>-linux-c-api>
# Copies what native/bundle needs into native/bundle/deps (not in git: Rexroth gives the realtime SDK on request only).
set -e
D=$(cd "$(dirname "$0")/.." && pwd)/native/bundle/deps; rm -rf "$D"; mkdir -p "$D/sdk/lib" "$D/sdk/bin/oss.celix"
cp -rL "$1/include" "$D/sdk/"; cp -rL "$1/lib/oss.celix" "$D/sdk/lib/"
for a in x64:x86_64 aarch64:aarch64; do
  p=ubuntu24-gcc-${a%%:*}; mkdir -p "$D/sdk/bin/oss.celix/$p" "$D/wasmtime-${a%%:*}"
  cp -L "$1/bin/oss.celix/$p"/libcelix_framework.so* "$1/bin/oss.celix/$p"/libcelix_utils.so* "$D/sdk/bin/oss.celix/$p/"
  cp -r "$2/wasmtime-v51.0.0-${a#*:}-linux-c-api/min" "$D/wasmtime-${a%%:*}/"
done
du -sh "$D"
