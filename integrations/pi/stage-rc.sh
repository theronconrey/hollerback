#!/usr/bin/env bash
# Assemble a local, explicitly allowlisted release candidate; no network or publishing.
set -euo pipefail
if [[ $# -ne 1 ]]; then
  printf 'Usage: %s /absolute/path/hollerback-pi-VERSION-rc.N\n' "$0" >&2
  exit 2
fi
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
out=$1
name=${out##*/}
if [[ $out != /* || ! $name =~ ^hollerback-pi-[0-9]+\.[0-9]+\.[0-9]+-rc\.[0-9]+$ ]]; then
  printf 'Use an absolute path ending hollerback-pi-VERSION-rc.N.\n' >&2
  exit 2
fi
parent=${out%/*}
mkdir -p -- "$parent"
if [[ -e $out || -L $out || -e $out.tar.gz || -L $out.tar.gz || -e $out.tar.gz.sha256 || -L $out.tar.gz.sha256 ]]; then
  printf 'Candidate already exists; choose a new RC number.\n' >&2
  exit 2
fi
scratch=$(mktemp -d "$parent/.hollerback-rc.XXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
stage="$scratch/$name"
files=(README.md RELEASE_PLAN.md VALIDATION.md CONTRACT.md package.json tsconfig.json extension.ts transport.mjs
  transport.d.mts runtime.test.mjs transport.test.mjs fixtures/runtime-worker.mjs gateway-probe.mjs
  test_gateway_contract.py run-pi.sh stage-rc.sh)
for file in "${files[@]}"; do
  [[ -f $src/$file && ! -L $src/$file ]]
  install -D -m 0644 -- "$src/$file" "$stage/$file"
done
printf '%s\n' "${name#hollerback-pi-}" > "$stage/VERSION"
(cd -- "$stage"; sha256sum -- "${files[@]}" VERSION > MANIFEST.sha256)
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C "$scratch" -czf "$scratch/$name.tar.gz" "$name"
(cd -- "$scratch"; sha256sum -- "$name.tar.gz" > "$name.tar.gz.sha256")
# mkdir lock prohibits overlapping runs of this packager for the same RC name.
lock="$parent/.$name.stage-lock"
if ! mkdir -- "$lock"; then exit 2; fi
trap 'rmdir -- "$lock"; rm -rf -- "$scratch"' EXIT
if [[ -e $out || -L $out || -e $out.tar.gz || -L $out.tar.gz || -e $out.tar.gz.sha256 || -L $out.tar.gz.sha256 ]]; then
  printf 'Candidate appeared while packaging; not overwriting.\n' >&2
  exit 2
fi
mv -T -- "$stage" "$out"
mv -T -- "$scratch/$name.tar.gz" "$out.tar.gz"
mv -T -- "$scratch/$name.tar.gz.sha256" "$out.tar.gz.sha256"
printf '%s\n' "$out"
