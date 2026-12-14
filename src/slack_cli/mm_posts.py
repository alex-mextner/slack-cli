"""Read complete timestamp groups through Mattermost's exclusive before cursor."""
from urllib.parse import quote, urlencode
from .migration_common import require


PAGE_SIZE = 200


def _records(payload, channel_id, ceiling):
    require(isinstance(payload, dict), "mattermost_post_page_invalid", channel_id=channel_id)
    order, posts = payload.get("order"), payload.get("posts")
    require(isinstance(order, list) and isinstance(posts, dict), "mattermost_post_page_invalid")
    require(all(isinstance(pid, str) and pid for pid in order), "mattermost_post_page_invalid")
    require(len(order) <= PAGE_SIZE and len(set(order)) == len(order), "mattermost_post_page_invalid")
    result = []
    for pid in order:
        post = posts.get(pid)
        require(isinstance(post, dict), "mattermost_post_page_invalid")
        require(post.get("id") == pid and post.get("channel_id") == channel_id,
                "mattermost_post_page_invalid", channel_id=channel_id)
        created = post.get("create_at")
        require(type(created) is int and created >= 0, "mattermost_post_page_invalid")
        require(ceiling is None or created < ceiling, "mattermost_posts_cursor_mismatch")
        result.append(post)
    times = [row["create_at"] for row in result]
    require(times == sorted(times, reverse=True), "mattermost_post_page_invalid")
    return result


def _complete_groups(records, channel_id):
    if len(records) < PAGE_SIZE:
        return records, set(), True
    oldest = records[-1]["create_at"]
    complete = [row for row in records if row["create_at"] > oldest]
    require(complete, "mattermost_timestamp_group_exceeds_page",
            channel_id=channel_id, timestamp=oldest, count=len(records))
    held = {row["id"] for row in records if row["create_at"] == oldest}
    return complete, held, False


def iter_posts(client, channel_id):
    cursor, ceiling, held, seen = None, None, set(), set()
    while True:
        query = {"page": 0, "per_page": PAGE_SIZE,
                 "skipFetchThreads": "true", "collapsedThreads": "false"}
        if cursor is not None:
            query["before"] = cursor
        path = "/channels/" + quote(channel_id, safe="") + "/posts?" + urlencode(query)
        records = _records(client.request("GET", path), channel_id, ceiling)
        require(held <= {row["id"] for row in records},
                "mattermost_posts_history_changed", channel_id=channel_id)
        complete, held, finished = _complete_groups(records, channel_id)
        for post in complete:
            require(post["id"] not in seen, "mattermost_posts_repeated_page")
            seen.add(post["id"])
            yield post
        if finished:
            return
        # The native cursor is strictly older by milliseconds. Keep the oldest
        # group for the next page so equal-time posts cannot fall through it.
        cursor, ceiling = complete[-1]["id"], complete[-1]["create_at"]
