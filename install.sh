#!/bin/sh
set -eu
umask 077
bundle=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
log=$(mktemp "${TMPDIR:-/tmp}/slack-cli-install.XXXXXX")
printf 'Glide Slack CLI installation log: %s\n' "$log"
if command -v sha256sum >/dev/null 2>&1; then
    hash=sha256sum
else
    hash='shasum -a 256'
fi
if ! (cd "$bundle" && $hash -c SHA256SUMS) >>"$log" 2>&1; then
    printf 'Release verification failed. Log: %s\n' "$log" >&2
    exit 1
fi
if command -v python3 >/dev/null 2>&1 && python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
    exec python3 -I "$bundle/install.py" --bootstrap-log "$log" "$@"
fi
scratch=$(mktemp -d "${TMPDIR:-/tmp}/slack-cli-bootstrap.XXXXXX")
trap 'rm -rf -- "$scratch"' 0
trap 'exit 130' INT TERM
case "$(uname -s):$(uname -m)" in
    Linux:x86_64) target=x86_64-unknown-linux-gnu ;;
    Linux:aarch64|Linux:arm64) target=aarch64-unknown-linux-gnu ;;
    Darwin:x86_64) target=x86_64-apple-darwin ;;
    Darwin:arm64|Darwin:aarch64) target=aarch64-apple-darwin ;;
    *) printf '%s\n' 'Use Linux glibc or macOS on x86_64/ARM64.' >&2; exit 1 ;;
esac
expected=$(awk -F '\t' -v target="$target" '$1==target {print $2}' "$bundle/python-bootstrap.tsv")
url=$(awk -F '\t' -v target="$target" '$1==target {print $3}' "$bundle/python-bootstrap.tsv")
[ "${#expected}" -eq 64 ] && [ -n "$url" ]
printf '%s\n' 'Preparing verified Python; this first download may take a few minutes.'
if command -v curl >/dev/null 2>&1; then
    curl --fail --location --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 2 --connect-timeout 20 --max-time 300 --user-agent 'glide-slack-cli/0.2.0' --output "$scratch/python.tar.gz" "$url" >>"$log" 2>&1
else
    wget --https-only --tries=3 --timeout=60 --user-agent='glide-slack-cli/0.2.0' -O "$scratch/python.tar.gz" "$url" >>"$log" 2>&1
fi
printf '%s  %s\n' "$expected" "$scratch/python.tar.gz" | $hash -c - >>"$log" 2>&1
tar -xzf "$scratch/python.tar.gz" -C "$scratch" >>"$log" 2>&1
"$scratch/python/bin/python3" -I "$bundle/install.py" --bootstrap-log "$log" --bootstrap-archive "$scratch/python.tar.gz" "$@"
