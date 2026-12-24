"""#highlights: three messages, edited in place, each with one thread behind it.

    questions  unanswered questions; its thread is the full list
    trending   links people are reacting to; its thread is the longer lists
    digest     the latest daily digest; its thread is the archive

The channel never grows. A card shows a few lines and the detail is one click
away. Card and thread ids live in the highlight_cards table so a restart edits
the same messages, and a card someone deletes is made again.

Everything here is public, so digests and questions only draw on channels that
@everyone can read (see public_channel_ids).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import discord
from discord.ext import tasks

import config
import database
import open_questions
import trending
from logging_config import logger
from message_utils import split_long_message

SITE_URL = "https://www.techfriendcommunity.com"
ARCHIVE_URL = f"{SITE_URL}/highlights"

CARDS = ("digest", "questions", "trending")
THREAD_NAMES = {
    "digest": "📊 Daily digests",
    "questions": "🙋 Open questions",
    "trending": "🔥 Trending links",
}
COLORS = {"digest": 0x8B3CFF, "questions": 0x3B82F6, "trending": 0xF97316}

TOP_STORIES = 3
EARLIER_DAYS = 2
LINK_ROWS = 3
QUESTION_ROWS = 4
THREAD_ROWS = 15
WEEK_MINUTES = 10080  # longest auto-archive Discord allows
RESCAN_SECONDS = 86400

discord_client: Optional[discord.Client] = None
tracker = trending.Tracker()
_lock = asyncio.Lock()
_NO_PINGS = discord.AllowedMentions.none()


def set_discord_client(client) -> None:
    global discord_client
    discord_client = client


def channel_id() -> Optional[int]:
    raw = str(getattr(config, "highlights_channel_id", None) or "").strip()
    return int(raw) if raw.isdigit() else None


def enabled() -> bool:
    return channel_id() is not None and discord_client is not None


# -- what may be shown -------------------------------------------------------
def _is_public(channel) -> bool:
    if isinstance(channel, discord.Thread):
        if channel.type is discord.ChannelType.private_thread:
            return False
        channel = channel.parent
    if channel is None or getattr(channel, "guild", None) is None:
        return False
    perms = channel.permissions_for(channel.guild.default_role)
    return bool(perms.view_channel and perms.read_message_history)


async def public_channel_ids(ids: Iterable[Any]) -> set:
    """The ids (as strings) of channels @everyone can read. Unknown means no."""
    public = set()
    for raw in {str(i) for i in ids}:
        try:
            channel = discord_client.get_channel(int(raw)) or await discord_client.fetch_channel(int(raw))
        except (ValueError, discord.HTTPException, discord.InvalidData):
            continue
        if _is_public(channel):
            public.add(raw)
    return public


# -- card storage ------------------------------------------------------------
def _load(name: str) -> Dict[str, Any]:
    with database.get_connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS highlight_cards (name TEXT PRIMARY KEY, state TEXT NOT NULL)"
        )
        row = conn.execute("SELECT state FROM highlight_cards WHERE name = ?", (name,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save(name: str, state: Dict[str, Any]) -> None:
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO highlight_cards (name, state) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET state = excluded.state",
            (name, json.dumps(state)),
        )
        conn.commit()


def _digest(value: Any) -> str:
    return hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


LAYOUT = 2  # raise when _layout changes, so existing cards are redrawn


@dataclass
class CardContent:
    """Markdown blocks with a divider between each, a small print line, and link buttons."""

    blocks: List[str]
    buttons: List[tuple]
    note: str = ""


def _layout(name: str, content: CardContent) -> discord.ui.LayoutView:
    box = discord.ui.Container(accent_colour=COLORS[name])
    for i, block in enumerate(content.blocks):
        if i:
            box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.TextDisplay(block))
    if content.buttons:
        row = discord.ui.ActionRow()
        for label, emoji, url in content.buttons:
            row.add_item(discord.ui.Button(label=label, emoji=emoji, url=url))
        box.add_item(row)
    updated = f"updated <t:{int(datetime.now(timezone.utc).timestamp())}:R>"
    box.add_item(discord.ui.TextDisplay(f"-# {content.note} · {updated}" if content.note else f"-# {updated}"))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    return view


def _link(label: str, url: str) -> str:
    return f"[{label}]({url.replace('(', '%28').replace(')', '%29')})"


class Card:
    def __init__(self, name: str, message, thread, state: Dict[str, Any], created: bool):
        self.name = name
        self.message = message
        self.thread = thread
        self.state = state
        self.created = created

    async def show(self, content: "CardContent") -> None:
        """Edit the card, but only when something on it changed."""
        mark = _digest([LAYOUT, content.blocks, content.buttons, content.note])
        if self.state.get("shown") == mark:
            return
        # Clearing content and embeds lets a card made with an older layout switch over.
        await self.message.edit(content=None, embeds=[], view=_layout(self.name, content))
        self.state["shown"] = mark
        _save(self.name, self.state)

    async def show_list(self, parts: List[str]) -> None:
        """Keep the thread's opening messages equal to `parts`, edited in place."""
        mark = _digest(parts)
        if self.state.get("listed") == mark:
            return
        if self.thread.archived:
            await self.thread.edit(archived=False)
        ids = list(self.state.get("parts") or [])
        kept = []
        for i, part in enumerate(parts):
            if i < len(ids):
                try:
                    await self.thread.get_partial_message(ids[i]).edit(content=part, suppress=True)
                    kept.append(ids[i])
                    continue
                except discord.NotFound:
                    pass
            sent = await self.thread.send(part, allowed_mentions=_NO_PINGS, suppress_embeds=True)
            kept.append(sent.id)
        for extra in ids[len(parts):]:
            try:
                await self.thread.get_partial_message(extra).delete()
            except discord.NotFound:
                pass
        self.state["parts"] = kept
        self.state["listed"] = mark
        _save(self.name, self.state)


async def _open_card(name: str) -> Card:
    """The card's message and thread, created if this is the first run or one is gone."""
    channel = discord_client.get_channel(channel_id()) or await discord_client.fetch_channel(channel_id())
    state = _load(name)
    message = thread = None
    if state.get("channel_id") == channel.id:
        try:
            message = await channel.fetch_message(state["message_id"])
        except discord.NotFound:
            logger.warning("highlights: the %s card is gone, making it again", name)
    if message is None:
        message = await channel.send(
            view=_layout(name, CardContent([f"## {THREAD_NAMES[name]}\nLoading…"], [])),
            allowed_mentions=_NO_PINGS,
        )
        state = {"channel_id": channel.id, "message_id": message.id}
        _save(name, state)
    elif state.get("thread_id"):
        try:
            thread = discord_client.get_channel(state["thread_id"]) or await discord_client.fetch_channel(
                state["thread_id"]
            )
        except discord.NotFound:
            logger.warning("highlights: the %s thread is gone, making it again", name)
            # A thread keeps its parent's id, so a parent can only ever have one.
            await message.delete()
            _save(name, {})
            return await _open_card(name)
    created = thread is None
    if created:
        thread = await message.create_thread(name=THREAD_NAMES[name], auto_archive_duration=WEEK_MINUTES)
        state["thread_id"] = thread.id
        _save(name, state)
    return Card(name, message, thread, state, created)


# -- digest ------------------------------------------------------------------
_BULLET = re.compile(r"^\s*[-*•]\s+\*\*(.+?)\*\*\s*(.*)$")
_SOURCE = re.compile(r"\[source\]\(\s*<?(https?://[^\s<>)]+)>?\s*\)", re.I)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip(" ,;.") + "…"


def top_stories(summary_text: str) -> List[Dict[str, Optional[str]]]:
    """The digest's highlight bullets as {topic, detail, url}. Links are a later section."""
    stories = []
    for line in (summary_text or "").splitlines():
        found = _BULLET.match(line)
        if not found:
            if stories and line.strip():
                break  # the next section's heading
            continue
        topic, rest = found.groups()
        source = _SOURCE.search(rest)
        rest = _SOURCE.sub("", rest)
        rest = re.sub(r"<t:\d+(?::\w)?>", "", rest)
        rest = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", rest)
        # "… - **`name`** / **`name`**" credits the author; the card has no room.
        rest = re.sub(r"[-–—\s]*(?:\*\*`[^`]+`\*\*[\s/,&]*)+\s*$", "", rest.strip())
        rest = re.sub(r"[*`]", "", rest)
        rest = re.sub(r"\s+", " ", rest).strip(" -–—:")
        topic = re.sub(r"[*`\[\]]", "", topic).strip(" :")
        stories.append({"topic": topic, "detail": rest, "url": source.group(1) if source else None})
    return stories


def _day(date: str) -> str:
    return datetime.strptime(date, "%Y-%m-%d").strftime("%A, %B %d").replace(" 0", " ")


def _short_day(date: str) -> str:
    return datetime.strptime(date, "%Y-%m-%d").strftime("%a, %b %d").replace(" 0", " ")


def recent_digests(limit: int = 3) -> List[Dict[str, Any]]:
    """Automated server-wide digests, newest day first, the day's last run only."""
    with database.get_connection() as conn:
        rows = conn.execute(
            """
            SELECT date, summary_text, message_count, active_users
            FROM channel_summaries
            WHERE metadata LIKE '%"all_active_channels"%'
            ORDER BY date DESC, created_at DESC LIMIT ?
            """,
            (limit * 4,),
        ).fetchall()
    days: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        days.setdefault(row["date"], dict(row))
    return list(days.values())[:limit]


def build_digest_card(digests: List[Dict[str, Any]], jumps: Dict[str, str]) -> CardContent:
    archive = ("All past highlights", "🗂️", ARCHIVE_URL)
    if not digests:
        return CardContent(["## 📊 Daily digest\nThe first digest is on its way."], [archive])
    latest = digests[0]
    stories = []
    for story in top_stories(latest["summary_text"])[:TOP_STORIES]:
        topic = _shorten(story["topic"], 70)
        text = f"**{_link(topic, story['url']) if story['url'] else topic}**"
        if story["detail"]:
            text += f"\n-# {_shorten(story['detail'], 100)}"
        stories.append(text)
    if not stories:
        stories = [_shorten(re.sub(r"[*`#]", "", latest["summary_text"]).strip(), 300)]
    blocks = [f"## 📊 Daily digest\n-# {_day(latest['date'])}", "\n".join(stories)]
    earlier = []
    for old in digests[1 : 1 + EARLIER_DAYS]:
        url = jumps.get(old["date"]) or f"{ARCHIVE_URL}/{old['date']}"
        topics = " · ".join(_shorten(s["topic"], 32) for s in top_stories(old["summary_text"])[:2])
        earlier.append(f"**{_link(_short_day(old['date']), url)}**\n-# {topics}".rstrip("\n-# "))
    if earlier:
        blocks.append("\n".join(earlier))
    page = f"{ARCHIVE_URL}/{latest['date']}"
    return CardContent(
        blocks,
        [("Read full digest", "📖", jumps.get(latest["date"]) or page), archive],
        f"{latest['message_count']} messages · {latest['active_users']} people",
    )


async def _split(text: str) -> List[str]:
    """Break between lines, so a bullet stays whole; only an oversized line is cut."""
    lines: List[str] = []
    for line in text.strip().split("\n"):
        lines += [line] if len(line) <= 1900 else await split_long_message(line)
    return _pack(lines)


async def _post_digest(card: Card, date: str, summary_text: str, extra: Optional[str] = None) -> None:
    if card.thread.archived:
        await card.thread.edit(archived=False)
    first = None
    text = f"# {_day(date)}\n{summary_text}"
    parts = await _split(text)
    if extra:
        parts += await _split(extra)
    for part in parts:
        sent = await card.thread.send(part, allowed_mentions=_NO_PINGS, suppress_embeds=True)
        first = first or sent
    jumps = dict(card.state.get("jumps") or {})
    jumps[date] = first.jump_url
    card.state["jumps"] = dict(sorted(jumps.items())[-10:])
    _save(card.name, card.state)


async def _seed_digests(card: Card, skip: Optional[str] = None) -> None:
    """A new thread opens with the last few days rather than empty."""
    for old in reversed(recent_digests(1 + EARLIER_DAYS)):
        if old["date"] != skip:
            await _post_digest(card, old["date"], old["summary_text"])


async def _show_digest(card: Card) -> None:
    await card.show(build_digest_card(recent_digests(1 + EARLIER_DAYS), card.state.get("jumps") or {}))


async def publish_digest(date: str, summary_text: str, points_text: Optional[str] = None) -> bool:
    """Add a digest to the thread and put it on the card. False: post it elsewhere."""
    if not enabled():
        return False
    async with _lock:
        try:
            card = await _open_card("digest")
            if card.created:
                await _seed_digests(card, skip=date)
            await _post_digest(card, date, summary_text, points_text)
        except Exception:
            logger.error("highlights: could not post the digest", exc_info=True)
            return False
        try:
            await _show_digest(card)
        except Exception:
            logger.error("highlights: digest posted, but its card did not update", exc_info=True)
    logger.info("highlights: posted the digest for %s", date)
    return True


async def announce_digest(general_channel) -> None:
    """One line a day in #general. Editing a card marks nothing unread."""
    latest = recent_digests(1)
    if not latest or general_channel is None:
        return
    jump = (_load("digest").get("jumps") or {}).get(latest[0]["date"])
    topics = " · ".join(_shorten(s["topic"], 50) for s in top_stories(latest[0]["summary_text"])[:3])
    text = f"📊 **Today's highlights** are in <#{channel_id()}>"
    if topics:
        text += f": {topics}"
    if jump:
        text += f" — [read]({jump})"
    try:
        await general_channel.send(text, allowed_mentions=_NO_PINGS, suppress_embeds=True)
    except discord.HTTPException:
        logger.error("highlights: could not post the #general pointer", exc_info=True)


# -- open questions ----------------------------------------------------------
async def current_questions(now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Unanswered questions from public channels, newest first."""
    now = now or datetime.now(timezone.utc)
    hours = int(getattr(config, "open_questions_lookback_hours", 24))
    limit = int(getattr(config, "open_questions_limit", 12))
    by_channel = database.get_messages_for_time_range(now - timedelta(hours=hours), now)
    public = await public_channel_ids(by_channel)
    guild_id = getattr(config, "bridge_guild_id", None) or "1010083670599671838"
    found = open_questions.scout_questions(
        {k: v for k, v in by_channel.items() if str(k) in public}, guild_id=guild_id, limit=200
    )
    return found[::-1][:limit]


def build_questions_card(questions: List[Dict[str, Any]], thread_url: str) -> CardContent:
    note = "Reply to a question to clear it"
    if not questions:
        return CardContent(["## 🙋 Open questions\nAll caught up. No unanswered questions right now."], [], note)
    rows = [
        f"**{_link(trending.clean_title(q.get('excerpt') or '', 100), q['url'])}**\n"
        f"-# {trending.clean_title(q.get('author_name') or 'someone', 30)} in #{q.get('channel_name') or 'general'}"
        for q in questions[:QUESTION_ROWS]
    ]
    count = len(questions)
    label = f"See all {count}" if count > QUESTION_ROWS else "Details"
    return CardContent(
        [f"## 🙋 Open questions\n-# {count} waiting for an answer from the last 24 hours", "\n".join(rows)],
        [(label, "💬", thread_url)],
        note,
    )


def _pack(lines: List[str], limit: int = 1900) -> List[str]:
    """Join lines into as few messages as fit, never splitting a line."""
    parts: List[str] = []
    for line in lines:
        if parts and len(parts[-1]) + 1 + len(line) <= limit:
            parts[-1] += "\n" + line
        else:
            parts.append(line)
    return [p for p in parts if p.strip()]


async def _refresh_questions() -> None:
    questions = await current_questions()
    card = await _open_card("questions")
    body = open_questions.thread_body(questions) if questions else "All caught up. Nothing is waiting on an answer."
    # Wrapped links do not unfurl into a wall of previews.
    body = re.sub(r"(?<![<(])(https://discord\.com/channels/\S+)", r"<\1>", body)
    await card.show_list(_pack(body.split("\n")))
    await card.show(build_questions_card(questions, card.thread.jump_url))


# -- trending ----------------------------------------------------------------
def build_trending_card(rows: List[Dict[str, Any]], thread_url: str) -> CardContent:
    lines = [trending.render_row(i, row, stacked=True) for i, row in enumerate(rows[:LINK_ROWS], 1)]
    return CardContent(
        [
            "## 🔥 Trending links\n-# What people are voting on, replying to and sharing",
            "\n".join(lines) or "Nothing has picked up votes or replies yet.",
        ],
        [("See more", "📈", thread_url), ("All links", "🔗", f"{SITE_URL}/resources")],
        "Vote 🔼 on a link to move it up",
    )


def trending_lists(today: List[Dict[str, Any]], week: List[Dict[str, Any]]) -> List[str]:
    lines = ["🔼 upvotes · 😄 other reactions · 💬 people replying · 🔁 people sharing", ""]
    for heading, rows in (("Last 24 hours", today), ("Last 7 days", week)):
        lines.append(f"## {heading}")
        lines += [trending.render_row(i, r) for i, r in enumerate(rows[:THREAD_ROWS], 1)] or ["Nothing yet."]
    return _pack(lines)


async def _refresh_trending() -> None:
    channel = discord_client.get_channel(channel_id())
    guild = channel.guild
    sources = [
        c for c in guild.text_channels
        if c.id != channel.id and not c.is_nsfw() and _is_public(c)
    ]
    tracker.channel_ids = {c.id for c in sources}
    tracker.bot_id = discord_client.user.id
    if datetime.now().timestamp() - tracker.last_scan > RESCAN_SECONDS:
        await tracker.scan(sources)
    tracker.prune()
    await tracker.refresh(discord_client)
    hot = tracker.ranked(hours=24 * 7, decay=True)
    today = tracker.ranked(hours=24)
    week = tracker.ranked(hours=24 * 7)
    await tracker.fill_titles(discord_client, hot[:LINK_ROWS] + today[:THREAD_ROWS] + week[:THREAD_ROWS])
    card = await _open_card("trending")
    await card.show_list(trending_lists(today, week))
    await card.show(build_trending_card(hot, card.thread.jump_url))


# -- upkeep ------------------------------------------------------------------
async def _refresh_digest() -> None:
    card = await _open_card("digest")
    if card.created:
        await _seed_digests(card)
    await _show_digest(card)


async def refresh() -> None:
    """Bring every card up to date. One failing card does not stop the others."""
    if not enabled():
        return
    async with _lock:
        for name, step in (
            # First run posts them in this order. The digest goes last because
            # Discord opens a channel at the bottom.
            ("questions", _refresh_questions),
            ("trending", _refresh_trending),
            ("digest", _refresh_digest),
        ):
            try:
                await step()
            except Exception:
                logger.error("highlights: could not refresh the %s card", name, exc_info=True)


@tasks.loop(minutes=15)
async def highlights_refresh():
    await refresh()


def start(client) -> None:
    """Call from on_ready. Runs again on a reconnect, which may have missed events."""
    set_discord_client(client)
    if not enabled():
        return
    tracker.last_scan = 0.0
    if not highlights_refresh.is_running():
        highlights_refresh.start()
        logger.info("Started #highlights refresh task")


def on_message(message, repost_author: Optional[str] = None) -> None:
    _safely(tracker.note_message, message, repost_author)


def on_reaction(payload) -> None:
    _safely(tracker.note_reaction, payload.message_id)


def on_delete(message_ids: Iterable[int]) -> None:
    _safely(tracker.drop, message_ids)


def _safely(fn, *args) -> None:
    if not enabled():
        return
    try:
        fn(*args)
    except Exception:
        logger.error("highlights: event ignored", exc_info=True)
