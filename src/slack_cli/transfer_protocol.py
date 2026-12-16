"""Fixed receiver protocol for an existing authorized Linux SSH account."""
RECEIVER_SCRIPT = r"""
set -eu
umask 077
directory=$1
filename=$2
expected_size=$3
expected_sha=$4
temporary=
final_sent=0
cleanup() {
    result=$?
    [ -z "$temporary" ] || rm -f -- "$temporary"
    if [ "$result" -ne 0 ] && [ "$final_sent" -eq 0 ]; then
        printf '%s\n' '{"status":"error","code":"receiver_failed"}'
    fi
}
trap cleanup 0
trap 'exit 130' INT TERM HUP
fail() {
    printf '{"status":"error","code":"%s"}\n' "$1"
    final_sent=1
    exit 1
}
reply() {
    printf '{"status":"%s","sha256":"%s","bytes":%s}\n' "$1" "$expected_sha" "$expected_size"
}
case "$directory" in /*) ;; *) fail invalid_directory ;; esac
case "$directory" in */../*|*/./*|*/..|*/.) fail invalid_directory ;; esac
case "$expected_sha" in ''|*[!a-f0-9]*) fail invalid_digest ;; esac
[ "${#expected_sha}" -eq 64 ] || fail invalid_digest
case "$expected_size" in ''|*[!0-9]*) fail invalid_size ;; esac
[ "$filename" = "slack-archive-$expected_sha.zip" ] || fail invalid_filename
[ ! -L "$directory" ] || fail directory_symlink
if [ ! -e "$directory" ]; then mkdir -m 700 -- "$directory" || fail directory_create_failed; fi
[ -d "$directory" ] || fail invalid_directory
[ "$(readlink -f -- "$directory")" = "$directory" ] || fail directory_symlink
[ "$(stat -c %u -- "$directory")" = "$(id -u)" ] || fail directory_owner_mismatch
[ "$(stat -c %a -- "$directory")" = 700 ] || fail directory_must_be_private
destination="$directory/$filename"
verify_existing() {
    [ ! -L "$destination" ] && [ -f "$destination" ] || fail destination_exists
    [ "$(stat -c %a -- "$destination")" = 600 ] || fail destination_not_private
    [ "$(stat -c %s -- "$destination")" = "$expected_size" ] || fail destination_exists
    actual=$(sha256sum -- "$destination" | cut -d ' ' -f 1)
    [ "$actual" = "$expected_sha" ] || fail destination_exists
}
if [ -e "$destination" ] || [ -L "$destination" ]; then
    verify_existing
    reply already_present
    final_sent=1
    exit 0
fi
available=$(df -PB1 -- "$directory" | awk 'NR==2 {print $4}')
[ "$available" -ge "$((expected_size + 1048576))" ] || fail insufficient_space
temporary=$(mktemp "$directory/.slack-cli-upload.XXXXXXXXXXXX")
chmod 600 "$temporary"
printf '%s\n' '{"status":"ready"}'
cat > "$temporary"
[ "$(stat -c %s -- "$temporary")" = "$expected_size" ] || fail size_mismatch
actual=$(sha256sum -- "$temporary" | cut -d ' ' -f 1)
[ "$actual" = "$expected_sha" ] || fail digest_mismatch
if ! ln -- "$temporary" "$destination"; then
    verify_existing
    reply already_present
else
    reply verified
fi
final_sent=1
"""
