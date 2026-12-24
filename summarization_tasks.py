import asyncio
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import discord
from discord.ext import tasks
import database
from logging_config import logger
from llm_handler import call_llm_for_summary, analyze_messages_for_points
from message_utils import split_long_message
import config # Assuming config.py is accessible
import highlights

# This variable will be set by the main bot script
discord_client = None

def set_discord_client(client_instance):
    """Sets the discord client instance for use in this module."""
    global discord_client
    discord_client = client_instance

def _format_daily_summary_message(msg, channel_data):
    """Normalize a stored message for the daily summary/points LLM calls."""
    return {
        'id': msg.get('id', ''),
        'author_id': msg.get('author_id', ''),
        'author_name': msg['author_name'],
        'content': msg['content'],
        'created_at': msg['created_at'],
        'is_bot': msg.get('is_bot', False),
        'is_command': False,
        'guild_id': channel_data['guild_id'],
        'channel_id': channel_data['channel_id'],
        'channel_name': channel_data['channel_name'],
        'scraped_url': msg.get('scraped_url'),
        'scraped_content_summary': msg.get('scraped_content_summary'),
        'scraped_content_key_points': msg.get('scraped_content_key_points'),
        'image_descriptions': msg.get('image_descriptions')
    }

def _is_human_summary_message(msg):
    """Return True for messages that should be summarized in automated digests."""
    return not msg.get('is_command', False) and not msg.get('is_bot', False)

def _summary_text_looks_truncated(summary_text):
    """Return True when the model cut off mid-markup or mid-bullet."""
    text = summary_text.strip()
    if not text:
        return False
    if text.count("**") % 2 == 1:
        return True
    last = text.splitlines()[-1].rstrip()
    if last.count("[") > last.count("]") or last.count("(") > last.count(")"):
        return True
    bullet = last.lstrip()
    if (
        bullet.startswith("•") or bullet.startswith("- ") or bullet.startswith("* ")
    ) and not re.search(r"(\)|`|\.|!|\?|<t:\d+(?::[tTdDfFR])?>)$", bullet):
        # A bullet may legitimately end with a Discord timestamp such as
        # <t:1795666890:t> (Links section, 2026-11-23..26 digests were all
        # dropped for this). A half-written "<t:179" still counts as cut off.
        return True
    return False


def _is_summary_generation_failure(summary_text):
    """Return True when the LLM helper returned a user-facing failure message."""
    if not isinstance(summary_text, str):
        return True

    normalized = summary_text.strip().lower()
    if normalized in {
        "sorry, the summary request timed out. please try again later.",
        "sorry, i encountered an error while generating the summary. please try again later.",
    }:
        return True

    # Cut-off Highlights stubs still have a header and often one Discord link
    # (2026-10-19 15:00: 257 chars ending mid-bold on the second bullet).
    # Check truncation before those markers can short-circuit as valid.
    if _summary_text_looks_truncated(summary_text):
        return True

    # Guard against junk LLM responses (e.g. a stray "User Safety: safe" one-liner
    # from the router) being stored and posted as if they were real digests.
    # A valid summary always contains at least one Discord message link or a
    # Highlights/Links section header (## in raw LLM output, ** after Discord
    # formatting), or is a long-form digest.
    if "discord.com/channels/" in summary_text:
        return False
    if re.search(r"(?:^|\n)#{1,3}\s*(?:🔥|💡|Highlights|Links)", summary_text, re.IGNORECASE):
        return False
    if re.search(r"\*\*(?:🔥|💡|Highlights|Links)", summary_text, re.IGNORECASE):
        return False
    # Reject long texts (>=800 chars) that have no summary structure (no headers,
    # no Discord message links) and look like a raw transcript echo (contain
    # [HH:MM:SS] timestamp patterns rather than structured summary bullets).
    if len(summary_text.strip()) >= 800 and re.search(r"\[\d{2}:\d{2}:\d{2}\]", summary_text):
        return True
    return len(summary_text.strip()) < 800

def _member_has_daily_charge_exempt_role(member: discord.Member) -> bool:
    """Return True if a member's current roles exempt them from daily color charges."""
    keywords = getattr(config, 'ROLE_COLOR_DAILY_CHARGE_EXEMPT_ROLE_KEYWORDS', ())
    if not keywords:
        return False

    for role in getattr(member, 'roles', []):
        role_name = getattr(role, 'name', '').lower()
        if any(keyword in role_name for keyword in keywords):
            return True
    return False

async def _get_guild_member(guild, author_id):
    """Get a guild member from cache or fetch it from Discord."""
    try:
        member = guild.get_member(int(author_id))
        if member:
            return member
        return await guild.fetch_member(int(author_id))
    except Exception:
        return None

async def run_daily_summarization_once(now: datetime | None = None, announce: bool = False):
    """Run the daily channel summarization logic a single time.

    This is used both by the scheduled daily task and by one-off scripts/tests.
    With `announce`, #general also gets one line pointing at the new digest.
    """
    if not discord_client:
        logger.error("Discord client not set in summarization_tasks. Aborting daily summarization.")
        return

    try:
        logger.info("Starting daily automated channel summarization")

        # Get the current time and 24 hours ago (in UTC)
        if now is None:
            now = datetime.now(timezone.utc)
        yesterday = now - timedelta(hours=24)

        # Get active channels from the past 24 hours
        all_active_channels = database.get_active_channels(hours=24)

        if not all_active_channels:
            logger.info("No active channels found in the past 24 hours. Skipping summarization.")
            return

        # These are the per-channel summary targets. The general-channel summary
        # is handled specially below and uses all_active_channels so it can act as
        # a server-wide digest even when per-channel summaries are allowlisted.
        active_channels = list(all_active_channels)

        # If specific channels are configured, filter to just those
        summary_channel_ids = getattr(config, 'summary_channel_ids', None)
        if summary_channel_ids:
            summary_channel_ids_set = {str(cid) for cid in summary_channel_ids}
            active_channels = [
                ch for ch in active_channels
                if str(ch.get('channel_id')) in summary_channel_ids_set
            ]

            if not active_channels:
                logger.info("No configured summary channels had activity in the past 24 hours. Will still attempt the all-channel general summary.")

        logger.info(f"Found {len(active_channels)} active channels to summarize")

        # Get messages for each channel
        messages_by_channel = database.get_messages_for_time_range(yesterday, now)

        # Track successful summaries for reporting
        successful_summaries = 0
        total_messages_processed = 0

        # Collect all messages across all channels for point analysis
        all_messages_for_points = []

        # First pass: collect all messages for point analysis
        for channel_data in all_active_channels:
            channel_id = channel_data['channel_id']

            if channel_id not in messages_by_channel:
                logger.warning(f"No messages found for channel {channel_data['channel_name']} ({channel_id}) despite being marked as active")
                continue

            channel_messages = messages_by_channel[channel_id]['messages']

            if not channel_messages:
                continue

            for msg in channel_messages:
                if _is_human_summary_message(msg):
                    formatted_msg = _format_daily_summary_message(msg, channel_data)
                    all_messages_for_points.append(formatted_msg)

        # Award points based on contributions from the past 24 hours BEFORE posting summaries
        # Define max points per day (configurable)
        max_points_per_day = 50
        point_awards_result = None
        if all_messages_for_points:
            try:
                guild_ids = set(msg.get('guild_id') for msg in all_messages_for_points if msg.get('guild_id'))
                if not guild_ids:
                    logger.warning("No valid guild_id found in messages. Skipping point awards.")
                else:
                    if len(guild_ids) > 1:
                        logger.warning(f"Messages from multiple guilds detected: {guild_ids}. Point awards should be processed per-guild. Using first guild for now.")
                    guild_id = next(iter(guild_ids))
                    existing_awards = database.get_daily_point_awards(guild_id, yesterday)
                    if existing_awards:
                        # Second daily digest (08:00 PT) shares the calendar date
                        # with midnight UTC. Do not re-run the points LLM or post
                        # a board that is not the ledger (2026-10-16 / 2026-10-19).
                        logger.warning(f"Points already awarded for {yesterday.strftime('%Y-%m-%d')} in guild {guild_id}. Skipping duplicate processing.")
                    else:
                        analyzed_author_ids = set(msg.get('author_id') for msg in all_messages_for_points if msg.get('author_id'))
                        engagement_metrics = {}
                        for metrics_guild_id in guild_ids:
                            guild_metrics = database.get_user_engagement_metrics(metrics_guild_id, yesterday, now)
                            for author_id, metrics in guild_metrics.items():
                                if author_id in analyzed_author_ids:
                                    engagement_metrics[author_id] = metrics

                        logger.info(f"Analyzing {len(all_messages_for_points)} messages for point awards with engagement metrics for {len(engagement_metrics)} users (filtered from {len(analyzed_author_ids)} authors)")
                        point_awards_result = await analyze_messages_for_points(
                            all_messages_for_points,
                            max_points=max_points_per_day,
                            engagement_metrics=engagement_metrics
                        )

                        if point_awards_result and point_awards_result.get('awards'):
                            for award in point_awards_result['awards']:
                                author_id = award.get('author_id')
                                author_name = award.get('author_name')
                                points = award.get('points', 0)
                                reason = award.get('reason', 'Contribution to the community')

                                success = database.award_points_to_user(author_id, author_name, guild_id, points)

                                if success:
                                    database.store_daily_point_award(
                                        author_id=author_id,
                                        author_name=author_name,
                                        guild_id=guild_id,
                                        date=yesterday,
                                        points=points,
                                        reason=reason
                                    )
                                    logger.info(f"Awarded {points} points to {author_name} for: {reason}")

                            logger.info(f"Point awarding complete. Awarded to {len(point_awards_result['awards'])} users.")
                        else:
                            logger.info("No points were awarded today.")
            except Exception as e:
                logger.error(f"Error awarding points: {str(e)}", exc_info=True)

        # Now process each channel and post summaries (with point awards appended to general channel)
        general_channel_id = getattr(config, 'general_channel_id', None)
        general_channel_data = None
        general_guild_id = None
        general_guild_name = None

        if general_channel_id:
            general_channel_data = next(
                (ch for ch in all_active_channels if str(ch['channel_id']) == str(general_channel_id)),
                None
            )
            if general_channel_data:
                general_guild_id = str(general_channel_data.get('guild_id')) if general_channel_data.get('guild_id') else None
                general_guild_name = general_channel_data.get('guild_name')

        # If GENERAL_CHANNEL_ID is not configured, try to find a channel named "general"
        if not general_channel_id and all_active_channels:
            for channel_data in all_active_channels:
                if channel_data['channel_name'].lower() == 'general':
                    general_channel_id = channel_data['channel_id']
                    general_channel_data = channel_data
                    general_guild_id = str(channel_data.get('guild_id')) if channel_data.get('guild_id') else None
                    general_guild_name = channel_data.get('guild_name')
                    logger.info(f"GENERAL_CHANNEL_ID not configured. Auto-detected general channel: {general_channel_id}")
                    break

        has_human_summary_messages = any(
            channel_data['channel_id'] in messages_by_channel and any(
                _is_human_summary_message(msg)
                for msg in messages_by_channel[channel_data['channel_id']]['messages']
            )
            for channel_data in all_active_channels
        )

        # If still not found, use the first active channel
        if not general_channel_id and all_active_channels and (point_awards_result or has_human_summary_messages):
            general_channel_data = all_active_channels[0]
            general_channel_id = general_channel_data['channel_id']
            general_guild_id = str(general_channel_data.get('guild_id')) if general_channel_data.get('guild_id') else None
            general_guild_name = general_channel_data.get('guild_name')
            logger.info(f"GENERAL_CHANNEL_ID not configured. Using first active channel for daily digest/point awards: {general_channel_id}")

        if general_channel_id and not general_guild_id:
            try:
                general_discord_channel = discord_client.get_channel(int(general_channel_id))
            except (TypeError, ValueError):
                general_discord_channel = None

            general_discord_guild = getattr(general_discord_channel, 'guild', None) if general_discord_channel else None
            if general_discord_guild and getattr(general_discord_guild, 'id', None):
                general_guild_id = str(general_discord_guild.id)
                general_guild_name = getattr(general_discord_guild, 'name', None)
                if not general_channel_data:
                    general_channel_data = {
                        'channel_id': str(general_channel_id),
                        'channel_name': getattr(general_discord_channel, 'name', 'general'),
                        'guild_id': general_guild_id,
                        'guild_name': general_guild_name,
                        'message_count': 0
                    }

        # Build a server-wide message list for the summary posted in #general.
        # This intentionally uses all active channels in the target guild (not
        # SUMMARY_CHANNEL_IDS), so #general serves as a same-server daily digest
        # without mixing content across guilds.
        all_channel_summary_messages = []
        all_channel_summary_channels = []
        all_channel_names = []
        if general_channel_id and general_guild_id:
            # The digest is read by everyone and mirrored to the website, so it
            # must not quote staff or members-only channels.
            public_ids = None
            if highlights.enabled():
                public_ids = await highlights.public_channel_ids(
                    ch['channel_id'] for ch in all_active_channels
                )
            for channel_data in all_active_channels:
                if str(channel_data.get('guild_id')) != str(general_guild_id):
                    continue

                channel_id = channel_data['channel_id']
                if public_ids is not None and str(channel_id) not in public_ids:
                    continue
                if channel_id not in messages_by_channel:
                    continue

                channel_messages = messages_by_channel[channel_id]['messages']
                channel_formatted_messages = []
                for msg in channel_messages:
                    if _is_human_summary_message(msg):
                        channel_formatted_messages.append(_format_daily_summary_message(msg, channel_data))

                if channel_formatted_messages:
                    all_channel_summary_messages.extend(channel_formatted_messages)
                    all_channel_summary_channels.append(channel_data)
                    all_channel_names.append(channel_data['channel_name'])
        elif general_channel_id:
            logger.warning(
                f"Could not determine guild for general channel {general_channel_id}; "
                "skipping all-channel general digest to avoid cross-guild content leakage."
            )

        # Ensure the general channel gets a digest even if SUMMARY_CHANNEL_IDS does
        # not include it or if it had no messages of its own in the past 24 hours.
        if general_channel_id and all_channel_summary_messages:
            has_general_target = any(str(ch['channel_id']) == str(general_channel_id) for ch in active_channels)
            if not has_general_target:
                active_channels.append({
                    'channel_id': str(general_channel_id),
                    'channel_name': general_channel_data['channel_name'] if general_channel_data else 'general',
                    'guild_id': general_guild_id,
                    'guild_name': general_guild_name,
                    'message_count': 0
                })

        for channel_data in active_channels:
            channel_id = channel_data['channel_id']
            channel_name = channel_data['channel_name']

            guild_id = channel_data['guild_id']
            guild_name = channel_data['guild_name']

            is_general_summary = general_channel_id and str(channel_id) == str(general_channel_id)

            if channel_id not in messages_by_channel and not (is_general_summary and all_channel_summary_messages):
                continue

            if is_general_summary and all_channel_summary_messages:
                formatted_messages = all_channel_summary_messages
                summary_llm_channel_name = 'all active channels'
                metadata_scope = 'all_active_channels'
                logger.info(
                    f"Generating general digest from {len(formatted_messages)} messages across "
                    f"{len(all_channel_names)} channel(s): {', '.join(all_channel_names)}"
                )
            else:
                if channel_id not in messages_by_channel:
                    continue

                channel_messages = messages_by_channel[channel_id]['messages']

                if not channel_messages:
                    continue

                formatted_messages = []
                for msg in channel_messages:
                    if not msg.get('is_command', False):
                        formatted_messages.append(_format_daily_summary_message(msg, channel_data))

                summary_llm_channel_name = channel_name
                metadata_scope = 'single_channel'

            if not formatted_messages:
                logger.info(f"No non-command messages found for channel {channel_name}. Skipping summarization.")
                continue

            active_users = list(set(msg['author_name'] for msg in formatted_messages))

            try:
                summary_text = await call_llm_for_summary(formatted_messages, summary_llm_channel_name, yesterday)
                if _is_summary_generation_failure(summary_text):
                    logger.error(f"Skipping stored/posted daily summary for {channel_name} because summary generation failed.")
                    continue

                metadata = {
                    'start_time': yesterday.isoformat(),
                    'end_time': now.isoformat(),
                    'summary_type': 'automated_daily',
                    'summary_scope': metadata_scope
                }
                if metadata_scope == 'all_active_channels':
                    metadata['included_channel_ids'] = [ch['channel_id'] for ch in all_channel_summary_channels]
                    metadata['included_channel_names'] = all_channel_names
                    metadata['included_guild_id'] = general_guild_id
                success = database.store_channel_summary(
                    channel_id=channel_id,
                    channel_name=channel_name,
                    date=yesterday,
                    summary_text=summary_text,
                    message_count=len(formatted_messages),
                    active_users=active_users,
                    guild_id=guild_id,
                    guild_name=guild_name,
                    metadata=metadata
                )
                if success:
                    successful_summaries += 1
                    total_messages_processed += len(formatted_messages)
                    logger.info(f"Successfully generated and stored summary for channel {channel_name}")

                    # If this is the general channel, append point awards to the summary
                    append_points = None
                    if general_channel_id and str(channel_id) == str(general_channel_id) and point_awards_result:
                        append_points = (point_awards_result, max_points_per_day)

                    if is_general_summary and metadata_scope == 'all_active_channels' and await highlights.publish_digest(
                        yesterday.strftime('%Y-%m-%d'),
                        summary_text,
                        format_point_awards(*append_points) if append_points else None,
                    ):
                        if announce:
                            await highlights.announce_digest(discord_client.get_channel(int(channel_id)))
                    else:
                        # #highlights is off or unreachable: post in the channel itself.
                        await post_summary_to_reports_channel(channel_id, channel_name, yesterday, summary_text, append_points)
            except Exception as e:
                logger.error(f"Error generating summary for channel {channel_name}: {str(e)}", exc_info=True)

        if successful_summaries > 0:
            try:
                cutoff_time = now - timedelta(hours=24)
                deleted_count = database.delete_messages_older_than(cutoff_time)
                logger.info(f"Deleted {deleted_count} messages older than {cutoff_time}")
            except Exception as e:
                logger.error(f"Error deleting old messages: {str(e)}", exc_info=True)

        logger.info(f"Daily summarization complete. Generated {successful_summaries} summaries covering {total_messages_processed} messages.")
    except Exception as e:
        logger.error(f"Error in daily channel summarization task: {str(e)}", exc_info=True)


PACIFIC = ZoneInfo("America/Los_Angeles")


def daily_summary_run_times():
    """Midnight UTC plus 08:00 America/Los_Angeles. Overlapping 24h windows are intended."""
    hour = int(getattr(config, "summary_hour", 0))
    minute = int(getattr(config, "summary_minute", 0))
    return [
        time(hour, minute, tzinfo=timezone.utc),
        time(8, 0, tzinfo=PACIFIC),
    ]


@tasks.loop(time=time(int(getattr(config, "summary_hour", 0)), int(getattr(config, "summary_minute", 0)), tzinfo=timezone.utc))
async def daily_channel_summarization():
    """Midnight UTC digest. Points + prune live here."""
    await run_daily_summarization_once()


@tasks.loop(time=time(8, 0, tzinfo=PACIFIC))
async def morning_channel_summarization():
    """08:00 America/Los_Angeles digest. Same 24h lookback; overlap is intended."""
    await run_daily_summarization_once(announce=True)

def format_point_awards(point_awards_result, max_points):
    """The day's point awards, as the message that follows a digest."""
    awards = point_awards_result.get('awards', [])
    summary = point_awards_result.get('summary', 'Daily point awards based on community contributions.')
    total_awarded = sum(award.get('points', 0) for award in awards)
    text = (
        f"\n\n---\n\n**🏆 Daily Community Points**\n\n{summary}\n\n"
        f"**Point Awards ({total_awarded}/{max_points} points distributed):**\n\n"
    )
    for award in awards:
        author_name = award.get('author_name', 'Unknown')
        points = award.get('points', 0)
        reason = award.get('reason', 'Contribution to the community')
        text += f"• **{author_name}**: +{points} points - {reason}\n"
    return text


async def post_summary_to_reports_channel(channel_id, channel_name, date, summary_text, point_awards_data=None):
    """
    Post a summary into a thread in the channel that was summarized.
    Creates a master message and then posts the summary inside a thread.

    Args:
        channel_id: The channel to post in
        channel_name: The name of the channel
        date: The date of the summary
        summary_text: The summary content
        point_awards_data: Optional tuple of (point_awards_result, max_points) to append to the thread
    """
    if not discord_client:
        logger.error("Discord client not set in summarization_tasks. Cannot post summary to channel.")
        return

    try:
        target_channel = discord_client.get_channel(int(channel_id))
        if not target_channel:
            logger.warning(f"Channel with ID {channel_id} not found; cannot post summary for {channel_name}")
            return

        # Format the date for the master message
        date_str = date.strftime("%B %d, %Y") if date else "Recent Activity"

        # Create a master message
        master_message_content = f"📊 **Daily Summary for {date_str}**"
        master_message = await target_channel.send(
            master_message_content,
            allowed_mentions=discord.AllowedMentions.none(),
            suppress_embeds=True
        )
        logger.info(f"Created master message {master_message.id} for daily summary in {channel_name}")

        # Create a thread from the master message
        thread_name = f"Daily Summary - {date_str}"
        try:
            thread = await master_message.create_thread(
                name=thread_name,
                auto_archive_duration=1440  # 24 hours
            )
            logger.info(f"Created thread {thread.id} for daily summary in {channel_name}")

            # Post the summary parts inside the thread
            summary_parts = await split_long_message(summary_text)
            for part in summary_parts:
                await thread.send(part, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

            # If point awards data is provided, append it to the thread
            if point_awards_data:
                points_parts = await split_long_message(format_point_awards(*point_awards_data))
                for part in points_parts:
                    await thread.send(part, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

                logger.info(f"Posted point awards to thread {thread.id} in channel {channel_name}")

            logger.info(f"Posted summary for channel {channel_name} in thread {thread.id}")
        except discord.errors.HTTPException as e:
            logger.error(f"Failed to create thread for summary in {channel_name}: {str(e)}", exc_info=True)
            # Fallback: post summary parts directly in the channel
            logger.info(f"Falling back to posting summary directly in channel {channel_name}")
            summary_parts = await split_long_message(summary_text)
            for part in summary_parts:
                await target_channel.send(part, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

            # If point awards data is provided, append it to the channel
            if point_awards_data:
                points_parts = await split_long_message(format_point_awards(*point_awards_data))
                for part in points_parts:
                    await target_channel.send(part, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

                logger.info(f"Posted point awards to channel {channel_name}")
    except Exception as e:
        logger.error(f"Error posting summary to channel {channel_name}: {str(e)}", exc_info=True)

async def post_daily_summary_with_points(date, point_awards_result, max_points=50):
    """
    Post the daily point awards summary to the general channel (or configured channel).

    Args:
        date: The date for the summary
        point_awards_result: Dictionary containing awards and summary
        max_points: Maximum points available per day (default: 50)
    """
    if not discord_client:
        logger.error("Discord client not set in summarization_tasks. Cannot post point summary.")
        return

    try:
        # Get the general channel ID from config
        general_channel_id = getattr(config, 'general_channel_id', None)
        if not general_channel_id:
            logger.warning("GENERAL_CHANNEL_ID not configured. Skipping point summary post.")
            return

        general_channel = discord_client.get_channel(int(general_channel_id))
        if not general_channel:
            logger.warning(f"General channel with ID {general_channel_id} not found; cannot post point summary")
            return

        # Format the date
        date_str = date.strftime("%B %d, %Y") if date else "Recent Activity"

        # Build the message
        awards = point_awards_result.get('awards', [])
        summary_text = point_awards_result.get('summary', 'Daily point awards based on community contributions.')

        total_awarded = sum(award.get('points', 0) for award in awards)

        message = f"**Daily Community Points - {date_str}**\n\n{summary_text}\n\n**Point Awards ({total_awarded}/{max_points} points distributed):**\n\n"

        for award in awards:
            author_name = award.get('author_name', 'Unknown')
            points = award.get('points', 0)
            reason = award.get('reason', 'Contribution to the community')
            message += f"• **{author_name}**: +{points} points - {reason}\n"

        # Split and send if message is too long
        message_parts = await split_long_message(message)
        for part in message_parts:
            await general_channel.send(part, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)

        logger.info(f"Posted daily point summary to general channel")
    except Exception as e:
        logger.error(f"Error posting daily point summary: {str(e)}", exc_info=True)

@daily_channel_summarization.before_loop
async def before_daily_summarization():
    """Wait until the client is ready. discord.py fires at the loop time."""
    if not discord_client:
        logger.error("Discord client not set in summarization_tasks. Cannot start before_daily_summarization.")
        await asyncio.sleep(60)
        return
    try:
        scheduled = ", ".join(
            t.strftime("%H:%M %Z") if t.tzinfo else t.strftime("%H:%M")
            for t in daily_summary_run_times()
        )
        logger.info("Daily summarization scheduled for %s", scheduled)
        await discord_client.wait_until_ready()
    except Exception as e:
        logger.error(f"Error in before_daily_summarization: {str(e)}", exc_info=True)
        await asyncio.sleep(60)


@morning_channel_summarization.before_loop
async def before_morning_summarization():
    if not discord_client:
        logger.error("Discord client not set. Cannot start before_morning_summarization.")
        await asyncio.sleep(60)
        return
    logger.info("Morning summarization scheduled for 08:00 America/Los_Angeles")
    await discord_client.wait_until_ready()


# ==================== Daily Role Color Charging ====================

async def process_daily_role_color_charges():
    """
    Process daily point charges for users with active role colors.
    Removes colors from users who don't have enough points.
    """
    if not discord_client:
        logger.error("Discord client not set. Cannot process role color charges.")
        return

    try:
        logger.info("Starting daily role color charge processing")

        today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')

        # Get all guilds that have active role colors
        guild_ids = database.get_all_guilds_with_role_colors()

        if not guild_ids:
            logger.info("No active role colors to process")
            return

        total_charged = 0
        total_skipped = 0
        total_removed = 0

        for guild_id in guild_ids:
            # Get all active role colors for this guild
            active_colors = database.get_all_active_role_colors(guild_id)

            for color_record in active_colors:
                author_id = color_record['author_id']
                author_name = color_record['author_name']
                role_id = color_record['role_id']
                points_per_day = color_record['points_per_day']
                last_charged = color_record['last_charged_date']
                free_change_started_at = color_record.get('free_change_started_at')

                # Skip if already charged today
                if last_charged == today_str:
                    logger.debug(f"User {author_name} already charged today, skipping")
                    continue

                free_change_cooldown_days = getattr(config, 'ROLE_COLOR_FREE_CHANGE_COOLDOWN_DAYS', 7)
                is_free_period_active = False
                if free_change_started_at:
                    try:
                        free_start = datetime.fromisoformat(free_change_started_at)
                        if free_start.tzinfo is None:
                            free_start = free_start.replace(tzinfo=timezone.utc)
                        free_end = free_start + timedelta(days=max(1, free_change_cooldown_days))
                        if datetime.now(timezone.utc) < free_end:
                            is_free_period_active = True
                    except Exception:
                        pass

                if is_free_period_active:
                    database.update_role_color_last_charged(author_id, guild_id, today_str)
                    total_skipped += 1
                    cooldown_label = f"{free_change_cooldown_days} day(s)" if free_change_cooldown_days != 7 else "weekly"
                    logger.info(f"Skipped charge for {author_name} — free {cooldown_label} color change active")
                    continue

                try:
                    guild = discord_client.get_guild(int(guild_id))
                except (TypeError, ValueError):
                    guild = None
                    logger.warning(f"Invalid guild_id for role color charge record: {guild_id}")
                member = await _get_guild_member(guild, author_id) if guild else None
                if member and _member_has_daily_charge_exempt_role(member):
                    database.update_role_color_last_charged(author_id, guild_id, today_str)
                    total_skipped += 1
                    logger.info(f"Skipped charge for {author_name} — member has daily charge exempt role")
                    continue

                # Check if user has enough points
                current_points = database.get_user_points(author_id, guild_id)

                if current_points >= points_per_day:
                    # Deduct points
                    if database.deduct_user_points(author_id, guild_id, points_per_day):
                        # Update last charged date
                        database.update_role_color_last_charged(author_id, guild_id, today_str)
                        total_charged += 1
                        logger.info(f"Charged {points_per_day} points from {author_name} for color role")
                else:
                    # User doesn't have enough points - remove their color role
                    logger.info(f"User {author_name} has insufficient points ({current_points} < {points_per_day}). Removing color role.")

                    # Try to remove the role from the user (don't delete the shared role)
                    # Track whether we should delete the DB record
                    should_delete_db_record = False
                    role_removed_successfully = False

                    try:
                        guild = discord_client.get_guild(int(guild_id))
                        if guild:
                            role = guild.get_role(int(role_id))
                            member = guild.get_member(int(author_id))

                            if not member or not role:
                                # Member left server or role was manually deleted - cleanup orphaned record
                                should_delete_db_record = True
                                logger.info(f"Member or role no longer exists (member={member is not None}, role={role is not None}). Cleaning up orphaned DB record.")
                            elif role in member.roles:
                                await member.remove_roles(role, reason=f"User {author_name} ran out of points for color role")
                                logger.info(f"Removed role {role.name} from user {author_name}")
                                role_removed_successfully = True
                                should_delete_db_record = True
                            else:
                                # Role exists but user doesn't have it - cleanup DB record
                                should_delete_db_record = True
                                logger.info(f"User {author_name} doesn't have the color role. Cleaning up DB record.")
                        else:
                            # Guild doesn't exist - cleanup orphaned record
                            should_delete_db_record = True
                            logger.info(f"Guild {guild_id} no longer exists. Cleaning up orphaned DB record.")
                    except discord.Forbidden:
                        # Permission error - keep DB record to retry later
                        logger.warning(f"No permission to remove role {role_id} from user in guild {guild_id}. Will retry next day.")
                        should_delete_db_record = False
                    except Exception as e:
                        logger.error(f"Error removing role from user: {str(e)}")
                        # For other errors, don't delete DB record to be safe
                        should_delete_db_record = False

                    # Only remove from database if appropriate
                    if should_delete_db_record:
                        database.remove_user_role_color(author_id, guild_id)
                        total_removed += 1

        logger.info(f"Daily role color charging complete. Charged: {total_charged}, Skipped (free period): {total_skipped}, Removed: {total_removed}")

    except Exception as e:
        logger.error(f"Error processing daily role color charges: {str(e)}", exc_info=True)


@tasks.loop(hours=24)
async def daily_role_color_charging():
    """Scheduled task to charge users for their color roles daily."""
    await process_daily_role_color_charges()


@daily_role_color_charging.before_loop
async def before_daily_role_color_charging():
    """Wait until a specific time to start the daily role color charging task."""
    if not discord_client:
        logger.error("Discord client not set. Cannot start before_daily_role_color_charging.")
        await asyncio.sleep(60)
        return

    try:
        # Run role color charging at the same time as the summarization
        summary_hour = getattr(config, 'summary_hour', 0)
        summary_minute = getattr(config, 'summary_minute', 0)

        charge_hour = summary_hour
        charge_minute = summary_minute

        logger.info(f"Daily role color charging scheduled for {charge_hour:02d}:{charge_minute:02d} UTC")

        await discord_client.wait_until_ready()

        now = datetime.now(timezone.utc)
        future = datetime(now.year, now.month, now.day, charge_hour, charge_minute, tzinfo=timezone.utc)
        if now.hour > charge_hour or (now.hour == charge_hour and now.minute >= charge_minute):
            future += timedelta(days=1)

        seconds_to_wait = (future - now).total_seconds()
        logger.info(f"Waiting {seconds_to_wait:.1f} seconds until first daily role color charging")
        await asyncio.sleep(seconds_to_wait)
    except Exception as e:
        logger.error(f"Error in before_daily_role_color_charging: {str(e)}", exc_info=True)
        await asyncio.sleep(60)


async def process_frenbot_access_expiries():
    """
    Remove the Fred access role from users whose access has lapsed.

    Runs frequently (access is sold in hours, not days) and is idempotent:
    once a user's expired grants are marked swept they are not reconsidered,
    so a steady state costs one cheap query per pass and no Discord calls.

    Because the first pass runs immediately on startup, grants that expired
    while the bot was offline are cleaned up on boot.
    """
    if not discord_client:
        logger.error("Discord client not set. Cannot process Fred access expiries.")
        return

    try:
        expired_users = database.get_expired_frenbot_access_users()

        if not expired_users:
            return

        role_name = getattr(config, 'FRENBOT_ACCESS_ROLE_NAME', 'fred-access')
        total_removed = 0
        total_skipped = 0

        for record in expired_users:
            guild_id = record['guild_id']
            author_id = record['author_id']
            author_name = record['author_name']

            try:
                guild = discord_client.get_guild(int(guild_id))
            except (TypeError, ValueError):
                guild = None
                logger.warning(f"Invalid guild_id on frenbot grant record: {guild_id}")

            if not guild:
                # Guild gone or not cached - mark swept so we stop retrying it.
                database.mark_frenbot_access_swept(author_id, guild_id)
                total_skipped += 1
                continue

            role = discord.utils.get(guild.roles, name=role_name)
            member = await _get_guild_member(guild, author_id)

            if not role or not member:
                # Role deleted, or member left the guild (which already stripped
                # the role). Nothing to remove; stop reconsidering the rows.
                database.mark_frenbot_access_swept(author_id, guild_id)
                total_skipped += 1
                continue

            if role in member.roles:
                try:
                    await member.remove_roles(role, reason="Fred access expired")
                    total_removed += 1
                    logger.info(f"Removed expired Fred access from {author_name} ({author_id}) in guild {guild_id}")
                except (discord.Forbidden, discord.HTTPException) as e:
                    # Leave rows unswept so the next pass retries once the
                    # permission or hierarchy problem is fixed.
                    logger.error(
                        f"Could not remove Fred access role from {author_name} ({author_id}): {str(e)}"
                    )
                    continue
            else:
                total_skipped += 1

            database.mark_frenbot_access_swept(author_id, guild_id)

        if total_removed or total_skipped:
            logger.info(
                f"Fred access expiry sweep complete: {total_removed} role(s) removed, {total_skipped} skipped"
            )

    except Exception as e:
        logger.error(f"Error processing Fred access expiries: {str(e)}", exc_info=True)


@tasks.loop(minutes=1)
async def frenbot_access_expiry_sweep():
    """Scheduled task to expire Fred access grants."""
    await process_frenbot_access_expiries()


@frenbot_access_expiry_sweep.before_loop
async def before_frenbot_access_expiry_sweep():
    """
    Wait until the client is ready before the first sweep.

    Deliberately unaligned to any wall clock: the first pass should run as soon
    as the bot is up so grants that lapsed during downtime are caught on boot.
    """
    if not discord_client:
        logger.error("Discord client not set. Cannot start before_frenbot_access_expiry_sweep.")
        await asyncio.sleep(60)
        return

    try:
        await discord_client.wait_until_ready()
        logger.info("Fred access expiry sweep starting (runs every minute)")
    except Exception as e:
        logger.error(f"Error in before_frenbot_access_expiry_sweep: {str(e)}", exc_info=True)
        await asyncio.sleep(60)
