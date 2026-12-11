#!/usr/bin/env bash
# Build the device modules shipped with ecat-sim into app/data/modules/<name>-<version>.ecsm.
# Needs Rust with the wasm32 target; on this VM it is in the LXD container smtest (Ubuntu 24.04 packages
# rustc-1.97 + libstd-rust-1.97-dev-wasm32), so by default this runs the compiler there:
#
#     modules/build.sh [module ...]        (default: every folder with a module.json)
#
# RUSTC=rustc modules/build.sh  uses a local compiler instead.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out="$here/../app/data/modules"
mkdir -p "$out"
CT=${DL_CONTAINER:-smtest}
names=("$@")
[ ${#names[@]} -gt 0 ] || names=($(cd "$here" && ls -d */ | tr -d / | while read d; do [ -f "$here/$d/module.json" ] && echo "$d"; done))

compile() {   # <module folder> <output .wasm>
  local flags="--edition 2021 --target wasm32-unknown-unknown --crate-type cdylib -O -C panic=abort -C strip=symbols"
  if [ -n "${RUSTC:-}" ]; then
    $RUSTC $flags "$1/src/lib.rs" -o "$2"
  else
    lxc list "$CT" -c s -f csv | grep -q RUNNING || lxc start "$CT"
    lxc exec "$CT" -T -- rm -rf /root/ecsm-build </dev/null
    tar -C "$here" -cf - sdk "$(basename "$1")" | lxc exec "$CT" -T -- sh -c 'mkdir -p /root/ecsm-build && tar -xf - -C /root/ecsm-build'
    lxc exec "$CT" -T -- sh -c "cd /root/ecsm-build && rustc-1.97 $flags $(basename "$1")/src/lib.rs -o module.wasm" </dev/null | cat
    lxc file pull "$CT/root/ecsm-build/module.wasm" "$2"
  fi
}

for n in "${names[@]}"; do
  dir="$here/$n"
  ver=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$dir/module.json")
  tmp=$(mktemp -d)
  compile "$dir" "$tmp/module.wasm"
  cp "$dir/module.json" "$tmp/"
  [ -d "$dir/data" ] && cp -r "$dir/data" "$tmp/"
  [ -f "$dir/README.md" ] && cp "$dir/README.md" "$tmp/"
  rm -f "$out/$n"-*.ecsm
  (cd "$tmp" && zip -qr "$out/$n-$ver.ecsm" .)
  rm -rf "$tmp"
  echo "$n $ver -> app/data/modules/$n-$ver.ecsm ($(stat -c %s "$out/$n-$ver.ecsm") bytes)"
done
