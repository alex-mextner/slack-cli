"""Slack's own identities, shared by the exporter and the importer.

Slack serves Slackbot (USLACKBOT) and the "Slack" user (USLACK) that delivers
system notifications (https://docs.slack.dev/changelog/2026/06/17/system-notifications/)
through the ordinary user APIs with is_bot=false and no email, although no person
is behind them. Their messages appear in direct conversations they are not members
of, so they must be classified "system"; the importer accepts a non-member author
in a direct conversation only for a bot or system user.

Archives exported before this classification store them as "human", so the
importer applies SYSTEM_USER_IDS to what it reads instead of trusting the stored
kind.
"""

# Author of an event that carries no source actor at all.
SYSTEM_USER = "SLACK_SYSTEM"
SYSTEM_USER_IDS = frozenset({SYSTEM_USER, "USLACKBOT", "USLACK"})


def user_kind(uid, *, is_bot=False):
    """Return the archive kind of a Slack user: "system", "bot" or "human"."""
    if uid in SYSTEM_USER_IDS:
        return "system"
    return "bot" if is_bot else "human"


def is_bot_id(uid):
    """Slack names an integration's bot with a B... ID; people and system users use U... or W..."""
    return uid.startswith("B")
