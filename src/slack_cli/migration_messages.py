"""Plain-language text for the error codes a person can hit, each with the next step."""

GENERIC = (
    "The migration could not continue. Read the details above, correct the cause named "
    "by the code, then run the preview again before importing."
)

FRIENDLY = {
    # Server operator
    "offline_group_requires_server": "This group exceeds Mattermost's eight-person native group limit. Use import or server-import to preview a private channel with the exact original members.",
    "server_operator_root_required": "Run sudo \"$HOME/.local/bin/slack-cli\" server-import ARCHIVE on the managed ChatApp server; ordinary exports need no administrator privileges.",
    "server_import_busy": "Another operator import is using ChatApp. Wait for its receipt and service restoration before retrying.",
    "operator_archive_changed": "The source archive changed during staging or validation. Copy a stable archive and retry.",
    "operator_staging_disk_headroom": "There is not enough free space in the private server runtime directory to stage this archive.",
    "operator_runtime_directory_unsafe": "The operator runtime directory has unexpected ownership or permissions. Repair it through the server's normal administration workflow.",
    "operator_lock_unsafe": "The operator service lock has unexpected ownership or permissions. Repair it through the server's normal administration workflow.",
    "managed_chatapp_required": "Run this command on the managed ChatApp server, where its local socket and configuration are available.",
    "mattermost_system_admin_required": "Sign in as a Mattermost system administrator, or give the archive to the managed server operator.",
    "native_upload_limit": "This archive exceeds the public upload limit. Use the managed server-import command for the private maintenance import.",
    "operator_credential_pipe_required": "Use server-import --ssh-host from the computer where you signed in. It forwards your selected profile privately; no token copying is needed.",
    "operator_origin_mismatch": "The connected Mattermost profile does not match this server's declared public address.",
    "operator_remote_failed": "The server command did not finish successfully. Review the private progress log and server receipt before retrying; the borrowed login remains connected.",
    "operator_remote_timeout": "The SSH command reached its wait limit. The server may still be restoring ChatApp; inspect its receipt before retrying.",
    "operator_ssh_required": "Install the platform's OpenSSH client to use this optional operator route.",
    "mmctl_version_not_pinned": "Update slack-cli for this Mattermost server version; an unverified native client will not be downloaded.",
    # Reviewing a plan
    "import_plan_changed": "The archive or the destination changed after the preview you approved. Run the preview again, review it, and import that new plan.",
    "attachment_unavailable": "Some attachment files are not in the archive because Slack no longer provided them. Review the missing files in the preview; to import the history without them, allow the gap explicitly (--allow-missing-attachments).",
    "destination_conflicts_require_review": "Messages imported earlier were edited in Mattermost and also changed in Slack. Review the conflicts listed in the preview; the server import does not run while they remain.",
    "native_file_size_limit": "A single attachment is larger than the private maintenance import limit shown in the details, so server-import cannot import it. It is reported, never truncated.",
    # People
    "ambiguous_identity": "More than one Mattermost account matches this Slack user. Add the Slack ID to the identity map with the exact username to use.",
    "identity_username_collision": "A new historical account would take a username that already exists. Map the Slack ID to the existing account in the identity map, or choose another username.",
    "identity_email_collision": "A new account would use an email address that already belongs to another account. Map the Slack ID to that account in the identity map.",
    "identity_username_not_found": "The identity map names a Mattermost username that does not exist. Check its spelling. To create a disabled historical account with that username, add \"new\": true to its row.",
    "identity_match_unconfirmed": "Some authors are matched to existing active accounts only by the email the archive records, and anyone who handled the file could have edited it. Check the matches listed in the preview, then confirm them (--confirm-identity-matches, or the checkbox in the window) or name those accounts in an identity map.",
    "server_import_plan_digest_required": "Run the preview first. After reviewing it, run --execute again with --plan-digest set to the plan_digest the preview printed.",
    "invalid_plan_digest": "The plan digest must be the 64 hexadecimal characters printed as plan_digest by the preview.",
    "invalid_identity_username": "A username in the identity map is not valid for Mattermost: start with a lowercase letter and use 3 to 64 lowercase letters, digits, dots, dashes or underscores.",
    "noninjective_identity_map": "Two Slack users were mapped to the same Mattermost account. Each Slack ID needs its own username in the identity map.",
    "source_identity_requires_mapping": "A message imported earlier is attributed to a different Mattermost account than the archive now implies. Add the Slack ID to the identity map to say which account is right.",
    "historical_identity_requires_mapping": "A historical account from an earlier import cannot be proven to belong to this Slack workspace. Add the Slack ID to the identity map to confirm it.",
    "unmapped_message_author": "An author in the archive has no Mattermost identity. Add the Slack ID to the identity map.",
    "unmapped_reaction_actor": "Someone who reacted in the archive has no Mattermost identity. Add the Slack ID to the identity map.",
    "unmapped_channel_member": "A conversation member in the archive has no Mattermost identity. Add the Slack ID to the identity map.",
    "author_outside_direct_conversation": "A person who is not a member of this direct conversation wrote in it. Review the archive; the author must belong to the conversation.",
    # Conversations and posts
    "channel_name_collision": "Two Slack conversations would get the same Mattermost channel name. The details name them; rename one in Slack and export again, or import them separately.",
    "message_exceeds_native_limit": "A message is longer than Mattermost can store (16,383 characters after conversion). The details name its conversation and Slack time.",
    "native_timestamp_identity_collision": "Two messages in one conversation would share the same millisecond and text, and Mattermost cannot keep both. The details name the conversation and time.",
    "duplicate_destination_source_key": "Two Mattermost posts claim to be the same Slack message. The details name the conversation and time; remove the duplicate before importing again.",
    "reaction_actor_count_mismatch": "A message lists more reacting people than its recorded count, so the archive's reaction data is inconsistent. Export the archive again.",
    "destination_channel_privacy_mismatch": "An existing Mattermost channel has a different privacy setting than the Slack conversation. Rename or remove that channel, then run the preview again.",
    "private_channel_membership_conflict": "A private channel in Mattermost already has members who were not in the Slack conversation. Remove them or import into a new channel.",
    "unbound_destination_channel": "A channel with the expected name exists in Mattermost but was not created by an import. Rename it, then run the preview again.",
    # Mattermost
    "native_import_failed": "The Mattermost import job did not succeed, so nothing is marked complete. Check the job in Mattermost and the report saved with the import receipt, then run the import again; messages already imported are recognised and skipped.",
    "native_import_pending": "The Mattermost import job is still running on the server and was not cancelled. When it finishes, run the same import again: messages already imported are recognised, and the import is verified and completed.",
    "native_import_cancel_failed": "The import was interrupted and its Mattermost job could not be cancelled. The details name the job; check or cancel it in Mattermost before running the import again.",
    "native_import_incomplete": "After the import some messages are still missing in Mattermost. Run the import again to retry them.",
    "mmctl_command_failed": "Mattermost's native import tool rejected the request. The details name the report folder with its exact message.",
    "upload_checkpoint_mismatch": "The saved upload progress belongs to a different archive, server or operator, so it was not reused. Run the import again with a new state folder.",
    "mattermost_api_error": "Mattermost refused a request. Check the status and path in the details, that you are signed in as an administrator, and the server address and team name.",
    "mattermost_https_required": "The Mattermost address must start with https:// (http:// is allowed only for this computer).",
    # Archives
    "unsupported_archive_format": "This file is not a Slack archive made by slack-cli export. Export it again with slack-cli.",
    "unsupported_archive_version": "This archive was made by a newer or unsupported version of slack-cli. Update slack-cli or export it again.",
    "archive_message_count_mismatch": "The archive's message count does not match its messages, so it is damaged or was edited. Export it again.",
    "archive_messages_too_large": "The archive's message list is larger than 1 GiB. Export fewer conversations at a time.",
    "attachment_digest_mismatch": "An attachment does not match the checksum recorded in the archive, so it is damaged or was edited. Export it again.",
    "attachment_size_mismatch": "An attachment is not the size recorded in the archive, so it is damaged or was edited. Export it again.",
    "orphan_thread": "A reply's thread root is missing from the archive, so the thread cannot be imported faithfully. Run slack-cli inspect to list the affected replies, then export again.",
    "nested_thread": "A reply is attached to another reply, which Mattermost cannot represent. Export the archive again.",
    "unsafe_archive_path": "The archive contains a file path that is not allowed, so it was not read. Use an archive made by slack-cli export.",
    "duplicate_archive_member": "The archive lists the same file twice, so it was not read. Use an archive made by slack-cli export.",
    "archive_symlink": "The archive contains a link instead of a file, so it was not read. Use an archive made by slack-cli export.",
    "encrypted_archive_unsupported": "The archive is password-protected, which is not supported. Use an archive made by slack-cli export.",
    "output_already_exists": "The output file already exists and is never overwritten. Choose a new output path.",
}
