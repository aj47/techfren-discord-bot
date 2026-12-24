import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bridge
import highlights as hl
import trending as tr

DIGEST = """**🔥 Highlights**

• **Tern explained** - Neo terminal. **`pierre`** runs it - **`lord`** / **`alex`** <t:1798042072:t> [source](<https://discord.com/channels/1/2/3>)
• **Cache tip** - 10x lower cost - **`tazr.dev`** <t:1798052447:t> [source](<https://discord.com/channels/1/2/4>)

**💡 Links Worth Checking**

• **[not.a.story](<https://x.test>)** - nope
"""


# -- digest card --------------------------------------------------------------
def test_top_stories_drops_credits_and_stops_at_links():
    stories = hl.top_stories(DIGEST)
    assert stories == [
        {"topic": "Tern explained", "detail": "Neo terminal. pierre runs it", "url": "https://discord.com/channels/1/2/3"},
        {"topic": "Cache tip", "detail": "10x lower cost", "url": "https://discord.com/channels/1/2/4"},
    ]


def _digest(date):
    return {"date": date, "summary_text": DIGEST, "message_count": 5, "active_users": 2}


def test_digest_card_has_two_earlier_days_and_archive_link():
    days = [_digest(d) for d in ("2026-12-23", "2026-12-22", "2026-12-21", "2026-12-20")]
    card = hl.build_digest_card(days, {"2026-12-23": "https://jump/23", "2026-12-22": "https://jump/22"})
    head, stories, earlier = card.blocks
    assert "Wednesday, December 23" in head
    assert "**[Tern explained](https://discord.com/channels/1/2/3)**" in stories
    assert "https://jump/22" in earlier
    assert f"{hl.ARCHIVE_URL}/2026-12-21" in earlier  # no thread post: the site has it
    assert "Dec 20" not in earlier
    assert [b[2] for b in card.buttons] == ["https://jump/23", hl.ARCHIVE_URL]


def test_questions_card():
    qs = [{"author_name": "a", "excerpt": f"how do I {i}?", "url": f"https://q/{i}"} for i in range(8)]
    card = hl.build_questions_card(qs, "https://thread")
    assert "8 waiting" in card.blocks[0] and card.blocks[1].count("https://q/") == hl.QUESTION_ROWS
    assert card.buttons[0][0] == "See all 8"
    assert "All caught up" in hl.build_questions_card([], "https://thread").blocks[0]


def test_layout_is_valid_and_within_discords_text_limit():
    long = {"author_name": "a" * 40, "excerpt": "w " * 200, "url": "https://discord.com/channels/" + "9" * 60}
    card = hl.build_questions_card([long] * 12, "https://thread")
    view = hl._layout("questions", card)
    assert view.has_components_v2() and view.content_length() <= 4000
    assert len(view.to_components()) == 1


def test_pack_never_splits_a_line_or_returns_blank():
    lines = ["x" * 900] * 5 + [""]
    parts = hl._pack(lines)
    assert all(0 < len(p.strip()) <= 1900 for p in parts)
    assert "".join(parts).count("x") == 4500


# -- cards on Discord ----------------------------------------------------------
class FakeThread:
    def __init__(self, tid):
        self.id, self.archived, self.sent, self.jump_url = tid, False, {}, f"https://t/{tid}"
        self.next = tid * 100

    async def send(self, content, **_):
        self.next += 1
        self.sent[self.next] = content
        return NS(id=self.next, jump_url=f"https://m/{self.next}")

    def get_partial_message(self, mid):
        async def edit(content, **_):
            if mid not in self.sent:
                raise discord.NotFound(MagicMock(status=404), "gone")
            self.sent[mid] = content

        async def delete():
            self.sent.pop(mid, None)

        return NS(edit=edit, delete=delete)


class FakeChannel:
    id = 99

    def __init__(self):
        self.messages, self.threads, self.n = {}, {}, 0

    async def send(self, **_):
        self.n += 1
        mid = self.n

        async def create_thread(**_):
            self.threads[mid] = FakeThread(mid)
            return self.threads[mid]

        async def delete():
            del self.messages[mid]

        self.messages[mid] = NS(id=mid, edit=AsyncMock(), create_thread=create_thread, delete=delete)
        return self.messages[mid]

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(MagicMock(status=404), "gone")
        return self.messages[mid]


@pytest.fixture
def channel():
    ch, store = FakeChannel(), {}
    client = MagicMock()
    client.get_channel = lambda i: ch if i == 99 else ch.threads.get(i)
    client.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    with (
        patch.object(hl.config, "highlights_channel_id", "99"),
        patch.object(hl, "discord_client", client),
        patch.object(hl, "_load", lambda n: json.loads(store.get(n, "{}"))),
        patch.object(hl, "_save", lambda n, s: store.__setitem__(n, json.dumps(s))),
        patch.object(hl, "_lock", asyncio.Lock()),
        patch.object(hl, "recent_digests", lambda n=3: [_digest("2026-12-23"), _digest("2026-12-22")][:n]),
    ):
        yield ch


def test_publish_reuses_one_message_and_seeds_once(channel):
    async def go():
        assert await hl.publish_digest("2026-12-23", DIGEST)
        assert await hl.publish_digest("2026-12-23", DIGEST)

    asyncio.run(go())
    assert list(channel.messages) == [1]
    posts = list(channel.threads[1].sent.values())
    assert [p.split("\n")[0] for p in posts] == [
        "# Tuesday, December 22", "# Wednesday, December 23", "# Wednesday, December 23",
    ]


def test_deleted_card_or_thread_is_made_again(channel):
    async def go():
        await hl._refresh_digest()
        del channel.messages[1]
        await hl._refresh_digest()
        assert list(channel.messages) == [2]
        channel.threads.clear()
        await hl._refresh_digest()

    asyncio.run(go())
    assert list(channel.messages) == [3] and list(channel.threads) == [3]


def test_unchanged_card_is_not_edited_again(channel):
    async def go():
        await hl._refresh_digest()
        await hl._refresh_digest()

    asyncio.run(go())
    assert channel.messages[1].edit.await_count == 1


def test_list_is_edited_grown_and_shrunk_in_place(channel):
    async def go():
        for parts in (["a"], ["a2", "b"], ["c"]):
            card = await hl._open_card("trending")
            await card.show_list(parts)

    asyncio.run(go())
    assert list(channel.threads[1].sent.values()) == ["c"]


def test_publish_reports_failure_so_the_digest_falls_back(channel):
    channel.send = AsyncMock(side_effect=RuntimeError("down"))
    assert asyncio.run(hl.publish_digest("2026-12-23", DIGEST)) is False


def test_private_and_unknown_channels_are_not_public():
    def ch(view):
        c = MagicMock()
        c.permissions_for.return_value = NS(view_channel=view, read_message_history=True)
        return c

    known = {1: ch(True), 2: ch(False)}
    client = MagicMock(get_channel=known.get)
    client.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    with patch.object(hl, "discord_client", client):
        assert asyncio.run(hl.public_channel_ids(["1", "2", "3", "x"])) == {"1"}


# -- trending -----------------------------------------------------------------
def _msg(mid, content, author=10, channel=5, reply_to=None, bot=False, age_h=1.0):
    return NS(
        id=mid, content=content, type=None, reactions=[], embeds=[],
        author=NS(id=author, bot=bot), channel=NS(id=channel, name="ai-models"),
        created_at=datetime.fromtimestamp(time.time() - age_h * 3600, timezone.utc),
        reference=NS(message_id=reply_to) if reply_to else None, jump_url=f"https://j/{mid}",
    )


@pytest.fixture
def tracker():
    t = tr.Tracker()
    t.channel_ids, t.bot_id = {5}, 1
    return t


def test_same_post_groups_across_x_mirrors_and_tracking():
    a = tr.normalize_url("https://fixupx.com/u/status/12/en?s=20")
    b = tr.normalize_url("https://twitter.com/u/status/12")
    assert a == b == ("x:12", "https://x.com/u/status/12")
    assert tr.normalize_url("https://www.a.com/p/?utm_source=x")[0] == tr.normalize_url("https://a.com/p")[0]
    assert tr.normalize_url("https://discord.com/oauth2/authorize?client_id=1") is None


def test_sharer_cannot_vote_their_own_link_up(tracker):
    tracker.note_message(_msg(1, "https://a.com/x"))
    tracker.items[1].up = {"10"}
    assert tracker.ranked(hours=24) == []
    tracker.items[1].up.add("11")
    assert tracker.ranked(hours=24)[0]["up"] == 1


def test_replies_threads_and_reshares_count_people(tracker):
    tracker.note_message(_msg(1, "https://a.com/x"))
    for mid, who in ((2, 11), (3, 11), (4, 10)):
        tracker.note_message(_msg(mid, "nice", author=who, reply_to=1))
    tracker.note_message(_msg(5, "in thread", author=12, channel=1))
    tracker.note_message(_msg(6, "https://a.com/x?utm_medium=y", author=13))
    row = tracker.ranked(hours=24)[0]
    assert (row["replies"], row["sharers"]) == (2, 2)


def test_bot_posts_only_count_as_reposts(tracker):
    tracker.note_message(_msg(1, "https://a.com/x", author=1, bot=True))
    tracker.note_message(_msg(2, "🔗 **ada** posted:\nhttps://fixupx.com/u/status/9", author=1, bot=True))
    tracker.note_message(_msg(3, "https://a.com/y", channel=6))
    assert list(tracker.items) == [2]


def test_decay_lets_a_fresh_link_pass_an_old_one(tracker):
    tracker.note_message(_msg(1, "https://a.com/old", age_h=120))
    tracker.note_message(_msg(2, "https://a.com/new"))
    tracker.items[1].up, tracker.items[2].up = {"11", "12"}, {"11"}
    assert [r["share"].message_id for r in tracker.ranked(hours=168)] == [1, 2]
    assert [r["share"].message_id for r in tracker.ranked(hours=168, decay=True)] == [2, 1]


def test_row_cannot_be_broken_by_a_title(tracker):
    tracker.note_message(_msg(1, "https://a.com/x_(y)"))
    tracker.items[1].up, tracker.items[1].title = {"11"}, tr.clean_title("](http://evil) **hi** @everyone")
    line = tr.render_row(1, tracker.ranked(hours=24)[0])
    assert "evil" not in line and "**" not in line and "x_%28y%29" in line


# -- website mirror -------------------------------------------------------------
def test_site_gets_the_last_automated_digest_not_a_members_recap():
    def row(text, automated, at):
        return {"channel_id": "5", "channel_name": "general", "date": "2026-12-23", "summary_text": text,
                "message_count": 1, "active_users": 1, "created_at": at, "automated": automated}

    rows = [row("asked", False, "2026-12-24T18"), row("morning", True, "2026-12-24T16"), row("midnight", True, "2026-12-24T00")]
    b = bridge.Bridge("https://x", "s", None, set())
    b.channel_ids = {5}
    with patch("database.get_recent_channel_summaries", return_value=rows):
        assert [r["summaryText"] for r in b._summary_rows()] == ["morning"]


def test_titles_drop_x_counters_and_opaque_paths():
    embed = NS(title=None, author=NS(name="Jay (@jay)"), description="can't opt out\n\n**[💬](https://x.com/i) 24 [🔁](https://x.com/r) 24**")
    assert tr.title_from_embeds(NS(embeds=[embed]), "x:1") == "Jay: can't opt out"
    assert tr.fallback_title("https://drive.google.com/file/d/15GqmvAqDfPzB1/view") == "drive.google.com"
    assert tr.fallback_title("https://huggingface.co/laion/Voice-Converter") == "huggingface.co: Voice-Converter"


def test_digest_is_split_between_bullets():
    text = "\n".join(f"• **Topic {i}** - one. Two. {'z' * 300}" for i in range(20))
    parts = asyncio.run(hl._split(text))
    assert len(parts) > 1 and all(p.startswith("• **Topic") and len(p) <= 1900 for p in parts)
    assert "\n".join(parts) == text
