#!/bin/sh
set -eu
umask 077
bundle=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
log=$(mktemp "${TMPDIR:-/tmp}/slack-cli-install.XXXXXX")
printf 'Glide Slack CLI installation log: %s\n' "$log"
scratch= launched=  # once the installer has started it reports its own failures, and the window may fail
trap 'code=$?
    [ -z "$scratch" ] || rm -rf -- "$scratch"
    [ "$code" -eq 0 ] || [ -n "$launched" ] || printf "Installation stopped. Log: %s\n" "$log" >&2' 0
trap 'exit 130' INT TERM
hash=sha256sum
command -v sha256sum >/dev/null 2>&1 || hash='shasum -a 256'
(cd "$bundle" && $hash -c SHA256SUMS) >>"$log" 2>&1
if command -v python3 >/dev/null 2>&1 && python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
    exec python3 -I "$bundle/install.py" --bootstrap-log "$log" "$@"
fi
scratch=$(mktemp -d "${TMPDIR:-/tmp}/slack-cli-bootstrap.XXXXXX")
case "$(uname -s):$(uname -m)" in
    Linux:x86_64) target=x86_64-unknown-linux-gnu ;;
    Linux:aarch64|Linux:arm64) target=aarch64-unknown-linux-gnu ;;
    Darwin:x86_64) target=x86_64-apple-darwin ;;
    Darwin:arm64|Darwin:aarch64) target=aarch64-apple-darwin ;;
    *) printf '%s\n' 'Use Linux glibc or macOS on x86_64/ARM64.' >&2; exit 1 ;;
esac
expected=$(awk -F '\t' -v target="$target" '$1==target && length($2)==64 && $2!~/[^0-9a-f]/ {print $2}' "$bundle/python-bootstrap.tsv")
[ "${#expected}" -eq 64 ] || { printf '%s\n' 'Missing or malformed Python checksum pin.' >>"$log"; exit 1; }
url=$(awk -F '\t' -v target="$target" '$1==target && $3~/^https:\/\// {print $3}' "$bundle/python-bootstrap.tsv")
[ -n "$url" ] || { printf '%s\n' 'Missing HTTPS Python download URL.' >>"$log"; exit 1; }
printf '%s\n' 'Preparing verified Python; this first download may take a few minutes.'
if command -v curl >/dev/null 2>&1; then
    curl --fail --location --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 2 --connect-timeout 20 --max-time 300 --user-agent 'glide-slack-cli/0.2.0' --output "$scratch/python.tar.gz" "$url" >>"$log" 2>&1
else
    wget --https-only --tries=3 --timeout=60 --user-agent='glide-slack-cli/0.2.0' -O "$scratch/python.tar.gz" "$url" >>"$log" 2>&1
fi
printf '%s  %s\n' "$expected" "$scratch/python.tar.gz" | $hash -c - >>"$log" 2>&1
tar -xzf "$scratch/python.tar.gz" -C "$scratch" >>"$log" 2>&1
launched=1
"$scratch/python/bin/python3" -I "$bundle/install.py" --bootstrap-log "$log" --bootstrap-archive "$scratch/python.tar.gz" "$@"
