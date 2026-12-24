# This example requires the 'message_content' intent.

import discord
from discord import app_commands
from discord.ext import commands
import asyncio
import fcntl
import re
import time
from urllib.parse import urlparse

import os
import json
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta, timezone
import database
from leaderboard_format import format_leaderboard_message as _format_leaderboard_message, order_for
from logging_config import logger  # Import the logger from the new module
from rate_limiter import check_rate_limit, update_rate_limit_config  # Import rate limiting functions
from llm_handler import call_llm_api, call_llm_for_summary, summarize_scraped_content, summarize_url_with_llm, call_llm_with_database_context  # Import LLM functions
from message_utils import split_long_message, fetch_referenced_message, is_discord_message_link  # Import message utility functions
from youtube_handler import is_youtube_url, scrape_youtube_content  # Import YouTube functions
from summarization_tasks import daily_channel_summarization, morning_channel_summarization, set_discord_client, before_daily_summarization, daily_role_color_charging, frenbot_access_expiry_sweep  # Import summarization tasks
from open_questions import daily_open_questions, set_discord_client as set_open_questions_client
import highlights
from config_validator import validate_config  # Import config validator
from command_handler import handle_bot_command, handle_sum_day_command, handle_sum_hr_command  # Import command handlers
from firecrawl_handler import scrape_url_content  # Import Firecrawl handler
from apify_handler import scrape_twitter_content, is_twitter_url  # Import Apify handler
from gif_limiter import check_and_record_gif_post, check_gif_rate_limit, record_gif_bypass
import config
from image_analyzer import analyze_message_images  # Import image analysis functions
from gif_utils import is_gif_url, is_discord_emoji_url, should_check_gif_reference
from bridge import start_bridge, handle_bridge_message, handle_bridge_message_edit, handle_bridge_message_delete, handle_bridge_reaction, handle_bridge_message_move  # techfriendcommunity bridge
from x_link_utils import (  # X/Twitter link rewriting
    find_x_link_rewrites,
    rewrite_content_links,
    build_rewrite_notice,
    build_repost_content,
    build_thread_name,
)
from fred_mention_nudge import handle_fred_mention_nudge
from promo_only import handle_promo_message
from link_votes import (
    VOTE_EMOJIS,
    member_voted,
    opposite as opposite_vote,
    seed_vote_reactions,
    should_seed as should_seed_votes,
)
from honeypot_handler import (  # Guild-wide anti-spam for new/inactive accounts
    BLAST_CHANNELS,
    BLAST_WINDOW_SECONDS,
    DUPLICATE_CHANNELS,
    DUPLICATE_WINDOW_MINUTES,
    handle_honeypot_message,
    load_rules as load_honeypot_rules,
)

GIF_WARNING_DELETE_DELAY = 30  # seconds before deleting warning messages

# Track users who have been warned about GIF limits (user_id -> expiry_time)
_gif_warned_users = {}

# Track messages whose X links have already been rewritten, so an edit that
# re-enters on_message doesn't post the fixed link twice
_X_LINK_HANDLED_CACHE_SIZE = 1000
_x_link_handled_messages = {}


# Bot messages that are reposts of a human's X link message (repost message ID ->
# original author ID). Summarization normally skips bot messages, but these carry
# a person's words, so reactions on them are still honoured.
_X_REPOST_CACHE_SIZE = 1000
_x_repost_messages = {}


def _remember_x_link_message(message_id: int) -> None:
    """Record a message ID as already rewritten (bounded, oldest entries evicted)."""
    _x_link_handled_messages[message_id] = True
    while len(_x_link_handled_messages) > _X_LINK_HANDLED_CACHE_SIZE:
        _x_link_handled_messages.pop(next(iter(_x_link_handled_messages)))


def _remember_x_repost(repost_message_id: int, original_author_id: int) -> None:
    """Record a bot repost so link summarization still treats it as human content."""
    _x_repost_messages[repost_message_id] = original_author_id
    while len(_x_repost_messages) > _X_REPOST_CACHE_SIZE:
        _x_repost_messages.pop(next(iter(_x_repost_messages)))


def is_x_link_repost(message: discord.Message) -> bool:
    """Return True if this bot message is a repost of someone's X link message."""
    return message.id in _x_repost_messages


_instance_lock_file = None


def acquire_single_instance_lock(lock_path: str = "/tmp/techfren-discord-bot.lock") -> bool:
    """Return True after acquiring the bot process lock, False if another copy is running."""
    global _instance_lock_file

    _instance_lock_file = open(lock_path, "w")
    try:
        fcntl.flock(_instance_lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False

    _instance_lock_file.write(str(os.getpid()))
    _instance_lock_file.flush()
    return True



def _format_gif_cooldown(seconds_remaining: int) -> str:
    """Convert remaining seconds into a human readable string."""

    seconds_remaining = max(int(seconds_remaining), 0)
    minutes, seconds = divmod(seconds_remaining, 60)

    parts = []
    if minutes:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    if seconds or not parts:
        parts.append(f"{seconds} second{'s' if seconds != 1 else ''}")

    if len(parts) == 1:
        return parts[0]
    return " and ".join(parts)


def message_contains_gif(message: discord.Message) -> bool:
    """Detect GIFs in attachments, message content URLs, and embeds."""

    # Check attachments
    for attachment in getattr(message, "attachments", []):
        filename = (attachment.filename or "").lower()
        content_type = (attachment.content_type or "").lower()
        if filename.endswith((".gif", ".gifv")) or "gif" in content_type:
            return True

    # Check message content for URLs
    content = message.content or ""
    if re.search(r'https?://\S+', content):
        for match in re.finditer(r'https?://\S+', content):
            if is_gif_url(match.group(0)):
                return True

    # Check embeds
    for embed in getattr(message, "embeds", []):
        if getattr(embed, "type", None) == "gifv":
            return True

        # Check all embed URLs
        for url_attr in ["url", "image.url", "thumbnail.url"]:
            parts = url_attr.split(".")
            obj = embed
            for part in parts:
                obj = getattr(obj, part, None)
                if obj is None:
                    break
            if obj and is_gif_url(str(obj)):
                return True

    return False


def _member_has_free_weekly_color_change_role(member: discord.Member) -> bool:
    """
    Check whether a member has an eligible role for free weekly color changes.
    Role matching is case-insensitive and uses keyword matching against role names.
    """
    keywords = getattr(config, 'ROLE_COLOR_FREE_CHANGE_ROLE_KEYWORDS', ())
    if not keywords:
        return False

    for role in member.roles:
        role_name = role.name.lower()
        if any(keyword in role_name for keyword in keywords):
            return True
    return False

# Using message_content intent (requires enabling in the Discord Developer Portal)
intents = discord.Intents.default()
intents.message_content = True  # This is required to read message content in guild channels
intents.reactions = True  # Required for on_raw_reaction_add to detect reactions for link summarization
# Optional, off by default: the members intent is privileged (must also be enabled
# in the Developer Portal) and the bot does not otherwise need it. With it on, the
# honeypot records join dates for members who never post.
if getattr(config, 'ENABLE_MEMBERS_INTENT', False):
    intents.members = True

# Use commands.Bot instead of discord.Client to support slash commands
bot = commands.Bot(command_prefix='!', intents=intents)

# Keep client reference for backward compatibility
client = bot


def _fred_slash_command_id() -> Optional[str]:
    """Command id for a clickable </fred:id> mention, or None before sync."""
    command = bot.tree.get_command("fred")
    command_id = getattr(command, "id", None) if command is not None else None
    return str(command_id) if command_id else None

async def process_url(message_id: str, url: str):
    """
    Process a URL found in a message by scraping its content, summarizing it,
    and updating the message in the database with the scraped data.

    Args:
        message_id (str): The ID of the message containing the URL
        url (str): The URL to process
    """
    try:
        logger.info(f"Processing URL {url} from message {message_id}")

        # Check if the URL is from YouTube
        if await is_youtube_url(url):
            logger.info(f"Detected YouTube URL: {url}")

            # Use YouTube handler to scrape content
            scraped_result = await scrape_youtube_content(url)

            # If YouTube scraping fails, fall back to Firecrawl
            if not scraped_result:
                logger.warning(f"Failed to scrape YouTube content, falling back to Firecrawl: {url}")
                scraped_result = await scrape_url_content(url)
            else:
                logger.info(f"Successfully scraped YouTube content: {url}")
                # Extract markdown content from the scraped result
                markdown_content = scraped_result.get('markdown')
        # Check if the URL is from Twitter/X.com
        elif await is_twitter_url(url):
            logger.info(f"Detected Twitter/X.com URL: {url}")

            # Validate if the URL contains a tweet ID (status)
            from apify_handler import extract_tweet_id
            tweet_id = extract_tweet_id(url)
            if not tweet_id:
                logger.warning(f"URL appears to be Twitter/X.com but doesn't contain a valid tweet ID: {url}")

                # For base Twitter/X.com URLs without a tweet ID, create a simple markdown response
                if url.lower() in ["https://x.com", "https://twitter.com", "http://x.com", "http://twitter.com"]:
                    logger.info(f"Handling base Twitter/X.com URL with custom response: {url}")
                    scraped_result = {
                        "markdown": f"# Twitter/X.com\n\nThis is the main page of Twitter/X.com: {url}"
                    }
                else:
                    # For other Twitter/X.com URLs without a tweet ID, try Firecrawl
                    scraped_result = await scrape_url_content(url)
            else:
                # Check if Apify API token is configured
                if not hasattr(config, 'apify_api_token') or not config.apify_api_token:
                    logger.warning("Apify API token not found in config.py or is empty, falling back to Firecrawl")
                    scraped_result = await scrape_url_content(url)
                else:
                    # Use Apify to scrape Twitter/X.com content
                    scraped_result = await scrape_twitter_content(url)

                    # If Apify scraping fails, fall back to Firecrawl
                    if not scraped_result:
                        logger.warning(f"Failed to scrape Twitter/X.com content with Apify, falling back to Firecrawl: {url}")
                        scraped_result = await scrape_url_content(url)
                    else:
                        logger.info(f"Successfully scraped Twitter/X.com content with Apify: {url}")
                        # Extract markdown content from the scraped result
                        markdown_content = scraped_result.get('markdown')
        else:
            # For non-Twitter/X.com and non-YouTube URLs, use Firecrawl
            scraped_result = await scrape_url_content(url)
            markdown_content = scraped_result  # Firecrawl returns markdown directly

        # Check if scraping was successful
        if not scraped_result:
            logger.warning(f"Failed to scrape content from URL: {url}")
            return

        # Handle different types of scraped results
        if await is_youtube_url(url):
            # YouTube handler returns a dict with 'markdown' key
            if isinstance(scraped_result, dict) and 'markdown' in scraped_result:
                markdown_content = scraped_result.get("markdown", "")
            else:
                logger.warning(f"Invalid scraped result structure for YouTube URL {url}: expected dict with 'markdown' key")
                return
        elif await is_twitter_url(url) and hasattr(config, 'apify_api_token') and config.apify_api_token:
            # Twitter/X.com URLs scraped with Apify return a dict with 'markdown' key
            if isinstance(scraped_result, dict) and 'markdown' in scraped_result:
                markdown_content = scraped_result.get("markdown", "")
            else:
                logger.warning(f"Invalid scraped result structure for Twitter URL {url}: expected dict with 'markdown' key")
                return
        else:
            # Firecrawl returns markdown directly as a string
            if isinstance(scraped_result, str):
                markdown_content = scraped_result
            else:
                logger.warning(f"Invalid scraped result for URL {url}: expected string, got {type(scraped_result)}")
                return

        # Step 2: Summarize the scraped content
        summary_text = await summarize_scraped_content(markdown_content, url)
        if not summary_text:
            logger.warning(f"Failed to summarize content from URL: {url}")
            return

        # Step 3: Store the summary (no separate key points since it's now plain text)
        # Store empty JSON array for key_points to maintain database compatibility
        key_points_json = json.dumps([])

        # Step 4: Update the message in the database with the scraped data
        success = await database.update_message_with_scraped_data(
            message_id,
            url,
            summary_text,
            key_points_json
        )

        if success:
            logger.info(f"Successfully processed URL {url} from message {message_id}")
        else:
            logger.warning(f"Failed to update message {message_id} with scraped data")

    except Exception as e:
        logger.error(f"Error processing URL {url} from message {message_id}: {str(e)}", exc_info=True)


async def create_or_get_summary_thread(message: discord.Message, thread_name: str, header_text: str = None):
    """Create or fetch a summary thread for a message and ensure the bot has joined it.

    To avoid notifying users when they post links, this function creates a reply to
    the original message first, then creates the thread from the bot's reply message.
    This way the thread notification goes to the bot, not the user.

    Args:
        message: The Discord message to create the thread from (user's original message).
        thread_name: The name to use when creating the thread.
        header_text: Optional header text for the bot's reply message. If provided,
                     a reply is sent first and the thread is created from that reply.
                     This prevents the original message author from being notified.

    Returns:
        A tuple of (thread, header_already_sent) where:
        - thread: The thread object if found or created successfully, otherwise None.
        - header_already_sent: True if header_text was sent as the reply message.
    """
    thread = None
    header_already_sent = False

    # If header_text is provided, send a reply first and create thread from that
    # This prevents the original poster from getting notified
    if header_text:
        try:
            # Send a reply to the user's message - this becomes the thread starter
            reply_message = await message.reply(header_text, mention_author=False)
            header_already_sent = True

            # Create thread from the bot's reply instead of the user's message
            thread = await reply_message.create_thread(name=thread_name, auto_archive_duration=1440)
            await thread.join()
            logger.info(f"Created thread {thread.id} from bot reply to avoid notifying user {message.author.id}")
            return thread, header_already_sent
        except discord.errors.HTTPException as e:
            if e.code == 160004:  # Thread already exists on reply
                logger.info(f"Thread already exists for reply message, fetching it")
                # Fall through to search logic below
            else:
                logger.error(f"Failed to create thread from reply: {e}")
                # Fall back to original behavior
                header_already_sent = False

    # Original behavior: create thread directly from user's message
    # (used as fallback or when header_text is not provided)
    try:
        # Try to create a thread from the message
        thread = await message.create_thread(name=thread_name, auto_archive_duration=1440)
        # Join the thread to ensure it's visible and active
        await thread.join()
        logger.info(f"Created and joined thread {thread.id} for message {message.id}")
    except discord.errors.HTTPException as e:
        if e.code == 160004:  # Thread already exists
            logger.info(f"Thread already exists for message {message.id}, fetching it")
            # Get the existing thread
            # Discord doesn't provide a direct way to get thread from message, so we need to search
            if isinstance(message.channel, discord.TextChannel):
                # Search through active threads
                for active_thread in message.channel.threads:
                    if active_thread.id == message.id or (
                        hasattr(active_thread, 'starter_message')
                        and active_thread.starter_message
                        and active_thread.starter_message.id == message.id
                    ):
                        thread = active_thread
                        break

                # If not found in active threads, search archived threads
                if not thread:
                    async for archived_thread in message.channel.archived_threads(limit=100):
                        if archived_thread.id == message.id or (
                            hasattr(archived_thread, 'starter_message')
                            and archived_thread.starter_message
                            and archived_thread.starter_message.id == message.id
                        ):
                            thread = archived_thread
                            break
        else:
            raise

    if not thread:
        logger.error(f"Could not create or find thread for message {message.id}")
        return None, header_already_sent

    # Ensure bot is a member of the thread (important for visibility)
    try:
        if not thread.me:
            await thread.join()
            logger.info(f"Joined existing thread {thread.id}")
    except Exception as e:
        logger.warning(f"Could not join thread {thread.id}: {e}")

    return thread, header_already_sent

async def handle_x_post_summary(message: discord.Message) -> bool:
    """
    Automatically detect X/Twitter links in messages, scrape and summarize them,
    and reply to the message with the summary.

    When a message contains multiple X/Twitter links, all summaries are combined into a single thread
    to avoid cluttering the channel with multiple threads.

    Args:
        message: The Discord message to check for X/Twitter links

    Returns:
        bool: True if an X post was found and processed, False otherwise
    """
    try:
        # Skip bot messages, except the bot's own reposts of a human's X link message
        if message.author.bot and not is_x_link_repost(message):
            return False

        # Extract URLs from message content
        url_pattern = r'https?://(?:[-\w.]|(?:%[\da-fA-F]{2}))+(?:/[^\s]*)?(?:\?[^\s]*)?'
        urls = re.findall(url_pattern, message.content)

        if not urls:
            return False

        # Check each URL to find X/Twitter links
        x_urls = []
        for url in urls:
            if await is_twitter_url(url):
                from apify_handler import extract_tweet_id
                tweet_id = extract_tweet_id(url)
                if tweet_id:  # Only process URLs with valid tweet IDs
                    x_urls.append(url)

        if not x_urls:
            return False

        logger.info(f"Found {len(x_urls)} X/Twitter URL(s) in message {message.id}")

        # Check if Apify API token is configured (check once for all URLs)
        import config
        if not hasattr(config, 'apify_api_token') or not config.apify_api_token:
            logger.warning("Apify API token not configured, skipping X post summarization")
            return False

        # Collect all summaries first before creating the thread
        # This avoids creating a thread if all URLs fail to summarize
        url_summaries = []
        for url in x_urls:
            try:
                # Scrape the X/Twitter content
                logger.info(f"Starting to scrape X post: {url}")
                scraped_result = await scrape_twitter_content(url)

                if not scraped_result or 'markdown' not in scraped_result:
                    logger.warning(f"Failed to scrape X post: {url}")
                    continue

                markdown_content = scraped_result.get('markdown', '')

                # Summarize the content
                logger.info(f"Summarizing scraped content for: {url}")
                summary_text = await summarize_scraped_content(markdown_content, url)

                if summary_text:
                    from apify_handler import extract_tweet_id
                    tweet_id = extract_tweet_id(url)
                    url_summaries.append((url, summary_text, tweet_id))
                else:
                    logger.warning(f"Failed to summarize X post: {url}")

            except Exception as e:
                logger.error(f"Error processing X URL {url}: {str(e)}", exc_info=True)

        if not url_summaries:
            logger.warning(f"No X posts could be summarized for message {message.id}")
            return False

        # Create thread name based on number of posts
        if len(url_summaries) == 1:
            tweet_id = url_summaries[0][2]
            thread_name = f"X Post Summary: {tweet_id[:20]}" if tweet_id else "X Post Summary"
            header_text = "📊 **X Post Summary:**"
        else:
            thread_name = f"X Post Summaries ({len(url_summaries)} posts)"
            header_text = f"📊 **X Post Summaries ({len(url_summaries)} posts):**"

        # Create the thread once for all summaries
        thread, header_already_sent = await create_or_get_summary_thread(
            message, thread_name, header_text=header_text
        )
        if not thread:
            logger.error(f"Failed to create thread for message {message.id}")
            return False

        # Post each summary to the thread
        for i, (url, summary_text, tweet_id) in enumerate(url_summaries, 1):
            try:
                # For multiple posts, add a separator and URL header for each summary
                if len(url_summaries) > 1:
                    if i > 1:
                        # Add separator between summaries (not before the first one)
                        await thread.send("─" * 30)
                    post_header = f"**Post {i}:** `{tweet_id[:20] if tweet_id else 'unknown'}`\n{url}\n\n"
                    response = post_header + summary_text
                else:
                    # Single post - include header only if not already sent as reply
                    if header_already_sent:
                        response = summary_text
                    else:
                        response = f"{header_text}\n\n{summary_text}"

                # Split into multiple messages if needed to respect Discord's 2000 character limit
                if len(response) > 1900:
                    logger.info(f"Splitting X post summary of {len(response)} chars into multiple parts")
                    message_parts = await split_long_message(response, max_length=1900)
                else:
                    message_parts = [response]

                # Post the summary directly to the thread
                for part in message_parts:
                    await thread.send(part)

                logger.info(
                    f"Posted X post summary for {url} ({len(response)} chars total) in {len(message_parts)} part(s) "
                    f"to thread {thread.id} (thread name: {thread.name})"
                )

                # Store the scraped data in the database
                # Store empty JSON array for key_points to maintain database compatibility
                key_points_json = json.dumps([])
                await database.update_message_with_scraped_data(
                    str(message.id),
                    url,
                    summary_text,
                    key_points_json
                )

                logger.info(f"Successfully processed X post: {url}")

            except Exception as e:
                logger.error(f"Error posting summary for X URL {url}: {str(e)}", exc_info=True)
                try:
                    await thread.send(f"❌ Error processing X post {url}: {str(e)[:100]}")
                except:
                    pass

        return len(url_summaries) > 0

    except Exception as e:
        logger.error(f"Error in handle_x_post_summary: {str(e)}", exc_info=True)
        return False

async def handle_link_summary(message: discord.Message) -> bool:
    """
    Automatically detect non-X/Twitter URLs in messages, summarize them using the configured LLM,
    and reply to the message with the summary.

    When a message contains multiple links, all summaries are combined into a single thread
    to avoid cluttering the channel with multiple threads.

    Args:
        message: The Discord message to check for URLs

    Returns:
        bool: True if a link was found and processed, False otherwise
    """
    try:
        # Skip bot messages, except the bot's own reposts of a human's X link message
        if message.author.bot and not is_x_link_repost(message):
            return False

        # Extract URLs from message content
        url_pattern = r'https?://(?:[-\w.]|(?:%[\da-fA-F]{2}))+(?:/[^\s]*)?(?:\?[^\s]*)?'
        urls = re.findall(url_pattern, message.content)

        if not urls:
            return False

        # Filter out X/Twitter URLs, YouTube URLs, GIF URLs, and Discord emoji/image URLs
        # (they have their own handling or are skipped entirely)
        regular_urls = []
        for url in urls:
            # Skip GIF URLs completely (no link summary or image analysis)
            if is_gif_url(url):
                logger.info(f"Skipping GIF URL from link summary: {url}")
                continue

            # Skip Discord CDN emoji/image URLs (e.g., cdn.discordapp.com/emojis/*.webp)
            if is_discord_emoji_url(url):
                logger.info(f"Skipping Discord emoji/image URL from link summary: {url}")
                continue

            # Skip internal Discord message permalinks (discord.com/channels/...)
            if is_discord_message_link(url):
                logger.info(f"Skipping Discord message link from link summary: {url}")
                continue

            is_x_url = await is_twitter_url(url)
            is_yt_url = await is_youtube_url(url)

            if not is_x_url and not is_yt_url:
                regular_urls.append(url)

        if not regular_urls:
            return False

        logger.info(f"Found {len(regular_urls)} regular URL(s) in message {message.id}")

        # Collect all summaries first before creating the thread
        # This avoids creating a thread if all URLs fail to summarize
        url_summaries = []
        for url in regular_urls:
            try:
                # Summarize the URL using the configured LLM
                logger.info(f"Starting to summarize URL with configured LLM: {url}")
                summary_text = await summarize_url_with_llm(url)

                if summary_text:
                    url_summaries.append((url, summary_text))
                else:
                    logger.warning(f"Failed to summarize URL: {url}")
            except Exception as e:
                logger.error(f"Error summarizing URL {url}: {str(e)}", exc_info=True)

        if not url_summaries:
            logger.warning(f"No URLs could be summarized for message {message.id}")
            return False

        # Create thread name based on number of links
        if len(url_summaries) == 1:
            parsed_url = urlparse(url_summaries[0][0])
            domain = parsed_url.netloc or "Link"
            thread_name = f"Link Summary: {domain[:40]}"
            header_text = "🔗 **Link Summary:**"
        else:
            thread_name = f"Link Summaries ({len(url_summaries)} links)"
            header_text = f"🔗 **Link Summaries ({len(url_summaries)} links):**"

        # Create the thread once for all summaries
        thread, header_already_sent = await create_or_get_summary_thread(
            message, thread_name, header_text=header_text
        )
        if not thread:
            logger.error(f"Failed to create thread for message {message.id}")
            return False

        # Post each summary to the thread
        for i, (url, summary_text) in enumerate(url_summaries, 1):
            try:
                # For multiple links, add a separator and URL header for each summary
                if len(url_summaries) > 1:
                    parsed_url = urlparse(url)
                    domain = parsed_url.netloc or "Link"
                    if i > 1:
                        # Add separator between summaries (not before the first one)
                        await thread.send("─" * 30)
                    link_header = f"**Link {i}: {domain}**\n{url}\n\n"
                    response = link_header + summary_text
                else:
                    # Single link - include header only if not already sent as reply
                    if header_already_sent:
                        response = summary_text
                    else:
                        response = f"{header_text}\n\n{summary_text}"

                # Split into multiple messages if needed to respect Discord's 2000 character limit
                if len(response) > 1900:
                    logger.info(f"Splitting link summary of {len(response)} chars into multiple parts")
                    message_parts = await split_long_message(response, max_length=1900)
                else:
                    message_parts = [response]

                # Post the summary directly to the thread
                for part in message_parts:
                    await thread.send(part)

                logger.info(
                    f"Posted link summary for {url} ({len(response)} chars total) in {len(message_parts)} part(s) "
                    f"to thread {thread.id} (thread name: {thread.name})"
                )

                # Store the scraped data in the database
                # Store empty JSON array for key_points to maintain database compatibility
                key_points_json = json.dumps([])
                await database.update_message_with_scraped_data(
                    str(message.id),
                    url,
                    summary_text,
                    key_points_json
                )

                logger.info(f"Successfully processed URL: {url}")

            except Exception as e:
                logger.error(f"Error posting summary for URL {url}: {str(e)}", exc_info=True)
                try:
                    await thread.send(f"❌ Error processing link {url}: {str(e)[:100]}")
                except:
                    pass

        return len(url_summaries) > 0

    except Exception as e:
        logger.error(f"Error in handle_link_summary: {str(e)}", exc_info=True)
        return False

async def handle_links_dump_channel(message: discord.Message) -> bool:
    """
    Handle messages in the links dump channel.
    Delete non-link messages with a warning that auto-deletes after 1 minute.

    Args:
        message: The Discord message to check

    Returns:
        bool: True if message was handled (deleted), False if message should remain
    """
    try:
        # Import config here to avoid circular imports
        import config

        # Check if links dump channel is configured and this is that channel
        if not hasattr(config, 'links_dump_channel_id') or not config.links_dump_channel_id:
            return False

        # Check if this is the links dump channel or a thread within it
        is_links_dump_channel = False

        if str(message.channel.id) == config.links_dump_channel_id:
            # Direct message in the links dump channel
            is_links_dump_channel = True
        elif isinstance(message.channel, discord.Thread) and str(message.channel.parent_id) == config.links_dump_channel_id:
            # Message in a thread created from the links dump channel - allow these
            logger.info(f"Message {message.id} is in a thread from links dump channel, allowing")
            return False

        if not is_links_dump_channel:
            return False

        # Don't handle bot messages or commands
        if message.author.bot:
            return False

        # Check for URLs in the message content using the same regex as process_url
        url_pattern = r'https?://(?:[-\w.]|(?:%[\da-fA-F]{2}))+(?:/[^\s]*)?(?:\?[^\s]*)?'
        urls = re.findall(url_pattern, message.content)


        # If message contains URLs, allow it
        if urls:
            logger.info(f"Message {message.id} in links dump channel contains URL, allowing")
            return False

        # Always allow forwarded messages from other channels
        if message.reference and message.reference.message_id and (
            message.reference.channel_id != message.channel.id
        ):
            logger.info(
                f"Message {message.id} is forwarded from another channel, allowing"
            )
            return False

        # Message doesn't contain URLs, send warning and schedule deletion
        logger.info(f"Deleting non-link message {message.id} in links dump channel")

        warning_msg = await message.channel.send(
            f"{message.author.mention} We only allow sharing of links in this channel. "
            "If you want to comment on a link please put it in a thread, "
            "otherwise type your message in the appropriate channel. "
            "This message will be deleted in 1 minute."
        )

        # Schedule deletion of both messages after 1 minute (60 seconds)
        async def delete_messages():
            await asyncio.sleep(60)  # 1 minute
            try:
                await message.delete()
                logger.info(f"Deleted original message {message.id} from links dump channel")
            except discord.NotFound:
                logger.info(f"Original message {message.id} already deleted")
            except discord.Forbidden:
                logger.warning(f"No permission to delete original message {message.id}")
            except Exception as e:
                logger.error(f"Error deleting original message {message.id}: {e}")

            try:
                await warning_msg.delete()
                logger.info(f"Deleted warning message {warning_msg.id} from links dump channel")
            except discord.NotFound:
                logger.info(f"Warning message {warning_msg.id} already deleted")
            except discord.Forbidden:
                logger.warning(f"No permission to delete warning message {warning_msg.id}")
            except Exception as e:
                logger.error(f"Error deleting warning message {warning_msg.id}: {e}")

        # Create background task for deletion
        asyncio.create_task(delete_messages())

        return True  # Message was handled

    except Exception as e:
        logger.error(f"Error handling links dump channel message {message.id}: {e}", exc_info=True)
        return False


def _repost_blocker(message: discord.Message) -> Optional[str]:
    """Return why this message can't be reposted verbatim, or None if it can.

    Reposting means deleting the author's message, so anything the bot cannot
    reproduce exactly (stickers, polls, forwards, voice notes) disqualifies it -
    better a thread with the fixed link than a message that lost content.
    """
    if message.stickers:
        return "message has stickers"

    if getattr(message, 'poll', None) is not None:
        return "message has a poll"

    if getattr(message, 'message_snapshots', None):
        return "message is a forward"

    if getattr(message.flags, 'voice', False):
        return "message is a voice note"

    # Deleting a message that anchors a thread takes the thread down with it
    if message.thread is not None:
        return "message has a thread"

    # A thread's starter message shares the thread's ID
    if isinstance(message.channel, discord.Thread) and message.id == message.channel.id:
        return "message started a thread"

    # Commands are answered later in on_message using this message - deleting it
    # out from under that would break the reply
    if bot.user and message.content.startswith((f'<@{bot.user.id}>', f'<@!{bot.user.id}>')):
        return "message is a bot command"
    if message.content.startswith('/'):
        return "message is a command"

    if message.guild.me is None:
        return "bot member not cached"

    permissions = message.channel.permissions_for(message.guild.me)
    if not permissions.manage_messages:
        return "missing Manage Messages"
    if not permissions.send_messages:
        return "missing Send Messages"
    if message.attachments and not permissions.attach_files:
        return "missing Attach Files"

    return None


async def _collect_repost_attachments(message: discord.Message) -> Optional[List[discord.File]]:
    """Re-download the message's attachments so they survive the repost.

    Returns None when the attachments can't be carried over (too many, too large,
    or the download failed), which tells the caller to leave the original alone.
    """
    if not message.attachments:
        return []

    max_attachments = getattr(config, 'X_LINK_REPOST_MAX_ATTACHMENTS', 10)
    if len(message.attachments) > max_attachments:
        logger.info(
            f"Skipping repost of message {message.id}: {len(message.attachments)} attachments "
            f"exceeds the limit of {max_attachments}"
        )
        return None

    upload_limit = getattr(message.guild, 'filesize_limit', None) or 8 * 1024 * 1024
    total_size = sum(attachment.size for attachment in message.attachments)
    if total_size > upload_limit:
        logger.info(
            f"Skipping repost of message {message.id}: attachments total {total_size} bytes, "
            f"over the {upload_limit} byte upload limit"
        )
        return None

    files = []
    try:
        for attachment in message.attachments:
            files.append(
                await attachment.to_file(use_cached=False, spoiler=attachment.is_spoiler())
            )
    except (discord.HTTPException, discord.NotFound) as e:
        logger.warning(f"Could not re-download attachments for message {message.id}: {e}")
        return None

    return files


async def _repost_with_fixed_links(message: discord.Message, author_display_name: str) -> bool:
    """Repost the author's message under the bot with fixed links, then delete the original.

    The bot's copy carries the full original text (links swapped for the mirror)
    behind a plain-text attribution line, so the channel reads the same way it
    would have if the embeds had worked in the first place.

    Returns:
        bool: True if the repost went out, False if the caller should fall back
        to a non-destructive mode (the original is untouched in that case).
    """
    blocker = _repost_blocker(message)
    if blocker:
        logger.info(f"Not reposting message {message.id} ({blocker})")
        return False

    rewritten_content, rewrites = rewrite_content_links(
        message.content,
        rewrite_domain=getattr(config, 'X_LINK_REWRITE_DOMAIN', 'fixupx.com'),
        max_links=getattr(config, 'X_LINK_REWRITE_MAX_LINKS', 5),
        language=getattr(config, 'X_LINK_REWRITE_LANGUAGE', 'en'),
    )
    if not rewrites:
        return False

    content = build_repost_content(author_display_name, rewritten_content)
    if content is None:
        logger.info(f"Not reposting message {message.id}: content would exceed the message limit")
        return False

    files = await _collect_repost_attachments(message)
    if files is None:
        return False

    # Keep a reply pointing at whatever the author was replying to
    reference = None
    if message.reference and message.reference.message_id:
        reference = discord.MessageReference(
            message_id=message.reference.message_id,
            channel_id=message.reference.channel_id or message.channel.id,
            guild_id=message.reference.guild_id,
            fail_if_not_exists=False,
        )

    send_kwargs = {
        # The bot speaks someone else's words here, so it must not ping on their behalf
        'allowed_mentions': discord.AllowedMentions.none(),
    }
    if files:
        send_kwargs['files'] = files
    if reference is not None:
        send_kwargs['reference'] = reference

    try:
        repost = await message.channel.send(content, **send_kwargs)
    except discord.HTTPException as e:
        logger.warning(f"Failed to repost message {message.id} with fixed links: {e}")
        return False

    _remember_x_repost(repost.id, message.author.id)
    _remember_x_link_message(repost.id)
    await seed_links_dump_votes(repost, human_repost=True)
    highlights.on_message(repost, repost_author=str(message.author.id))

    try:
        await message.delete()
    except discord.NotFound:
        logger.debug(f"Original message {message.id} was already gone after reposting")
    except (discord.Forbidden, discord.HTTPException) as e:
        # The repost is already out; leaving the original up is noisy but harmless
        logger.warning(f"Reposted message {message.id} but could not delete the original: {e}")
        return True

    # Point the author's stored row at the message that still exists, so their
    # point credit stays with them and summary jump links keep working
    try:
        database.remap_message_id(str(message.id), str(repost.id))
    except Exception as e:
        logger.error(f"Failed to remap stored message {message.id} to {repost.id}: {e}", exc_info=True)
    await handle_bridge_message_move(str(message.id), str(repost.id))

    logger.info(
        f"Reposted message {message.id} as {repost.id} with {len(rewrites)} fixed X link(s)"
    )
    return True


async def _message_will_be_reposted(message: discord.Message) -> bool:
    """True when the X-link rewrite will delete this message and post its own.

    The vote arrows belong on the message that stays. Seeding this one first
    puts them on a message that is about to disappear.
    """
    if getattr(config, "X_LINK_REWRITE_MODE", "repost") != "repost":
        return False
    if message.author.bot or message.guild is None:
        return False
    if message.id in _x_link_handled_messages:
        return False
    if _repost_blocker(message):
        return False
    rewrites = find_x_link_rewrites(
        message.content,
        rewrite_domain=getattr(config, "X_LINK_REWRITE_DOMAIN", "fixupx.com"),
        max_links=getattr(config, "X_LINK_REWRITE_MAX_LINKS", 5),
        language=getattr(config, "X_LINK_REWRITE_LANGUAGE", "en"),
    )
    return bool(rewrites)


async def handle_x_link_rewrite(message: discord.Message) -> None:
    """
    Serve any x.com/twitter.com **post** links in a message through an embed-friendly
    mirror (fixupx.com), because Discord's own x.com embeds drop videos, images and text.
    Profile links and other non-post x.com URLs are left exactly as posted.

    Depending on config.X_LINK_REWRITE_MODE the fix is delivered by:
      repost - reposting the author's full text under the bot with the links
               swapped, then deleting the original (default)
      thread - a thread hanging off the original message
      reply  - a reply in the channel

    In every mode the author's stored message row - which is what point awards are
    derived from - stays keyed to them, so nobody loses credit for their post.

    Args:
        message: The Discord message to check
    """
    try:
        mode = getattr(config, 'X_LINK_REWRITE_MODE', 'repost')
        if mode == 'off':
            return

        # Only rewrite links posted by humans in guilds (threads need a guild channel)
        if message.author.bot or message.guild is None:
            return

        # on_message can be re-entered for the same message via on_message_edit,
        # so make sure we only post the fixed link once
        if message.id in _x_link_handled_messages:
            return

        rewrites = find_x_link_rewrites(
            message.content,
            rewrite_domain=getattr(config, 'X_LINK_REWRITE_DOMAIN', 'fixupx.com'),
            max_links=getattr(config, 'X_LINK_REWRITE_MAX_LINKS', 5),
            language=getattr(config, 'X_LINK_REWRITE_LANGUAGE', 'en'),
        )
        if not rewrites:
            return

        _remember_x_link_message(message.id)

        author_display_name = (
            message.author.display_name
            if isinstance(message.author, discord.Member)
            else message.author.name
        )

        if mode == 'repost':
            if await _repost_with_fixed_links(message, author_display_name):
                return
            # Couldn't reproduce the message faithfully - keep it and thread instead
            mode = 'thread'

        notice = build_rewrite_notice(author_display_name, rewrites)

        posted = False
        if mode == 'thread' and not isinstance(message.channel, discord.Thread):
            try:
                # Creating the thread the instant the message arrives races Discord's
                # own processing of it and produces a glitched thread, so settle first.
                thread_delay = getattr(config, 'X_LINK_REWRITE_THREAD_DELAY_SECONDS', 2)
                if thread_delay > 0 and message.thread is None:
                    await asyncio.sleep(thread_delay)

                thread = message.thread or await message.create_thread(
                    name=build_thread_name(author_display_name),
                    auto_archive_duration=1440,
                )
                await thread.send(notice)
                posted = True
                logger.info(
                    f"Posted {len(rewrites)} fixed X link(s) in thread for message {message.id}"
                )
            except discord.Forbidden:
                logger.warning(
                    f"No permission to create a thread on message {message.id}, falling back to reply"
                )
            except discord.HTTPException as thread_error:
                # 160004: another handler already opened a thread on this message.
                # Threads created from a message share the message's ID.
                existing_thread = None
                if thread_error.code == 160004 and hasattr(message.channel, 'get_thread'):
                    existing_thread = message.channel.get_thread(message.id)

                if existing_thread:
                    await existing_thread.send(notice)
                    posted = True
                    logger.info(
                        f"Posted {len(rewrites)} fixed X link(s) in existing thread for message {message.id}"
                    )
                else:
                    logger.warning(
                        f"Could not create thread for message {message.id} ({thread_error}), falling back to reply"
                    )

        if not posted:
            # "reply" mode, or the thread attempt failed / message is already in a thread
            await message.reply(notice, mention_author=False)
            logger.info(f"Replied with {len(rewrites)} fixed X link(s) to message {message.id}")

        # Optionally hide the original (usually broken) X embed so the channel
        # only shows the working one. Needs Manage Messages; content is untouched.
        if getattr(config, 'X_LINK_SUPPRESS_ORIGINAL_EMBED', False):
            try:
                await message.edit(suppress=True)
            except discord.Forbidden:
                logger.warning(
                    f"No permission to suppress embeds on message {message.id}"
                )
            except discord.HTTPException as suppress_error:
                logger.warning(
                    f"Failed to suppress embeds on message {message.id}: {suppress_error}"
                )

    except discord.NotFound:
        # Message was deleted while we were waiting to post - nothing to fix up
        logger.info(f"Message {message.id} no longer exists, skipping X link rewrite")
    except discord.Forbidden:
        logger.warning(f"No permission to post fixed X link for message {message.id}")
    except Exception as e:
        logger.error(f"Error rewriting X links for message {message.id}: {e}", exc_info=True)


# Global error handler for app commands (slash commands)
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Handle errors from app commands, including cooldowns."""
    if isinstance(error, app_commands.CommandOnCooldown):
        await interaction.response.send_message(
            f"⏳ This command is on cooldown. Try again in {error.retry_after:.1f} seconds.",
            ephemeral=True
        )
    else:
        logger.error(f"App command error: {error}", exc_info=True)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "An error occurred while processing your command.",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "An error occurred while processing your command.",
                    ephemeral=True
                )
        except Exception:
            pass


@bot.event
async def on_ready():
    set_discord_client(bot) # Set the client instance for summarization tasks
    set_open_questions_client(bot)
    logger.info(f'Bot has successfully connected as {bot.user}')
    logger.info(f'Bot ID: {bot.user.id}')
    logger.info(f'Connected to {len(bot.guilds)} guilds')

    # Sync slash commands with Discord
    try:
        synced = await bot.tree.sync()
        logger.info(f'Synced {len(synced)} command(s)')
    except Exception as e:
        logger.error(f'Failed to sync commands: {e}')

    bot.add_view(LinkBoardView())

    # Initialize the database - critical for bot operation
    try:
        database.init_database()

        # Check if database connection is working
        if not database.check_database_connection():
            logger.critical('Database connection check failed. Shutting down.')
            await bot.close()
            return

        message_count = database.get_message_count()
        logger.info(f'Database initialized successfully. Current message count: {message_count}')

        # Log database file information
        db_file_path = os.path.join(os.getcwd(), database.DB_FILE)
        if os.path.exists(db_file_path):
            logger.info(f'Database file exists at: {db_file_path}')
            logger.info(f'Database file size: {os.path.getsize(db_file_path)} bytes')
        else:
            logger.critical(f'Database file does not exist at: {db_file_path}')
            await bot.close()
            return
    except Exception as e:
        logger.critical(f'Failed to initialize database: {str(e)}', exc_info=True)
        logger.critical('Database initialization is required for bot operation. Shutting down.')
        await bot.close()
        return

    # Start the daily summarization task if not already running
    if not daily_channel_summarization.is_running():
        daily_channel_summarization.start()
        logger.info("Started daily channel summarization task")

    if not morning_channel_summarization.is_running():
        morning_channel_summarization.start()
        logger.info("Started morning channel summarization task")

    # Start the daily role color charging task if not already running
    if not daily_role_color_charging.is_running():
        daily_role_color_charging.start()
        logger.info("Started daily role color charging task")

    # Start the Fred access expiry sweep if not already running
    if not frenbot_access_expiry_sweep.is_running():
        frenbot_access_expiry_sweep.start()
        logger.info("Started Fred access expiry sweep task")

    # Start the 23:00 UTC open-questions thread (before the 00:00 prune)
    if not daily_open_questions.is_running():
        daily_open_questions.start()
        logger.info("Started daily open-questions task")

    # #highlights cards (no-op unless HIGHLIGHTS_CHANNEL_ID)
    highlights.start(bot)

    # Log details about each connected guild
    for guild in bot.guilds:
        logger.info(f'Connected to guild: {guild.name} (ID: {guild.id}) - {len(guild.members)} members')

    # techfriendcommunity bridge (no-op unless BRIDGE_ENABLED)
    await start_bridge(bot)

@bot.event
async def on_guild_join(guild):
    """Log when the bot joins a new guild"""
    logger.info(f'Bot joined new guild: {guild.name} (ID: {guild.id}) - {len(guild.members)} members')

@bot.event
async def on_guild_remove(guild):
    """Log when the bot is removed from a guild"""
    logger.info(f'Bot removed from guild: {guild.name} (ID: {guild.id})')

@bot.event
async def on_error(event, *args, **kwargs):
    """Log Discord API errors"""
    logger.error(f'Discord error in {event}', exc_info=True)
    # Log additional context if available
    if args:
        logger.error(f'Error context args: {args}')
    if kwargs:
        logger.error(f'Error context kwargs: {kwargs}')

@bot.event
async def on_message(message):
    # Ignore messages from the bot itself
    if message.author == bot.user:
        return

    # Guild-wide anti-spam: no decoy channel. Immune members and ordinary
    # chat are skipped inside the handler. A live timeout/ban stops further
    # processing because the message is already gone.
    if message.guild and not message.author.bot:
        try:
            decision = await handle_honeypot_message(message)
            if (
                decision is not None
                and decision.actionable
                and not load_honeypot_rules().dry_run
            ):
                return
        except Exception as e:
            logger.error(
                f"Honeypot check failed for message {message.id}: {e}", exc_info=True
            )

    # Promo-only history. Off unless PROMO_ONLY_ENABLED is set, and even then
    # PROMO_ONLY_DRY_RUN (default on) logs the delete without doing it. A live
    # delete removes the message, so later handlers must not see it.
    if message.guild and not message.author.bot:
        try:
            verdict = await handle_promo_message(
                message,
                enabled=config.PROMO_ONLY_ENABLED,
                dry_run=config.PROMO_ONLY_DRY_RUN,
            )
            if verdict is not None and verdict.delete and not config.PROMO_ONLY_DRY_RUN:
                return
        except Exception as e:
            logger.error(
                f"Promo-only check failed for message {message.id}: {e}", exc_info=True
            )

    # Mirror to techfriendcommunity (never raises; no-op unless enabled)
    await handle_bridge_message(message)
    highlights.on_message(message)

    # Handle links dump channel logic first
    # This needs to happen before storing in database to avoid storing deleted messages
    handled_by_links_dump = await handle_links_dump_channel(message)
    if handled_by_links_dump:
        return  # Message was handled (deleted), stop processing

    # Helper function to recursively check reference chain for GIFs
    async def check_reference_chain_for_gif(msg, depth=0, max_depth=25):
        """
        Recursively follow message references to check if any message in the chain contains a GIF.
        Returns (has_gif, chain_depth, is_external) tuple.
        is_external=True means the reference is from a channel/server the bot can't access.
        """
        if depth >= max_depth:
            logger.warning(f"Reference chain depth limit reached ({max_depth})")
            # Allow deep chains - fail open to avoid blocking legitimate conversations
            return False, depth, False

        if not msg.reference or not msg.reference.message_id:
            return False, depth, False

        try:
            # Use existing utility to fetch referenced message (handles caching, cross-channel refs)
            ref_msg = await fetch_referenced_message(msg)

            if ref_msg is None:
                # Determine why we couldn't fetch: external server or deleted message
                ref_channel = bot.get_channel(msg.reference.channel_id) if msg.reference.channel_id else msg.channel
                if ref_channel is None:
                    logger.info(
                        f"Chain[{depth}] Cannot access channel {msg.reference.channel_id} - "
                        f"likely external server or no permission"
                    )
                    return True, depth, True  # Block external forwards we can't verify
                else:
                    # Channel exists but message couldn't be fetched (likely deleted or no permission)
                    logger.info(f"Chain[{depth}] Message {msg.reference.message_id} not accessible")
                    return False, depth, False  # Allow if just deleted

            # Successfully fetched message
            has_gif = message_contains_gif(ref_msg)
            logger.info(
                f"Chain[{depth}] msg {ref_msg.id} - "
                f"GIF: {has_gif} | "
                f"Embeds: {len(ref_msg.embeds)} | "
                f"Has ref: {ref_msg.reference is not None}"
            )

            if has_gif:
                return True, depth, False

            # Continue following the chain
            if ref_msg.reference:
                return await check_reference_chain_for_gif(ref_msg, depth + 1, max_depth)

            return False, depth, False
        except Exception as e:
            logger.error(f"Error checking chain at depth {depth}: {e}")
            return False, depth, False

        return False, depth, False

    # Check if this message references another message (reply or forward)
    # This must happen BEFORE the GIF check because forwards might not have GIF content loaded yet
    # Only native forwards inherit GIF status from the referenced message.
    # Ordinary replies are conversation context, even if an ancestor has a GIF.
    if not message.author.bot and should_check_gif_reference(message):
        try:
            logger.info(f"Reference detected - User: {message.author.id} | Ref: {message.reference.message_id}")

            # Log embed details of current message if present
            if message.embeds:
                for i, embed in enumerate(message.embeds):
                    logger.info(
                        f"Current msg embed {i}: "
                        f"type={getattr(embed, 'type', None)} | "
                        f"url={getattr(embed, 'url', None)}"
                    )

            # Check if the CURRENT message (the forward) contains a GIF
            current_has_gif = message_contains_gif(message)

            # Check the entire reference chain for GIFs
            chain_has_gif, chain_depth, is_external = await check_reference_chain_for_gif(message)
            logger.info(
                f"Chain check complete - GIF: {chain_has_gif} | "
                f"Depth: {chain_depth} | External: {is_external}"
            )

            if chain_has_gif or current_has_gif:
                # Check if user can post a GIF (read-only check, will record later)
                can_post_gif, seconds_remaining = await check_gif_rate_limit(
                    str(message.author.id), message.created_at
                )

                if can_post_gif:
                    # User is allowed to post - record it and let the forward through
                    logger.info(
                        f"Forward/reply with GIF allowed - User: {message.author.id} | "
                        f"Chain GIF: {chain_has_gif} | Current GIF: {current_has_gif}"
                    )
                    # Record the GIF post now (don't rely on direct GIF handler for forwards)
                    if chain_has_gif and not current_has_gif:
                        recorded, record_seconds_remaining = await check_and_record_gif_post(
                            str(message.author.id), message.created_at
                        )
                        if not recorded:
                            logger.info(
                                f"Blocking forward/reply (race-triggered rate limit) - "
                                f"User: {message.author.id} | Wait: {record_seconds_remaining}s"
                            )
                            try:
                                await message.delete()
                            except discord.NotFound:
                                pass
                            except discord.Forbidden:
                                logger.warning(f"No permission to delete message {message.id}")
                            except Exception as delete_error:
                                logger.error(f"Error deleting message: {delete_error}", exc_info=True)

                            wait_text = _format_gif_cooldown(record_seconds_remaining)
                            warning_message = (
                                f"{message.author.mention} You can only post one GIF every 5 minutes. "
                                f"Please wait {wait_text} before posting another GIF. "
                                f"This message will be deleted in 30 seconds."
                            )
                            warning_msg = None
                            try:
                                warning_msg = await message.channel.send(warning_message)
                            except Exception as send_error:
                                logger.error(f"Error sending rate limit warning: {send_error}", exc_info=True)
                            if warning_msg:
                                async def delete_warning_after_delay():
                                    await asyncio.sleep(GIF_WARNING_DELETE_DELAY)
                                    try:
                                        await warning_msg.delete()
                                    except Exception:
                                        pass
                                asyncio.create_task(delete_warning_after_delay())
                            return

                        logger.info(f"Recorded forwarded GIF for user {message.author.id}")
                    # If current_has_gif is also True, it will be recorded below in the direct handler
                else:
                    # User is rate limited - block the forward
                    logger.info(
                        f"Blocking forward/reply (rate limited) - User: {message.author.id} | "
                        f"Wait: {seconds_remaining}s"
                    )

                    # Delete the forward/reply
                    try:
                        await message.delete()
                    except discord.NotFound:
                        pass
                    except discord.Forbidden:
                        logger.warning(f"No permission to delete message {message.id}")
                    except Exception as delete_error:
                        logger.error(f"Error deleting message: {delete_error}", exc_info=True)

                    # Check if user has already been warned recently
                    user_id = str(message.author.id)
                    now = datetime.now(timezone.utc)
                    user_warning_expiry = _gif_warned_users.get(user_id)

                    # Clean up expired warnings
                    expired_users = [uid for uid, expiry in _gif_warned_users.items() if expiry <= now]
                    for uid in expired_users:
                        del _gif_warned_users[uid]

                    # Only send warning if user hasn't been warned recently
                    if user_warning_expiry is None or user_warning_expiry <= now:
                        # Send rate limit warning with bypass option
                        wait_text = _format_gif_cooldown(seconds_remaining)
                        bypass_cost = config.GIF_BYPASS_POINTS_COST

                        warning_message = (
                            f"{message.author.mention} You can only post one GIF every 5 minutes. "
                            f"Please wait {wait_text} before posting another GIF.\n\n"
                            f"💰 Use `/gif-bypass` to skip the wait for {bypass_cost} points. "
                            f"This message will be deleted in 30 seconds."
                        )

                        warning_msg = None
                        try:
                            warning_msg = await message.channel.send(warning_message)
                            # Mark user as warned for the next 5 minutes
                            _gif_warned_users[user_id] = now + timedelta(minutes=5)
                            logger.debug(f"User {user_id} warned about GIF limit (forward/reply), will suppress warnings until {_gif_warned_users[user_id]}")
                        except Exception as send_error:
                            logger.error(f"Error sending rate limit warning: {send_error}", exc_info=True)

                        if warning_msg:
                            async def delete_warning_after_delay():
                                await asyncio.sleep(GIF_WARNING_DELETE_DELAY)
                                try:
                                    await warning_msg.delete()
                                except Exception:
                                    pass

                            asyncio.create_task(delete_warning_after_delay())
                    else:
                        logger.debug(f"Suppressing duplicate GIF warning for user {user_id} (forward/reply)")

                    return  # Stop processing this message
        except discord.NotFound:
            pass  # Referenced message not found
        except discord.Forbidden:
            logger.warning(f"No permission to fetch referenced message {message.reference.message_id}")
        except Exception as ref_error:
            logger.error(f"Error fetching referenced message: {ref_error}", exc_info=True)

    # Check if message contains GIF (for all non-bot messages)
    has_gif = False
    if not message.author.bot:
        has_gif = message_contains_gif(message)
        if has_gif:
            logger.info(f"Direct GIF detected - User: {message.author.id} | Embeds: {len(message.embeds)}")

            # Log embed details
            if message.embeds:
                for i, embed in enumerate(message.embeds):
                    logger.info(
                        f"GIF embed {i}: "
                        f"type={getattr(embed, 'type', None)} | "
                        f"url={getattr(embed, 'url', None)}"
                    )

    # Enforce GIF posting limits for regular users (rate limiting only, forwards already handled above)
    if not message.author.bot and has_gif:
        # Check rate limit for direct GIF posts (forwards already blocked above)
        can_post_gif, seconds_remaining = await check_and_record_gif_post(
            str(message.author.id), message.created_at
        )

        if not can_post_gif:
            user_id = str(message.author.id)
            logger.info(
                f"Rate limited - User: {message.author.id} | Wait: {seconds_remaining}s"
            )

            # Delete the GIF message
            try:
                await message.delete()
                logger.debug(f"Deleted rate-limited GIF message {message.id}")
            except discord.NotFound:
                logger.info(f"GIF message {message.id} already deleted")
            except discord.Forbidden:
                logger.warning(
                    f"Insufficient permissions to delete GIF message {message.id}"
                )
            except Exception as delete_error:
                logger.error(
                    f"Unexpected error deleting GIF message {message.id}: {delete_error}",
                    exc_info=True,
                )

            # Check if user has already been warned recently
            now = datetime.now(timezone.utc)
            user_warning_expiry = _gif_warned_users.get(user_id)

            # Clean up expired warnings
            expired_users = [uid for uid, expiry in _gif_warned_users.items() if expiry <= now]
            for uid in expired_users:
                del _gif_warned_users[uid]

            # Only send warning if user hasn't been warned recently
            if user_warning_expiry is None or user_warning_expiry <= now:
                wait_text = _format_gif_cooldown(seconds_remaining)
                bypass_cost = config.GIF_BYPASS_POINTS_COST

                warning_message = (
                    f"{message.author.mention} You can only post one GIF every 5 minutes. "
                    f"Please wait {wait_text} before posting another GIF.\n\n"
                    f"💰 Use `/gif-bypass` to skip the wait for {bypass_cost} points. "
                    f"This message will be deleted in 30 seconds."
                )

                warning_msg = None
                try:
                    warning_msg = await message.channel.send(warning_message)
                    # Mark user as warned for the next 5 minutes
                    _gif_warned_users[user_id] = now + timedelta(minutes=5)
                    logger.debug(f"User {user_id} warned about GIF limit, will suppress warnings until {_gif_warned_users[user_id]}")
                except discord.Forbidden:
                    logger.warning(
                        f"Insufficient permissions to send GIF warning in channel {message.channel.id}"
                    )
                except Exception as send_error:
                    logger.error(
                        f"Failed to send GIF warning message in channel {message.channel.id}: {send_error}",
                        exc_info=True,
                    )

                if warning_msg:
                    async def delete_warning_after_delay():
                        await asyncio.sleep(GIF_WARNING_DELETE_DELAY)
                        try:
                            await warning_msg.delete()
                        except discord.NotFound:
                            logger.debug(
                                f"GIF warning message {warning_msg.id} already deleted"
                            )
                        except discord.Forbidden:
                            logger.warning(
                                f"Insufficient permissions to delete GIF warning message {warning_msg.id}"
                            )
                        except Exception as warning_delete_error:
                            logger.error(
                                f"Failed to delete GIF warning message {warning_msg.id}: {warning_delete_error}",
                                exc_info=True,
                            )

                    asyncio.create_task(delete_warning_after_delay())
            else:
                logger.debug(f"User {user_id} already warned, silently deleting GIF without additional warning")

            return

    # Log message details - safely handle DMs and different channel types
    guild_name = message.guild.name if message.guild else "DM"

    # Safely get channel name - different channel types might not have a name attribute
    if hasattr(message.channel, 'name'):
        channel_name = message.channel.name
    elif hasattr(message.channel, 'recipient'):
        # This is a DM channel
        channel_name = f"DM with {message.channel.recipient}"
    else:
        channel_name = "Unknown Channel"

    # Use display_name to show user's server nickname when available
    author_display = message.author.display_name if isinstance(message.author, discord.Member) else str(message.author)
    logger.info(f"Message received - Guild: {guild_name} | Channel: {channel_name} | Author: {author_display} | Content: {message.content[:50]}{'...' if len(message.content) > 50 else ''}")

    # Analyze images if present
    image_descriptions_json = None
    try:
        if message.attachments:
            image_analyses = await analyze_message_images(message)
            if image_analyses:
                # Convert to JSON for database storage
                image_descriptions_json = json.dumps(image_analyses)
                logger.info(f"Analyzed {len(image_analyses)} image(s) in message {message.id}")
    except Exception:
        logger.exception("Error analyzing images in message %s", message.id)

    # Store message in database
    try:
        # Determine if this is a command and what type
        is_command = False
        command_type = None

        bot_mention = f'<@{bot.user.id}>'
        bot_mention_alt = f'<@!{bot.user.id}>'
        if message.content.startswith(bot_mention) or message.content.startswith(bot_mention_alt):
            is_command = True
            command_type = "mention"
        elif message.content.startswith('/bot'):
            is_command = True
            command_type = "/bot"
        elif message.content.startswith('/sum-day'):
            is_command = True
            command_type = "/sum-day"
        elif message.content.startswith('/sum-hr'):
            is_command = True
            command_type = "/sum-hr"

        # Store in database
        guild_id = str(message.guild.id) if message.guild else None
        channel_id = str(message.channel.id)

        # Ensure database module is accessible
        if not database:
            logger.error("Database module not properly imported or initialized")
            return

        # Capture reply relationship if this message is a reply
        reply_to_message_id = None
        if message.reference and message.reference.message_id:
            reply_to_message_id = str(message.reference.message_id)

        success = database.store_message(
            message_id=str(message.id),
            author_id=str(message.author.id),
            author_name=str(message.author),
            channel_id=channel_id,
            channel_name=channel_name,
            content=message.content,
            created_at=message.created_at,
            guild_id=guild_id,
            guild_name=guild_name,
            is_bot=message.author.bot,
            is_command=is_command,
            command_type=command_type,
            image_descriptions=image_descriptions_json,
            reply_to_message_id=reply_to_message_id
        )

        if not success:
            # This is usually because the message already exists (common when bot restarts)
            logger.debug(f"Failed to store message {message.id} in database (likely duplicate)")

        # Note: Link summarization is reaction-based, not automatic.
        # See on_raw_reaction_add handler - links are summarized when:
        # - A thumbs up (👍) reaction is added to a message
        # This saves resources and ensures only community-approved links are summarized.
    except Exception as e:
        logger.error(f"Error storing message in database: {str(e)}", exc_info=True)

    # Post embed-friendly mirrors of any x.com/twitter.com post links.
    # Runs after the message is stored so the author's own message (and the point
    # credit derived from it) is already recorded and stays untouched.
    # Scheduled as a background task so its thread-creation delay doesn't hold up
    # command handling below. An X post in the links channel is seeded on the
    # repost, because this original message is deleted.
    if not await _message_will_be_reposted(message):
        await seed_links_dump_votes(message)
    asyncio.create_task(handle_x_link_rewrite(message))

    # If someone pings Fred without having paid for access, reply once with
    # how to enable it. Fred itself stays silent for those members.
    asyncio.create_task(handle_fred_mention_nudge(message, command_id=_fred_slash_command_id()))

    # Check if this is a command
    bot_mention = f'<@{bot.user.id}>'
    bot_mention_alt = f'<@!{bot.user.id}>'
    is_mention_command = bot_mention in message.content or bot_mention_alt in message.content
    is_sum_day_command = message.content.startswith('/sum-day')
    is_sum_hr_command = message.content.startswith('/sum-hr')

    # Process mention commands in any channel
    if is_mention_command:
        logger.debug(f"Processing mention command in channel #{message.channel.name}")
        await handle_bot_command(message, bot.user, bot)
        return

    # If not a command we recognize, ignore
    if not (is_sum_day_command or is_sum_hr_command):
        return

    # Process commands
    try:
        if is_sum_day_command:
            await handle_sum_day_command(message, bot.user)
        elif is_sum_hr_command:
            await handle_sum_hr_command(message, bot.user)
    except Exception as e:
        logger.error(f"Error processing command in on_message: {e}", exc_info=True)
        # Optionally notify about the error in the channel if it's a user-facing command error
        # await message.channel.send("Sorry, an error occurred while processing your command.")


@bot.event
async def on_member_join(member: discord.Member):
    """
    Record a join in the durable member record.

    Only fires when the members intent is enabled; the record is otherwise
    created on the member's first message, which is all the honeypot needs.
    """
    try:
        database.record_member_join(
            user_id=str(member.id),
            guild_id=str(member.guild.id),
            user_name=str(member),
            joined_at=member.joined_at
        )
    except Exception as e:
        logger.error(f"Error recording member join for {member.id}: {e}", exc_info=True)


# Catch GIFs added via message edits (e.g., embeds resolving after initial post)
@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    """Re-check edited messages for GIFs to prevent embed-based bypasses."""
    await handle_bridge_message_edit(before, after)
    if after.author == bot.user or after.author.bot:
        return

    # Only enforce if the message NOW contains a GIF that wasn't there before
    before_has_gif = message_contains_gif(before)
    after_has_gif = message_contains_gif(after)

    if after_has_gif and not before_has_gif:
        logger.info(f"New GIF detected in edited message - User: {after.author.id}")
        # Reuse the same enforcement logic by treating it as a new message check
        await on_message(after)


# Track messages that have already been successfully processed for link summarization
# Maps message_id -> timestamp for TTL-based eviction
# Entries expire after 24 hours to prevent unbounded memory growth
_summarized_message_ids = {}
_SUMMARIZED_TTL_SECONDS = 24 * 60 * 60  # 24 hours

# Track messages currently being processed to prevent race conditions
# This prevents duplicate summarizations when multiple 🔍 events arrive close together
_processing_message_ids = set()


def _cleanup_expired_summarized_ids():
    """Remove expired entries from _summarized_message_ids to prevent memory leaks."""
    current_time = time.time()
    expired_keys = [
        msg_id for msg_id, timestamp in _summarized_message_ids.items()
        if current_time - timestamp > _SUMMARIZED_TTL_SECONDS
    ]
    for key in expired_keys:
        del _summarized_message_ids[key]


def _is_message_summarized(message_id: int) -> bool:
    """Check if a message has been successfully summarized (within TTL)."""
    if message_id not in _summarized_message_ids:
        return False
    # Check if entry has expired
    if time.time() - _summarized_message_ids[message_id] > _SUMMARIZED_TTL_SECONDS:
        del _summarized_message_ids[message_id]
        return False
    return True


def _is_message_being_processed(message_id: int) -> bool:
    """Check if a message is currently being processed for summarization."""
    return message_id in _processing_message_ids


def _mark_message_processing(message_id: int) -> bool:
    """
    Mark a message as currently being processed.
    Returns True if successfully marked (wasn't already processing), False otherwise.
    """
    if message_id in _processing_message_ids:
        return False
    _processing_message_ids.add(message_id)
    return True


def _unmark_message_processing(message_id: int):
    """Remove a message from the processing set."""
    _processing_message_ids.discard(message_id)


def _mark_message_summarized(message_id: int):
    """Mark a message as successfully summarized."""
    _summarized_message_ids[message_id] = time.time()
    # Also remove from processing set
    _unmark_message_processing(message_id)
    # Periodically clean up expired entries (every 100 new entries)
    if len(_summarized_message_ids) % 100 == 0:
        _cleanup_expired_summarized_ids()


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    await handle_bridge_message_delete(payload)
    highlights.on_delete([payload.message_id])


@bot.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent):
    highlights.on_delete(payload.message_ids)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    highlights.on_reaction(payload)


async def seed_links_dump_votes(message: discord.Message, human_repost: bool = False) -> None:
    """Add 🔼 then 🔽 on a link posted in #links-dump. Failures are logged."""
    if not should_seed_votes(message, config.links_dump_channel_id, human_repost=human_repost):
        return
    try:
        await seed_vote_reactions(message)
        logger.info(f"Seeded vote arrows on links-dump message {message.id}")
    except discord.Forbidden:
        logger.warning(f"No permission to add vote arrows on message {message.id}")
    except discord.HTTPException as e:
        logger.warning(f"Could not add vote arrows on message {message.id}: {e}")


async def enforce_one_vote(payload: discord.RawReactionActionEvent) -> None:
    """A member keeps one arrow. Adding one removes the other."""
    chosen = str(payload.emoji)
    other = opposite_vote(chosen)
    if other is None or payload.user_id == bot.user.id:
        return
    try:
        channel = bot.get_channel(payload.channel_id) or await bot.fetch_channel(payload.channel_id)
        if not hasattr(channel, "fetch_message"):
            return
        message = await channel.fetch_message(payload.message_id)
        for reaction in message.reactions:
            if str(reaction.emoji) != other:
                continue
            voters = [user async for user in reaction.users()]
            if not member_voted(voters, payload.user_id):
                return
            await reaction.remove(discord.Object(id=payload.user_id))
            logger.info(
                f"Removed {other} from user {payload.user_id} on message {message.id}"
            )
            return
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
        logger.warning(f"Could not enforce one vote on message {payload.message_id}: {e}")


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """
    Handle reaction-based link summarization using raw events.

    Using on_raw_reaction_add instead of on_reaction_add ensures this works
    for messages not in the bot's cache (e.g., older messages or after restart).

    Links are summarized when a magnifying glass (🔍) reaction is added to a message containing links.
    This ensures only community-approved links are summarized.
    """
    # The bot's own seed arrow is not a vote.
    me = bot.user
    if me is None or payload.user_id != me.id:
        highlights.on_reaction(payload)
    if not (me is not None and payload.user_id == me.id and str(payload.emoji) in VOTE_EMOJIS):
        await handle_bridge_reaction(payload)
    if str(payload.emoji) in VOTE_EMOJIS:
        await enforce_one_vote(payload)
    # Only process magnifying glass reactions
    if str(payload.emoji) != '🔍':
        return

    # Skip if already successfully processed this message
    if _is_message_summarized(payload.message_id):
        return

    # Fetch the channel and message (required for raw events)
    try:
        channel = bot.get_channel(payload.channel_id)
        if channel is None:
            channel = await bot.fetch_channel(payload.channel_id)
        message = await channel.fetch_message(payload.message_id)
    except discord.NotFound:
        logger.debug(f"Message {payload.message_id} not found for reaction processing")
        return
    except discord.Forbidden:
        logger.debug(f"No permission to fetch message {payload.message_id}")
        return
    except Exception as e:
        logger.error(f"Error fetching message for reaction: {str(e)}")
        return

    # Skip bot messages, except the bot's own reposts - those carry a human's words
    if message.author.bot and not is_x_link_repost(message):
        return

    # Check if this message contains any URLs
    url_pattern = r'https?://(?:[-\w.]|(?:%[\da-fA-F]{2}))+(?:/[^\s]*)?(?:\?[^\s]*)?'
    urls = re.findall(url_pattern, message.content or '')

    if not urls:
        return

    # Count magnifying glass reactions
    mag_count = 0
    for r in message.reactions:
        if str(r.emoji) == '🔍':
            mag_count = r.count
            break

    # Check trigger condition: 1+ magnifying glass reaction
    community_triggered = mag_count >= 1

    if not community_triggered:
        return

    trigger_reason = f"{mag_count} mag reaction(s)"
    logger.info(f"Link summarization triggered by {trigger_reason} for message {message.id}")

    # Mark as processing to prevent race conditions from concurrent reaction events
    # If another event already started processing, skip this one
    if not _mark_message_processing(message.id):
        logger.debug(f"Message {message.id} already being processed, skipping duplicate")
        return

    # Track if summarization was successful
    summarization_succeeded = False

    try:
        # Handle X/Twitter post summarization
        try:
            x_post_handled = await handle_x_post_summary(message)
            if x_post_handled:
                logger.debug(f"X post summary handled for message {message.id}")
                summarization_succeeded = True
        except Exception as e:
            logger.error(f"Error in X post summary handler: {str(e)}", exc_info=True)

        # Handle regular link summarization (non-X.com, non-YouTube URLs)
        try:
            link_handled = await handle_link_summary(message)
            if link_handled:
                logger.debug(f"Link summary handled for message {message.id}")
                summarization_succeeded = True
        except Exception as e:
            logger.error(f"Error in link summary handler: {str(e)}", exc_info=True)

        # Only mark as processed after successful summarization
        # This allows retries on transient failures
        if summarization_succeeded:
            _mark_message_summarized(message.id)
    finally:
        # If summarization failed, remove from processing set to allow retries
        if not summarization_succeeded:
            _unmark_message_processing(message.id)


# Helper function for slash command handling
async def _handle_slash_command_wrapper(
    interaction: discord.Interaction,
    command_name: str,
    hours: int = 24,
    error_message: Optional[str] = None
) -> None:
    """Unified wrapper for slash command handling with error management."""
    # Only defer if the interaction hasn't been acknowledged yet
    try:
        if not interaction.response.is_done():
            await interaction.response.defer()
    except discord.NotFound as e:
        # 10062: Unknown interaction (typically expired or invalid token)
        if e.code == 10062:
            logger.error(f"Interaction expired or unknown for {command_name} - cannot defer response")
            return  # Can't safely respond to this interaction anymore
        # Re-raise other NotFound exceptions
        raise
    except discord.HTTPException as e:
        # 40060: Interaction has already been acknowledged
        if e.status == 400 and e.code == 40060:
            logger.warning(f"Interaction already acknowledged for {command_name}, continuing without deferring...")
        else:
            # Re-raise other HTTP exceptions
            raise

    if error_message is None:
        error_message = f"Sorry, an error occurred while processing the {command_name} command. Please try again later."

    # Validate hours parameter for sum-hr command
    if command_name == "sum-hr":
        import config
        if hours < 1 or hours > config.MAX_SUMMARY_HOURS:
            try:
                allowed_mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
                await interaction.followup.send(config.ERROR_MESSAGES['invalid_hours_range'], ephemeral=True, allowed_mentions=allowed_mentions)
                return
            except Exception as e:
                logger.error(f"Failed to send validation error for {command_name}: {e}")
                return

        # Warn for large summaries that may take longer
        if hours > config.LARGE_SUMMARY_THRESHOLD:
            error_message = config.ERROR_MESSAGES['large_summary_warning'].format(hours=hours) + " and could impact performance."

    try:
        from command_abstraction import (
            create_context_from_interaction,
            create_response_sender,
            create_thread_manager,
            handle_summary_command
        )

        context = create_context_from_interaction(interaction, f"/{command_name}" + (f" {hours}" if hours != 24 else ""))
        response_sender = create_response_sender(interaction)
        thread_manager = create_thread_manager(interaction)

        await handle_summary_command(context, response_sender, thread_manager, hours=hours, bot_user=bot.user)

    except Exception as e:
        logger.error(f"Error in {command_name} slash command: {e}", exc_info=True)
        try:
            allowed_mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
            await interaction.followup.send(error_message, ephemeral=True, allowed_mentions=allowed_mentions)
        except (discord.HTTPException, discord.Forbidden, discord.NotFound) as followup_error:
            logger.warning(f"Failed to send error followup for {command_name}: {followup_error}")
        except Exception as unexpected_error:
            logger.error(f"Unexpected error sending followup for {command_name}: {unexpected_error}", exc_info=True)

# Slash Commands
@bot.tree.command(name="sum-day", description="Generate a summary of messages from today")
async def sum_day_slash(interaction: discord.Interaction):
    """Slash command version of /sum-day"""
    await _handle_slash_command_wrapper(interaction, "sum-day", hours=24)

@bot.tree.command(name="sum-hr", description="Generate a summary of messages from the past N hours")
async def sum_hr_slash(interaction: discord.Interaction, hours: int):
    """Slash command version of /sum-hr"""
    # Immediately defer to avoid timeout, then do validation in wrapper
    await _handle_slash_command_wrapper(interaction, "sum-hr", hours=hours)

@bot.tree.command(name="points", description="Check your points or another user's points")
async def points_slash(interaction: discord.Interaction, user: discord.User = None):
    """
    Slash command to check points for yourself or another user.

    Args:
        interaction: The Discord interaction
        user: Optional user to check points for (defaults to command user)
    """
    try:
        # Determine which user to check
        target_user = user if user else interaction.user

        # Get guild ID
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)
        user_id = str(target_user.id)

        # Get points from database
        summary = database.get_user_points_summary(user_id, guild_id)
        points = summary['points']

        # Format response
        if target_user.id == interaction.user.id:
            message = f"🏆 **Your Points**: {points}"
        else:
            message = f"🏆 **{target_user.display_name}'s Points**: {points}"

        # Spending points shouldn't erase the record of having earned them, so
        # the all-time total is shown whenever any have been spent.
        if summary['spent'] > 0:
            message += (
                f"\n📈 Earned all-time: **{summary['lifetime_points']}** "
                f"({summary['spent']} spent)"
            )

        await interaction.response.send_message(message, ephemeral=True)
        logger.info(
            f"User {interaction.user.name} checked points for {target_user.name}: "
            f"{points} (lifetime {summary['lifetime_points']})"
        )

    except Exception as e:
        logger.error(f"Error in /points command: {str(e)}", exc_info=True)
        await interaction.response.send_message(
            "❌ An error occurred while retrieving points. Please try again later.",
            ephemeral=True
        )


@bot.tree.command(name="gif-bypass", description="Use points to bypass the GIF rate limit")
async def gif_bypass_slash(interaction: discord.Interaction):
    """
    Slash command to bypass GIF rate limit using points.
    Responds ephemerally (only visible to the user).
    """
    try:
        # Validate guild context
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ This command can only be used in a server.",
                ephemeral=True
            )
            return

        user_id = str(interaction.user.id)
        guild_id = str(interaction.guild.id)
        bypass_cost = config.GIF_BYPASS_POINTS_COST

        # Check if user is currently rate limited
        can_post, seconds_remaining = await check_gif_rate_limit(user_id)

        if can_post:
            await interaction.response.send_message(
                "✅ You're not currently rate limited! You can post a GIF right now.",
                ephemeral=True
            )
            return

        # Check if user has enough points
        current_points = database.get_user_points(user_id, guild_id)

        if current_points < bypass_cost:
            wait_text = _format_gif_cooldown(seconds_remaining)
            await interaction.response.send_message(
                f"❌ You need {bypass_cost} points to bypass the GIF limit, but you only have {current_points} points.\n\n"
                f"⏳ Time remaining: {wait_text}",
                ephemeral=True
            )
            return

        # Deduct points
        success = database.deduct_user_points(user_id, guild_id, bypass_cost)
        if not success:
            await interaction.response.send_message(
                "❌ Failed to deduct points. Please try again.",
                ephemeral=True
            )
            return

        # Record the bypass in the GIF limiter
        await record_gif_bypass(user_id)

        # Get remaining points
        remaining_points = database.get_user_points(user_id, guild_id)

        await interaction.response.send_message(
            f"✅ GIF bypass activated! {bypass_cost} points deducted.\n\n"
            f"💰 Remaining points: {remaining_points}\n"
            f"🎬 You can now post a GIF!",
            ephemeral=True
        )

        logger.info(f"User {interaction.user.name} ({user_id}) used /gif-bypass for {bypass_cost} points in guild {guild_id}")

    except Exception as e:
        logger.error(f"Error in /gif-bypass command: {str(e)}", exc_info=True)
        await interaction.response.send_message(
            "❌ An error occurred. Please try again later.",
            ephemeral=True
        )


def format_leaderboard_message(leaderboard: List[Dict[str, Any]], order_by: str) -> str:
    """Render a leaderboard as a Discord message (see leaderboard_format.py)."""
    return _format_leaderboard_message(leaderboard, order_by)


@bot.tree.command(
    name="leaderboard",
    description="Points standings: all-time earned, spendable balance, or biggest spenders",
)
@app_commands.choices(
    board=[
        app_commands.Choice(name="all-time (earned)", value="all-time"),
        app_commands.Choice(name="balance (left to spend)", value="balance"),
        app_commands.Choice(name="biggest spenders", value="spenders"),
    ]
)
async def leaderboard_slash(interaction: discord.Interaction, board: str = "all-time", limit: int = 10):
    """
    Slash command to display the points leaderboard.

    Args:
        interaction: The Discord interaction
        board: Which standings to show (all-time, balance or spenders)
        limit: Number of top users to display (default: 10, max: 25)
    """
    try:
        # Validate limit
        if limit < 1:
            await interaction.response.send_message(
                "❌ Limit must be at least 1.",
                ephemeral=True
            )
            return

        if limit > 25:
            await interaction.response.send_message(
                "❌ Limit cannot exceed 25 users.",
                ephemeral=True
            )
            return

        # Get guild ID
        if not interaction.guild:
            await interaction.response.send_message(
                "❌ This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)

        # Get leaderboard from database. The default board is everything the
        # member has ever earned, so spending a colour's daily point does not
        # push them down the rankings.
        order_by = order_for(board)

        leaderboard = database.get_leaderboard(guild_id, limit, order_by=order_by)

        if not leaderboard:
            await interaction.response.send_message(
                "📊 No points have been awarded yet. Start contributing to the community!",
                ephemeral=True
            )
            return

        message = format_leaderboard_message(leaderboard, order_by)

        await interaction.response.send_message(message, ephemeral=False)
        logger.info(f"User {interaction.user.name} requested leaderboard ({order_by}, top {limit})")

    except Exception as e:
        logger.error(f"Error in /leaderboard command: {str(e)}", exc_info=True)
        await interaction.response.send_message(
            "❌ An error occurred while retrieving the leaderboard. Please try again later.",
            ephemeral=True
        )


@bot.tree.command(name="ask", description="Ask a question using context from past conversations in this server")
async def ask_slash(interaction: discord.Interaction, question: str, hours: int = None):
    """
    Slash command to ask questions based on database conversation history.

    Args:
        interaction: The Discord interaction
        question: The question to ask
        hours: Optional number of hours to filter history (if not set, uses last 100 messages)
    """
    try:
        # Validate hours if provided
        if hours is not None:
            if hours < 1:
                await interaction.response.send_message(
                    "Hours must be at least 1.",
                    ephemeral=True
                )
                return

            if hours > 168:
                hours = 168  # Cap at 7 days

        # Get guild ID
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)
        channel_id = str(interaction.channel.id) if interaction.channel else None
        channel_name = interaction.channel.name if hasattr(interaction.channel, 'name') else "general"

        # Send initial message with processing indicator and question
        await interaction.response.send_message(f"❓ **Question:** {question}\n\n🔍 *Processing, please wait...*")
        initial_message = await interaction.original_response()

        # Extract keywords from the question for search
        # Simple keyword extraction: split by spaces, filter short words
        words = question.lower().split()
        keywords = [w.strip('?.,!:;') for w in words if len(w) > 3]

        # Remove common stop words
        stop_words = {'what', 'when', 'where', 'which', 'that', 'this', 'with', 'from', 'have', 'been', 'were', 'they', 'their', 'about', 'could', 'would', 'should', 'there', 'here', 'does', 'more', 'some', 'into', 'just', 'also', 'than', 'then', 'only'}
        keywords = [w for w in keywords if w not in stop_words]

        # Get messages - either by keyword search or recent messages
        # Default: fetch last 100 messages (no time filter unless hours is specified)
        messages = []
        if keywords:
            # Search by keywords
            messages = await asyncio.to_thread(
                database.search_messages_by_keywords,
                keywords=keywords[:5],  # Limit to 5 keywords
                guild_id=guild_id,
                hours=hours,  # None means no time filter
                limit=75
            )

        # If keyword search found few results, supplement with recent messages
        if len(messages) < 20:
            recent_messages = await asyncio.to_thread(
                database.get_recent_messages_for_context,
                guild_id=guild_id,
                hours=hours,  # None means no time filter, just get last N messages
                limit=100 - len(messages)
            )
            # Merge, avoiding duplicates
            existing_ids = {m['id'] for m in messages}
            for msg in recent_messages:
                if msg['id'] not in existing_ids:
                    messages.append(msg)

        # Sort by time (oldest first for conversation flow)
        messages.sort(key=lambda x: x.get('created_at', datetime.min))

        # Call the LLM with database context
        response = await call_llm_with_database_context(
            query=question,
            messages=messages,
            channel_name=channel_name
        )

        # Create a thread attached to the initial message
        thread_name = f"Q: {question[:50]}{'...' if len(question) > 50 else ''}"

        try:
            thread = await initial_message.create_thread(
                name=thread_name,
                auto_archive_duration=1440  # 24 hours
            )
        except discord.HTTPException as e:
            logger.warning(f"Failed to create thread from message: {e}, falling back to channel thread")
            thread = await interaction.channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.public_thread,
                auto_archive_duration=1440
            )

        # Send response in the thread
        response_parts = await split_long_message(response, max_length=1900)
        for part in response_parts:
            await thread.send(part)

        # Edit the initial message to show the question
        time_desc = "24 hours" if hours == 24 else f"{hours} hours"
        await initial_message.edit(
            content=f"❓ **Question:** {question}\n*Searched {len(messages)} messages from the past {time_desc}*"
        )

        logger.info(f"User {interaction.user.name} used /ask: '{question[:50]}...' - found {len(messages)} messages")

        # Store the question as a command in the database
        await asyncio.to_thread(
            database.store_message,
            message_id=str(interaction.id),
            author_id=str(interaction.user.id),
            author_name=str(interaction.user),
            channel_id=channel_id or "",
            channel_name=channel_name,
            guild_id=guild_id,
            guild_name=interaction.guild.name if interaction.guild else "",
            content=f"/ask {question}",
            created_at=datetime.now(timezone.utc),
            is_bot=False,
            is_command=True,
            command_type="ask"
        )

    except Exception as e:
        logger.error(f"Error in /ask command: {str(e)}", exc_info=True)
        try:
            await interaction.followup.send(
                "An error occurred while processing your question. Please try again later.",
                ephemeral=True
            )
        except Exception:
            pass


# ==================== Role Color Commands ====================

async def _ensure_color_role_position(guild: discord.Guild, color_role: discord.Role, bot_top_role: Optional[discord.Role]) -> bool:
    """
    Ensure a color role is positioned high enough in the hierarchy to be visible.

    Discord shows the color of the highest positioned role. Color roles need to be
    above other colored roles for users to see their custom color.

    Args:
        guild: The Discord guild
        color_role: The color role to position
        bot_top_role: The bot's highest role (used as upper limit)

    Returns:
        True if positioning succeeded, False otherwise
    """
    try:
        if not bot_top_role:
            logger.warning("Bot has no roles, cannot position color role")
            return False

        # Calculate target position: just below the bot's highest role
        # This ensures color roles are above most user roles but below admin/mod roles
        target_position = max(1, bot_top_role.position - 1)

        # Only move if the role is currently lower than target
        if color_role.position >= target_position:
            logger.debug(f"Role {color_role.name} already at position {color_role.position}, target was {target_position}")
            return True

        # Use edit_role_positions for atomic, reliable positioning
        # This is more reliable than role.edit(position=X)
        positions = {color_role: target_position}

        try:
            await guild.edit_role_positions(positions=positions, reason="Positioning color role for visibility")
            logger.info(f"Moved role {color_role.name} to position {target_position} (was {color_role.position})")
            return True
        except discord.Forbidden:
            logger.warning(f"Could not move role {color_role.name} - insufficient permissions")
            return False
        except discord.HTTPException as e:
            # Fallback: try using role.edit() if edit_role_positions fails
            logger.warning(f"edit_role_positions failed ({e}), trying role.edit fallback")
            try:
                await color_role.edit(position=target_position, reason="Positioning color role for visibility")
                logger.info(f"Moved role {color_role.name} to position {target_position} using fallback")
                return True
            except discord.Forbidden:
                logger.warning(f"Fallback also failed for role {color_role.name}")
                return False

    except Exception as e:
        logger.error(f"Error positioning color role {color_role.name}: {str(e)}", exc_info=True)
        return False


async def get_or_create_color_role(guild: discord.Guild, color_name: str, color_hex: str) -> Optional[discord.Role]:
    """
    Get or create a shared color role.

    Args:
        guild: The Discord guild
        color_name: Name of the color
        color_hex: Hex color code

    Returns:
        The created/found role, or None on failure
    """
    try:
        # Role name format: "color-{colorname}" - shared by all users with this color
        role_name = f"color-{color_name}"

        # Check if role already exists
        existing_role = discord.utils.get(guild.roles, name=role_name)

        # Convert hex to discord.Color
        color_int = int(color_hex.lstrip('#'), 16)
        discord_color = discord.Color(color_int)

        # Get the bot's highest role to use as reference for positioning
        bot_member = guild.me
        bot_top_role = bot_member.top_role if bot_member else None

        if existing_role:
            # Security check: ensure color roles have no permissions
            # This prevents privilege escalation if someone manually edits the role
            needs_update = False
            update_kwargs = {"reason": "Security: ensuring color role has no permissions"}

            if existing_role.color != discord_color:
                update_kwargs["color"] = discord_color
                needs_update = True

            if existing_role.permissions != discord.Permissions.none():
                update_kwargs["permissions"] = discord.Permissions.none()
                needs_update = True
                logger.warning(f"Role {role_name} had permissions, resetting to none for security")

            if existing_role.hoist:
                update_kwargs["hoist"] = False
                needs_update = True

            if existing_role.mentionable:
                update_kwargs["mentionable"] = False
                needs_update = True

            if needs_update:
                await existing_role.edit(**update_kwargs)
                logger.info(f"Updated existing role {role_name} settings")

            # Move the role to just below the bot's top role for visibility
            # Use edit_role_positions for reliable positioning
            await _ensure_color_role_position(guild, existing_role, bot_top_role)

            return existing_role

        # Create a new role with NO permissions (color-only role for security)
        new_role = await guild.create_role(
            name=role_name,
            color=discord_color,
            permissions=discord.Permissions.none(),  # Explicitly no permissions for security
            hoist=False,  # Don't display separately in member list
            mentionable=False,  # Can't be mentioned (prevents ping abuse)
            reason=f"Shared color role for {color_name}"
        )

        # Move the new role higher in the hierarchy so the color is visible
        await _ensure_color_role_position(guild, new_role, bot_top_role)
        logger.info(f"Created new color role {role_name}")

        return new_role

    except discord.Forbidden:
        logger.error(f"Bot lacks permission to create/edit roles in guild {guild.id}")
        return None
    except Exception as e:
        logger.error(f"Error creating color role: {str(e)}", exc_info=True)
        return None


async def remove_color_role_from_user(guild: discord.Guild, user: discord.Member, role_id: str) -> bool:
    """
    Remove a color role from a user (does not delete the role).

    Args:
        guild: The Discord guild
        user: The user to remove the role from
        role_id: The role ID to remove

    Returns:
        True if successful, False otherwise
    """
    try:
        role = guild.get_role(int(role_id))

        if role and role in user.roles:
            await user.remove_roles(role, reason=f"Color role removed by {user.name}")
            logger.info(f"Removed color role {role.name} from user {user.name}")
            return True
        return False

    except discord.Forbidden:
        logger.error(f"Bot lacks permission to remove roles in guild {guild.id}")
        return False
    except Exception as e:
        logger.error(f"Error removing color role from user: {str(e)}", exc_info=True)
        return False


async def color_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """
    Autocomplete function for color names.
    Shows available colors that match what the user is typing.
    """
    import config
    available_colors = getattr(config, 'AVAILABLE_ROLE_COLORS', {})

    # Filter colors that start with or contain what the user typed
    current_lower = current.lower()
    matches = [
        app_commands.Choice(name=f"{color} ({hex_code})", value=color)
        for color, hex_code in sorted(available_colors.items())
        if current_lower in color.lower()
    ]

    # Discord limits to 25 choices max
    return matches[:25]


@bot.tree.command(name="color-set", description="Set your name color (costs points per day)")
@app_commands.checks.cooldown(1, 30.0, key=lambda i: (i.guild_id, i.user.id))
@app_commands.autocomplete(color=color_autocomplete)
async def color_set_slash(interaction: discord.Interaction, color: str):
    """
    Slash command to set a custom name color.
    Rate limited to 1 use per 30 seconds per user per guild.

    Args:
        interaction: The Discord interaction
        color: The color name to set
    """
    import config

    free_change_used = False
    free_change_prev_ts: Optional[str] = None
    color_change_successful = False

    try:
        # Validate guild context
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)
        user_name = interaction.user.name

        # Normalize color input
        color_lower = color.lower().strip()

        # Check if color is valid
        available_colors = getattr(config, 'AVAILABLE_ROLE_COLORS', {})
        if color_lower not in available_colors:
            color_list = ', '.join(sorted(available_colors.keys()))
            await interaction.response.send_message(
                f"Invalid color. Available colors: {color_list}",
                ephemeral=True
            )
            return

        color_hex = available_colors[color_lower]
        points_per_day = getattr(config, 'ROLE_COLOR_POINTS_PER_DAY', 1)
        points_to_charge_now = points_per_day

        member = interaction.user
        if not isinstance(member, discord.Member):
            member = interaction.guild.get_member(interaction.user.id)

        if not member:
            await interaction.response.send_message(
                "Could not find you in this server.",
                ephemeral=True
            )
            return

        free_change_eligible = _member_has_free_weekly_color_change_role(member)
        free_change_cooldown_days = getattr(config, 'ROLE_COLOR_FREE_CHANGE_COOLDOWN_DAYS', 7)

        if free_change_eligible:
            claimed, free_change_prev_ts = database.claim_free_role_color_change_with_rollback(
                user_id, guild_id, free_change_cooldown_days
            )
            if claimed:
                points_to_charge_now = 0
                free_change_used = True

        # Check if user has enough points for this color change
        current_points = database.get_user_points(user_id, guild_id)
        if current_points < points_to_charge_now:
            if free_change_used:
                database.rollback_free_role_color_change(user_id, guild_id, free_change_prev_ts)
            await interaction.response.send_message(
                f"You need at least {points_to_charge_now} points to set a color. You have {current_points} points.",
                ephemeral=True
            )
            return

        # Defer response since role creation might take a moment
        await interaction.response.defer(ephemeral=True)

        # Get or create the color role
        # Check if user already has an active color (will remove old role after success)
        existing_color = database.get_user_role_color(user_id, guild_id)

        role = await get_or_create_color_role(interaction.guild, color_lower, color_hex)

        if not role:
            if free_change_used:
                database.rollback_free_role_color_change(user_id, guild_id, free_change_prev_ts)
            await interaction.followup.send(
                "Failed to create color role. The bot may not have permission to manage roles.",
                ephemeral=True
            )
            return

        # Assign the role to the user
        try:
            await member.add_roles(role, reason="Custom color set via /color-set")
            logger.info(f"Assigned role {role.name} (position {role.position}) to {member.name}")
        except (discord.Forbidden, discord.HTTPException):
            if free_change_used:
                database.rollback_free_role_color_change(user_id, guild_id, free_change_prev_ts)
            await interaction.followup.send(
                "Failed to assign the role. The bot may not have permission or the role is higher than the bot's highest role.",
                ephemeral=True
            )
            return

        # Deduct points for the first day
        if points_to_charge_now > 0:
            if not database.deduct_user_points(user_id, guild_id, points_to_charge_now):
                # Rollback - remove role if points deduction failed
                await member.remove_roles(role, reason="Points deduction failed")
                if free_change_used:
                    database.rollback_free_role_color_change(user_id, guild_id, free_change_prev_ts)
                await interaction.followup.send(
                    "Failed to deduct points. Please try again.",
                    ephemeral=True
                )
                return

        # Save to database
        free_change_started_at = None
        if free_change_used:
            free_change_started_at = datetime.now(timezone.utc).isoformat()

        if not database.set_user_role_color(
            author_id=user_id,
            author_name=user_name,
            guild_id=guild_id,
            role_id=str(role.id),
            color_hex=color_hex,
            color_name=color_lower,
            points_per_day=points_per_day,
            free_change_started_at=free_change_started_at
        ):
            # Rollback - remove role and refund points if DB write failed
            await member.remove_roles(role, reason="Database write failed - rollback")
            if points_to_charge_now > 0:
                database.award_points_to_user(
                    user_id, user_name, guild_id, points_to_charge_now, counts_as_earned=False
                )
            if free_change_used:
                database.rollback_free_role_color_change(user_id, guild_id, free_change_prev_ts)
            await interaction.followup.send(
                "Failed to save color settings. Your points have been refunded. Please try again.",
                ephemeral=True
            )
            return

        if free_change_used:
            logger.info(f"Free role color change claimed for {user_name} ({user_id})")

        # Mark as successful immediately after DB commit so later UI/role cleanup
        # errors don't roll back the free claim.
        color_change_successful = True

        # After all steps succeed, remove old role if user had one (but not if same role)
        if existing_color:
            old_role_id = existing_color['role_id']
            # Skip removal if old role is the same as the new role (same color selected)
            if old_role_id != str(role.id):
                old_role = interaction.guild.get_role(int(old_role_id))
                if old_role and old_role in member.roles:
                    try:
                        await member.remove_roles(old_role, reason="Switched to new color")
                    except discord.Forbidden:
                        # Can't remove old role (may be higher than bot's role), but new color is set
                        logger.warning(f"Could not remove old color role {old_role.name} from {user_name} - insufficient permissions")

        remaining_points = current_points - points_to_charge_now
        if not free_change_used:
            upfront_cost_text = f"Cost right now: {points_to_charge_now} point(s)"
            daily_cost_text = f"Daily cost: {points_per_day} point(s) per day"
            remove_hint = "Use `/color-remove` to remove your color and stop the daily charge."
        else:
            cooldown_label = f"{free_change_cooldown_days} day(s)" if free_change_cooldown_days != 7 else "weekly"
            upfront_cost_text = f"Cost right now: 0 point(s) (free {cooldown_label} change for eligible role)"
            daily_cost_text = f"Daily cost: 0 points during your free {cooldown_label} period"
            remove_hint = f"Use `/color-remove` to remove your color. The free period lasts {cooldown_label}."
        await interaction.followup.send(
            f"Your name color has been set to **{color_lower}**!\n"
            f"{upfront_cost_text}\n"
            f"{daily_cost_text}\n"
            f"Remaining points: {remaining_points}\n\n"
            f"{remove_hint}",
            ephemeral=True
        )

        logger.info(f"User {user_name} ({user_id}) set color to {color_lower} in guild {guild_id}")

    except Exception as e:
        logger.error(f"Error in /color-set command: {str(e)}", exc_info=True)
        if free_change_used and not color_change_successful:
            try:
                database.rollback_free_role_color_change(user_id, guild_id, free_change_prev_ts)
            except Exception:
                pass
        try:
            await interaction.followup.send(
                "An error occurred while setting your color. Please try again later.",
                ephemeral=True
            )
        except Exception:
            pass


@bot.tree.command(name="color-remove", description="Remove your custom name color")
@app_commands.checks.cooldown(1, 30.0, key=lambda i: (i.guild_id, i.user.id))
async def color_remove_slash(interaction: discord.Interaction):
    """
    Slash command to remove a custom name color.
    Rate limited to 1 use per 30 seconds per user per guild.

    Args:
        interaction: The Discord interaction
    """
    try:
        # Validate guild context
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)

        # Check if user has an active color
        color_info = database.get_user_role_color(user_id, guild_id)

        if not color_info:
            await interaction.response.send_message(
                "You don't have an active color role.",
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        # Get member
        member = interaction.user
        if not isinstance(member, discord.Member):
            member = interaction.guild.get_member(interaction.user.id)

        if not member:
            await interaction.followup.send(
                "Could not find you in this server.",
                ephemeral=True
            )
            return

        # Remove the role from user (role is shared, so don't delete it)
        role_id = color_info['role_id']
        role = interaction.guild.get_role(int(role_id))

        # Check if user actually has the role before trying to remove
        user_has_role = role and role in member.roles

        if user_has_role:
            role_removed = await remove_color_role_from_user(interaction.guild, member, role_id)
            if not role_removed:
                # Role removal failed (permissions issue)
                await interaction.followup.send(
                    "Failed to remove the color role. The bot may not have permission. Please contact an admin.",
                    ephemeral=True
                )
                return
        # If role doesn't exist or user doesn't have it, we can still clean up the DB record

        # Clean up the DB record
        database.remove_user_role_color(user_id, guild_id)

        await interaction.followup.send(
            f"Your color role has been removed. You will no longer be charged daily points.",
            ephemeral=True
        )

        logger.info(f"User {interaction.user.name} ({user_id}) removed their color in guild {guild_id}")

    except Exception as e:
        logger.error(f"Error in /color-remove command: {str(e)}", exc_info=True)
        try:
            await interaction.followup.send(
                "An error occurred while removing your color. Please try again later.",
                ephemeral=True
            )
        except Exception:
            pass


@bot.tree.command(name="color-list", description="List all available colors and their costs")
async def color_list_slash(interaction: discord.Interaction):
    """
    Slash command to list all available colors.

    Args:
        interaction: The Discord interaction
    """
    import config

    try:
        available_colors = getattr(config, 'AVAILABLE_ROLE_COLORS', {})
        points_per_day = getattr(config, 'ROLE_COLOR_POINTS_PER_DAY', 1)

        if not available_colors:
            await interaction.response.send_message(
                "No colors are currently available.",
                ephemeral=True
            )
            return

        # Build color list message
        message = f"**Available Colors** (Cost: {points_per_day} point(s) per day)\n\n"

        # Sort colors alphabetically
        sorted_colors = sorted(available_colors.items())

        for color_name, color_hex in sorted_colors:
            message += f"• **{color_name}** - `{color_hex}`\n"

        message += f"\nUse `/color-set <color>` to set your color."

        await interaction.response.send_message(message, ephemeral=True)

    except Exception as e:
        logger.error(f"Error in /color-list command: {str(e)}", exc_info=True)
        await interaction.response.send_message(
            "An error occurred while listing colors. Please try again later.",
            ephemeral=True
        )


@bot.tree.command(name="color-status", description="Check your current color status")
async def color_status_slash(interaction: discord.Interaction):
    """
    Slash command to check current color status.

    Args:
        interaction: The Discord interaction
    """
    try:
        # Validate guild context
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)

        # Get user's color info
        color_info = database.get_user_role_color(user_id, guild_id)
        current_points = database.get_user_points(user_id, guild_id)

        if not color_info:
            await interaction.response.send_message(
                f"You don't have an active color role.\n"
                f"Your current points: {current_points}\n\n"
                f"Use `/color-list` to see available colors and `/color-set <color>` to set one.",
                ephemeral=True
            )
            return

        # Calculate days remaining based on points
        points_per_day = color_info['points_per_day']
        days_remaining = current_points // points_per_day if points_per_day > 0 else 0

        # Parse started_at date
        started_at = color_info['started_at']
        if isinstance(started_at, str):
            try:
                started_dt = datetime.fromisoformat(started_at)
                started_str = started_dt.strftime("%B %d, %Y")
            except Exception:
                started_str = started_at
        else:
            started_str = str(started_at)

        await interaction.response.send_message(
            f"**Your Color Status**\n\n"
            f"Current color: **{color_info['color_name']}** (`{color_info['color_hex']}`)\n"
            f"Daily cost: {points_per_day} point(s)\n"
            f"Your points: {current_points}\n"
            f"Days remaining: ~{days_remaining}\n"
            f"Active since: {started_str}\n\n"
            f"Use `/color-remove` to remove your color.",
            ephemeral=True
        )

    except Exception as e:
        logger.error(f"Error in /color-status command: {str(e)}", exc_info=True)
        await interaction.response.send_message(
            "An error occurred while checking your status. Please try again later.",
            ephemeral=True
        )


def _format_discord_timestamp(when: datetime, style: str = "R") -> str:
    """
    Render an aware datetime as a Discord timestamp markup string.

    Discord renders these in each viewer's own timezone, so no local
    formatting is needed. Style "R" is relative ("in 58 minutes"), "F" is a
    full date and time.
    """
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return f"<t:{int(when.timestamp())}:{style}>"


@bot.tree.command(name="fred", description="Talk to Fred for an hour")
@app_commands.checks.cooldown(1, 30.0, key=lambda i: (i.guild_id, i.user.id))
async def fred_slash(interaction: discord.Interaction):
    """
    Slash command to buy an hour of Fred (the Hermes agent, nick of frenbot).

    Using it while access is already active stacks the duration and charges
    again. All responses are ephemeral.

    Args:
        interaction: The Discord interaction
    """
    try:
        # Validate guild context
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True
            )
            return

        guild_id = str(interaction.guild.id)
        user_id = str(interaction.user.id)
        user_name = interaction.user.name

        cost = getattr(config, 'FRENBOT_ACCESS_COST', 10)
        hours = getattr(config, 'FRENBOT_ACCESS_DURATION_HOURS', 1)
        role_name = getattr(config, 'FRENBOT_ACCESS_ROLE_NAME', 'fred-access')
        max_hours = getattr(config, 'FRENBOT_ACCESS_MAX_HOURS', 24)

        member = interaction.user
        if not isinstance(member, discord.Member):
            member = interaction.guild.get_member(interaction.user.id)

        if not member:
            await interaction.response.send_message(
                "Could not find you in this server.",
                ephemeral=True
            )
            return

        # The access role is created by an admin, not by the bot - it gates
        # access to another bot, so silently creating it would be worse than
        # refusing to grant.
        role = discord.utils.get(interaction.guild.roles, name=role_name)
        if not role:
            await interaction.response.send_message(
                f"The `{role_name}` role does not exist in this server yet. "
                f"An admin needs to create it before Fred access can be granted.",
                ephemeral=True
            )
            return

        # Check we can actually grant the role *before* charging anyone.
        bot_member = interaction.guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            await interaction.response.send_message(
                "I do not have the Manage Roles permission, so I cannot grant Fred access. "
                "Please ask an admin to fix my permissions.",
                ephemeral=True
            )
            return

        if role.position >= bot_member.top_role.position:
            await interaction.response.send_message(
                f"The `{role_name}` role is above my highest role, so I cannot assign it. "
                f"Please ask an admin to move it below my role.",
                ephemeral=True
            )
            return

        now = datetime.now(timezone.utc)
        current_expiry = database.get_frenbot_access_expiry(user_id, guild_id)
        has_active_access = bool(current_expiry and current_expiry > now)

        # Stacking cap - keeps someone with a large balance from buying days of
        # access in one burst.
        if max_hours > 0 and has_active_access:
            remaining = current_expiry - now
            if remaining + timedelta(hours=hours) > timedelta(hours=max_hours):
                await interaction.response.send_message(
                    f"You already have close to the maximum {max_hours} hour(s) of Fred access banked. "
                    f"Your access expires {_format_discord_timestamp(current_expiry)} - "
                    f"try again once it has run down.",
                    ephemeral=True
                )
                return

        # Friendly balance check. The authoritative check is the atomic
        # deduction below.
        current_points = database.get_user_points(user_id, guild_id)
        if current_points < cost:
            await interaction.response.send_message(
                f"You need {cost} points to talk to Fred (you have {current_points}).",
                ephemeral=True
            )
            return

        # Role assignment can be slow enough to blow the 3s interaction window.
        await interaction.response.defer(ephemeral=True)

        # Atomic charge: this is what prevents concurrent redemptions from
        # overdrafting the balance.
        if not database.deduct_user_points(user_id, guild_id, cost):
            remaining_points = database.get_user_points(user_id, guild_id)
            await interaction.followup.send(
                f"Failed to deduct points. You have {remaining_points} points.",
                ephemeral=True
            )
            return

        grant = database.record_frenbot_access_grant(
            author_id=user_id,
            author_name=user_name,
            guild_id=guild_id,
            points_spent=cost,
            hours=hours
        )

        if not grant:
            logger.error(
                f"Charged {cost} points to {user_name} ({user_id}) in guild {guild_id} "
                f"but failed to record the Fred access grant"
            )
            await interaction.followup.send(
                "Something went wrong recording your access and your points have already been charged. "
                "Please contact an admin.",
                ephemeral=True
            )
            return

        expires_at = grant['expires_at']

        try:
            await member.add_roles(role, reason=f"Fred access via /fred ({cost} points)")
        except (discord.Forbidden, discord.HTTPException) as e:
            # The grant row stands, so the expiry sweep will still tidy up.
            logger.error(
                f"Charged {cost} points to {user_name} ({user_id}) but could not assign "
                f"the {role_name} role: {str(e)}"
            )
            await interaction.followup.send(
                f"Your points were charged but I could not assign the `{role_name}` role. "
                f"Please contact an admin.",
                ephemeral=True
            )
            return

        remaining_points = database.get_user_points(user_id, guild_id)
        verb = "Extended" if grant['stacked'] else "Granted"

        await interaction.followup.send(
            f"{verb}! Fred access expires {_format_discord_timestamp(expires_at)} "
            f"({_format_discord_timestamp(expires_at, 'F')}).\n"
            f"Cost: {cost} point(s)\n"
            f"Remaining points: {remaining_points}",
            ephemeral=True
        )

        logger.info(
            f"User {user_name} ({user_id}) granted Fred access in guild {guild_id}: "
            f"{cost} points, +{hours}h, expires {expires_at.isoformat()} (stacked={grant['stacked']})"
        )

    except Exception as e:
        logger.error(f"Error in /fred command: {str(e)}", exc_info=True)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "An error occurred while granting Fred access. Please try again later.",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "An error occurred while granting Fred access. Please try again later.",
                    ephemeral=True
                )
        except Exception:
            pass


# ============================================================================
# Anti-spam (guild-wide, no decoy channel)
#
# Configure with HONEYPOT_ENABLED / HONEYPOT_DRY_RUN in .env.
# See honeypot_handler.py.
# ============================================================================

@bot.tree.command(
    name="honeypot-status",
    description="Show anti-spam configuration (admin only)"
)
@app_commands.checks.has_permissions(administrator=True)
async def honeypot_status(interaction: discord.Interaction):
    """Report the anti-spam current configuration."""
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        rules = load_honeypot_rules()

        if not rules.enabled:
            state = "**disabled** (`HONEYPOT_ENABLED` not set)"
        elif rules.dry_run:
            state = "**dry run** (observing and logging, punishing nothing)"
        else:
            state = "**LIVE** (punishing)"

        embed = discord.Embed(title="Anti-spam status", color=discord.Color.dark_teal())
        embed.add_field(name="State", value=state, inline=False)
        embed.add_field(
            name="Scope",
            value="every channel (no decoy channel required)",
            inline=False,
        )
        embed.add_field(
            name="Who is immune (no action at all)",
            value=(
                f"{len(rules.trusted_role_ids)} trusted role(s)\n"
                f"any lifetime points history"
            ),
            inline=False,
        )
        embed.add_field(
            name="Triggers",
            value=(
                f"posting in {BLAST_CHANNELS}+ channels within "
                f"{BLAST_WINDOW_SECONDS}s\n"
                f"identical text in {DUPLICATE_CHANNELS}+ channels "
                f"within {DUPLICATE_WINDOW_MINUTES}min"
            ),
            inline=False,
        )
        embed.add_field(
            name="Response",
            value=(
                f"any trigger → delete the blast + {rules.timeout_minutes}m timeout\n"
                f"ping the owner in the log channel\n"
                f"**never auto-bans** — ban by hand if needed"
            ),
            inline=False,
        )
        if rules.log_channel_id:
            embed.add_field(name="Log channel", value=f"<#{rules.log_channel_id}>", inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as e:
        logger.error(f"Error in /honeypot-status: {str(e)}", exc_info=True)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "An error occurred. Check the bot logs.", ephemeral=True
            )


@bot.tree.command(
    name="honeypot-hits",
    description="Show recent anti-spam hits (admin only)"
)
@app_commands.describe(limit="How many recent hits to show (1-50, default 10)")
@app_commands.checks.has_permissions(administrator=True)
async def honeypot_hits(interaction: discord.Interaction, limit: int = 10):
    """Show the anti-spam recent hits."""
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        limit = max(1, min(int(limit), 50))
        hits = database.get_recent_honeypot_hits(str(interaction.guild.id), limit=limit)
        if not hits:
            await interaction.followup.send("No anti-spam hits recorded.", ephemeral=True)
            return

        lines = []
        for hit in hits:
            when = (hit.get('created_at') or '')[:16].replace('T', ' ')
            lines.append(
                f"• `{when}` <@{hit['user_id']}> in <#{hit['channel_id']}> — "
                f"**{hit['action']}** (score {hit['score']})"
                + (" _(dry run)_" if not hit.get('enforced') else "")
                + f"\n  {hit.get('reasons') or ''}"
            )
        body = "\n".join(lines)
        if len(body) > 3800:
            body = body[:3800] + "\n… (truncated)"

        embed = discord.Embed(
            title=f"Recent anti-spam hits ({len(hits)})",
            description=body,
            color=discord.Color.dark_orange()
        )
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as e:
        logger.error(f"Error in /honeypot-hits: {str(e)}", exc_info=True)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "An error occurred. Check the bot logs.", ephemeral=True
            )


class LinkBoardView(discord.ui.View):
    """Hot / New / Top. Each press rewrites this message."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _show(self, interaction: discord.Interaction, sort: str) -> None:
        dump_id = config.links_dump_channel_id
        channel = interaction.channel
        if dump_id and str(getattr(channel, "id", "")) != str(dump_id):
            channel = interaction.client.get_channel(int(dump_id))
        if channel is None or not hasattr(channel, "history"):
            await interaction.response.send_message(
                "The links channel is not available.", ephemeral=True
            )
            return
        # A slash command has no message yet, so the first call must send one.
        # A button press edits that same message. A plain defer on the slash
        # command acknowledges it and then the edit finds nothing to edit.
        first = interaction.type is discord.InteractionType.application_command
        if first:
            await interaction.response.defer(thinking=True)
        else:
            await interaction.response.defer()
        from link_votes import collect_rows, order_rows, render_board
        me = interaction.client.user
        rows = await collect_rows(channel, me.id if me else 0)
        text = render_board(order_rows(rows, sort), sort)
        if first:
            await interaction.followup.send(content=text, view=self)
        else:
            await interaction.edit_original_response(content=text, view=self)

    @discord.ui.button(label="Hot", style=discord.ButtonStyle.primary, custom_id="links:hot")
    async def hot(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._show(interaction, "hot")

    @discord.ui.button(label="New", style=discord.ButtonStyle.secondary, custom_id="links:new")
    async def new(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._show(interaction, "new")

    @discord.ui.button(label="Top", style=discord.ButtonStyle.secondary, custom_id="links:top")
    async def top(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._show(interaction, "top")


@bot.tree.command(name="links", description="Show links from the links channel, sorted")
@app_commands.describe(sort="hot, new, or top")
@app_commands.choices(sort=[
    app_commands.Choice(name="Hot", value="hot"),
    app_commands.Choice(name="New", value="new"),
    app_commands.Choice(name="Top", value="top"),
])
async def links_board(interaction: discord.Interaction, sort: str = "hot"):
    """Post the links board. The buttons rewrite this same message."""
    if sort not in ("hot", "new", "top"):
        sort = "hot"
    view = LinkBoardView()
    await view._show(interaction, sort)


try:
    logger.info("Starting bot...")
    import config # Assuming config.py is in the same directory or accessible

    # Validate configuration using the imported function
    validate_config(config)

    lock_path = os.getenv("BOT_INSTANCE_LOCK_PATH", "/tmp/techfren-discord-bot.lock")
    if not acquire_single_instance_lock(lock_path):
        logger.critical(
            "Another techfren Discord bot process is already running "
            f"(lock held at {lock_path}). Exiting to avoid duplicate Discord events."
        )
        raise SystemExit(1)

    # Log startup (but mask the actual token)
    token_preview = config.token[:5] + "..." + config.token[-5:] if len(config.token) > 10 else "***masked***"
    logger.info(f"Bot token loaded: {token_preview}")
    logger.info("Connecting to Discord...")

    # Run the bot
    bot.run(config.token)
except ImportError:
    logger.critical("Config file not found or token not defined", exc_info=True)
    logger.error("Please create a config.py file with your Discord bot token.")
    logger.error("Example: token = 'YOUR_DISCORD_BOT_TOKEN'")
except discord.LoginFailure:
    logger.critical("Invalid Discord token. Please check your token in config.py", exc_info=True)
except Exception as e:
    logger.critical(f"Unexpected error during bot startup: {e}", exc_info=True)
