"""Which shared links the community is reacting to.

Upvotes alone are too sparse to rank on: in one week of December 2026, 19 of 191
links had any and one had two. So a link is scored on the *people* who engaged
with it: upvotes, other reactions, replies, and members who shared the same link
again. Counting people rather than events, and never the person who shared it,
stops one enthusiastic member from filling the list.

The tracker reads a week of history once, then keeps itself current from the
gateway events bot.py passes in. Only messages whose reactions changed are
fetched again.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

import discord

import link_votes
from logging_config import logger

WINDOW_DAYS = 7
HALF_LIFE_HOURS = 36
MAX_REPLY_PEOPLE = 5

_X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "fixupx.com", "fxtwitter.com",
            "vxtwitter.com", "fixvx.com", "nitter.net"}
_X_STATUS = re.compile(r"^/([^/]+)/status/(\d+)")
_TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|igshid|igsh|si|mc_cid|mc_eid|ref_src|ref_url)$", re.I)
_SKIP_HOSTS = ("discord.com", "discord.gg", "discordapp.com", "discord.new")
_REPOST = re.compile(r"\*\*(.+?)\*\*\s+posted:")


@dataclass
class Share:
    message_id: int
    channel_id: int
    channel_name: str
    author: str
    url: str
    key: str
    created: float
    jump: str
    title: Optional[str] = None
    title_checked: bool = False
    up: set = field(default_factory=set)
    down: set = field(default_factory=set)
    react: set = field(default_factory=set)
    replies: set = field(default_factory=set)


def normalize_url(url: str) -> Optional[tuple]:
    """(key, display url), or None for a link that is not worth ranking."""
    url = url.rstrip(".,;:!?'\"*_>")
    if url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return None
    if any(host == h or host.endswith("." + h) for h in _SKIP_HOSTS):
        return None
    if host in _X_HOSTS:
        m = _X_STATUS.match(parts.path)
        if m:
            return f"x:{m.group(2)}", f"https://x.com/{m.group(1)}/status/{m.group(2)}"
    query = parse_qsl(parts.query, keep_blank_values=True)
    if host == "youtu.be" and parts.path.strip("/"):
        vid = parts.path.strip("/")
        return f"yt:{vid}", f"https://www.youtube.com/watch?v={vid}"
    if host in ("youtube.com", "m.youtube.com") and dict(query).get("v"):
        vid = dict(query)["v"]
        return f"yt:{vid}", f"https://www.youtube.com/watch?v={vid}"
    kept = urlencode([(k, v) for k, v in query if not _TRACKING.match(k)])
    tail = f"?{kept}" if kept else ""
    key = f"{host}{parts.path.rstrip('/')}{tail}"
    return key, f"{parts.scheme}://{parts.netloc}{parts.path}{tail}"


def pick_link(content: str) -> Optional[tuple]:
    for raw in link_votes._URL.findall(content or ""):
        if link_votes.is_resource_url(raw):
            found = normalize_url(raw)
            if found:
                return found
    return None


def clean_title(text: str, limit: int = 80) -> str:
    """One line of plain text that cannot break out of a markdown link label."""
    text = re.sub(r"https?://\S+", "", text or "")
    text = re.sub(r"[\[\]*_`~|<>\\]", "", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—·:")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def title_from_embeds(message, key: str) -> Optional[str]:
    for embed in getattr(message, "embeds", None) or []:
        title = getattr(embed, "title", None)
        if key.startswith("x:"):
            author = getattr(getattr(embed, "author", None), "name", None) or title or ""
            who = clean_title(re.sub(r"\(@.*", "", author), 30)
            # The mirror appends a line of like/repost counters to the post text.
            post = re.split(r"[*\[\s]*💬", getattr(embed, "description", None) or "")[0]
            words = clean_title(post, 70)
            text = f"{who}: {words}" if who and words else who or words
        else:
            text = clean_title(title or "")
        if text:
            return text
    return None


def fallback_title(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    if host == "x.com":
        return f"@{parts.path.split('/')[1]} on X"
    last = parts.path.rstrip("/").rsplit("/", 1)[-1].replace("_", " ")
    # "view", "1" or a file id says less than the site's name alone.
    readable = 4 < len(last) <= 45 and re.search(r"[a-z]{3}", last)
    return clean_title(f"{host}: {last}" if readable else host, 60)


def has_member_reaction(message) -> bool:
    """False when the only reactions are the bot's own seeded arrows."""
    return any(r.count > (1 if r.me else 0) for r in getattr(message, "reactions", None) or [])


class Tracker:
    def __init__(self):
        self.items: Dict[int, Share] = {}
        self.dirty: set = set()
        self.channel_ids: set = set()
        self.last_scan = 0.0
        self.bot_id = 0

    # -- intake --------------------------------------------------------------
    def note_message(self, message, repost_author: Optional[str] = None) -> None:
        """A new message: maybe a link, maybe a reply to one."""
        channel_id = getattr(message.channel, "id", None)
        is_bot = bool(getattr(message.author, "bot", False))
        if not is_bot:
            # A thread opened on a message has that message's id.
            targets = [channel_id]
            ref = getattr(message, "reference", None)
            if ref is not None:
                targets.append(getattr(ref, "message_id", None))
            for target in targets:
                item = self.items.get(target)
                if item is not None:
                    item.replies.add(str(message.author.id))
        if channel_id not in self.channel_ids or message.id in self.items:
            return
        if link_votes._is_thread_start(message):
            return
        author = str(message.author.id)
        if is_bot:
            # The only bot post that counts is its repost of a member's X link.
            found = _REPOST.search(message.content or "")
            if repost_author is None and not (found and message.author.id == self.bot_id):
                return
            author = repost_author or f"name:{found.group(1)}"
        link = pick_link(message.content or "")
        if link is None:
            return
        key, url = link
        self.items[message.id] = Share(
            message_id=message.id,
            channel_id=channel_id,
            channel_name=getattr(message.channel, "name", "channel"),
            author=author,
            url=url,
            key=key,
            created=message.created_at.timestamp(),
            jump=message.jump_url,
            title=title_from_embeds(message, key),
        )
        if has_member_reaction(message):
            self.dirty.add(message.id)

    def note_reaction(self, message_id: int) -> None:
        if message_id in self.items:
            self.dirty.add(message_id)

    def drop(self, message_ids: Iterable[int]) -> None:
        for message_id in message_ids:
            self.items.pop(message_id, None)
            self.dirty.discard(message_id)

    # -- upkeep --------------------------------------------------------------
    async def scan(self, channels) -> None:
        since = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
        for channel in channels:
            try:
                async for message in channel.history(limit=None, after=since, oldest_first=True):
                    self.note_message(message)
                    if message.id in self.items:
                        if has_member_reaction(message):
                            self.dirty.add(message.id)
                        thread = getattr(message, "thread", None)
                        if thread is not None:
                            async for reply in thread.history(limit=50):
                                self.note_message(reply)
            except discord.HTTPException as e:
                logger.warning("trending: could not read #%s: %s", channel.name, e)
        self.last_scan = time.time()
        logger.info("trending: tracking %d links across %d channels", len(self.items), len(channels))

    def prune(self, now: Optional[float] = None) -> None:
        cutoff = (now or time.time()) - WINDOW_DAYS * 86400
        self.drop([
            i for i, s in self.items.items()
            if s.created < cutoff or s.channel_id not in self.channel_ids
        ])

    async def refresh(self, client) -> None:
        for message_id in list(self.dirty):
            await self._reload(client, self.items.get(message_id))

    async def _reload(self, client, item: Optional[Share]) -> None:
        if item is None:
            return
        channel = client.get_channel(item.channel_id)
        if channel is None:
            return
        self.dirty.discard(item.message_id)
        try:
            message = await channel.fetch_message(item.message_id)
            up, down, react = set(), set(), set()
            for reaction in message.reactions:
                emoji = str(reaction.emoji)
                bucket = up if emoji == link_votes.UP else down if emoji == link_votes.DOWN else react
                if reaction.count <= (1 if reaction.me else 0):
                    continue
                async for user in reaction.users():
                    if not user.bot:
                        bucket.add(str(user.id))
        except discord.NotFound:
            self.drop([item.message_id])
            return
        except discord.HTTPException as e:
            self.dirty.add(item.message_id)
            logger.warning("trending: could not refresh message %s: %s", item.message_id, e)
            return
        item.up, item.down, item.react = up, down, react
        item.title = title_from_embeds(message, item.key) or item.title
        item.title_checked = True

    async def fill_titles(self, client, rows: List[Dict[str, Any]]) -> None:
        """An embed resolves after the message is sent, so look once more."""
        for row in rows:
            share = row["share"]
            if row["title"] is None and not share.title_checked and time.time() - share.created > 30:
                await self._reload(client, share)
            row["title"] = row["title"] or share.title

    # -- ranking -------------------------------------------------------------
    def ranked(self, *, hours: float, decay: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = now or time.time()
        groups: Dict[str, List[Share]] = {}
        for share in self.items.values():
            if share.created >= now - hours * 3600:
                groups.setdefault(share.key, []).append(share)
        rows = []
        for shares in groups.values():
            sharers = {s.author for s in shares}
            up = set().union(*(s.up for s in shares)) - sharers
            down = set().union(*(s.down for s in shares)) - sharers - up
            react = set().union(*(s.react for s in shares)) - sharers
            replies = set().union(*(s.replies for s in shares)) - sharers
            score = (
                3 * len(up)
                - 2 * len(down)
                + len(react - up)
                + 2 * min(len(replies), MAX_REPLY_PEOPLE)
                + 3 * (len(sharers) - 1)
            )
            if score <= 0:
                continue
            best = max(shares, key=lambda s: (len(s.up) + len(s.react) + len(s.replies), s.created))
            newest = max(s.created for s in shares)
            rank = score * 0.5 ** ((now - newest) / 3600 / HALF_LIFE_HOURS) if decay else score
            rows.append({
                "share": best,
                "url": best.url,
                "title": best.title or next((s.title for s in shares if s.title), None),
                "up": len(up),
                "react": len(react),
                "replies": len(replies),
                "sharers": len(sharers),
                "score": score,
                "rank": rank,
                "newest": newest,
            })
        rows.sort(key=lambda r: (r["rank"], r["newest"]), reverse=True)
        return rows


def render_row(number: int, row: Dict[str, Any], stacked: bool = False) -> str:
    """One link. Stacked puts the counts on a small line below the title."""
    share = row["share"]
    title = row["title"] or fallback_title(row["url"])
    stats = []
    if row["up"]:
        stats.append(f"🔼 {row['up']}")
    if row["react"]:
        stats.append(f"😄 {row['react']}")
    if row["replies"]:
        stats.append(f"💬 {row['replies']}")
    if row["sharers"] > 1:
        stats.append(f"🔁 {row['sharers']}")
    channel = clean_title(share.channel_name, 30)
    url = row["url"].replace("(", "%28").replace(")", "%29")
    counts = f"{' · '.join(stats)} · [#{channel}]({share.jump})"
    if stacked:
        return f"**{number}. [{title}]({url})**\n-# {counts}"
    return f"{number}. [{title}]({url}) · {counts}"
