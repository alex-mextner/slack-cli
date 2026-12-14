#!/bin/sh
set -eu
bundle=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
exec /bin/sh "$bundle/install.sh" "$@"
