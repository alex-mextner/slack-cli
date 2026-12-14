"""Exact native audit notice and account-preservation acceptance."""
from collections import Counter
import time


def account_profiles(client, user_ids):
    volatile = {"update_at", "last_login", "last_activity_at"}
    return {row["id"]: {key: value for key, value in row.items() if key not in volatile}
            for row in client.users() if row["id"] in user_ids}


def notice_signature(post):
    affected = post.get("props", {}).get("addedUserId", post["user_id"])
    return post["type"], post["channel_name"], post["user_id"], affected


def expected_signatures(plan):
    return Counter((row["post_type"], row["channel_name"], row["actor_id"], row["user_id"]) for row in plan)


def assert_notices(posts, plan):
    actual = Counter(notice_signature(post) for post in posts.values())
    expected = expected_signatures(plan)
    assert actual == expected, {"unexpected": list((actual - expected).elements()),
                                "missing": list((expected - actual).elements())}
    return len(posts)


def team_channels(client, name):
    team = client.request("GET", "/teams/name/" + name)
    return [row for row in client.channels() if row.get("team_id") == team["id"]]


def notice_inventory(client, team):
    result = {}
    for channel in team_channels(client, team):
        for post in client.posts(channel["id"]):
            if post.get("type"):
                result[post["id"]] = {**post, "channel_name": channel["name"]}
    return result


def membership_inventory(client, team):
    return {row["id"]: sorted(member["user_id"] for member in client.members(row["id"]))
            for row in team_channels(client, team)}


def wait_notices(client, team, plan):
    expected = expected_signatures(plan)
    deadline = time.monotonic() + 5
    while True:
        posts = notice_inventory(client, team)
        actual = Counter(notice_signature(post) for post in posts.values())
        assert not (actual - expected), "Unexpected native audit notice"
        if actual == expected or time.monotonic() >= deadline:
            assert_notices(posts, plan)
            return posts
        time.sleep(0.1)
