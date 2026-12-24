"""
Database module for the Discord bot.
Handles SQLite database operations for storing messages and channel summaries.
"""

import sqlite3
import os
import logging
import json
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List, Tuple

# Set up logging
logger = logging.getLogger('discord_bot.database')

# Database constants
DB_DIRECTORY = "data"
DB_FILE = os.path.join(DB_DIRECTORY, "discord_messages.db")

# SQL statements
CREATE_MESSAGES_TABLE = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    guild_id TEXT,
    guild_name TEXT,
    content TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    is_bot INTEGER NOT NULL,
    is_command INTEGER NOT NULL,
    command_type TEXT,
    scraped_url TEXT,
    scraped_content_summary TEXT,
    scraped_content_key_points TEXT,
    image_descriptions TEXT,
    reply_to_message_id TEXT
);
"""

CREATE_CHANNEL_SUMMARIES_TABLE = """
CREATE TABLE IF NOT EXISTS channel_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    guild_id TEXT,
    guild_name TEXT,
    date TEXT NOT NULL,
    summary_text TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    active_users INTEGER NOT NULL,
    active_users_list TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    metadata TEXT
);
"""

CREATE_USER_POINTS_TABLE = """
CREATE TABLE IF NOT EXISTS user_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    total_points INTEGER DEFAULT 0,
    lifetime_points INTEGER NOT NULL DEFAULT 0,
    last_updated TIMESTAMP NOT NULL,
    UNIQUE(author_id, guild_id)
);
"""

CREATE_DAILY_POINT_AWARDS_TABLE = """
CREATE TABLE IF NOT EXISTS daily_point_awards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    date TEXT NOT NULL,
    points_awarded INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    UNIQUE(author_id, guild_id, date)
);
"""

CREATE_USER_ROLE_COLORS_TABLE = """
CREATE TABLE IF NOT EXISTS user_role_colors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    color_hex TEXT NOT NULL,
    color_name TEXT NOT NULL,
    points_per_day INTEGER NOT NULL,
    free_change_started_at TIMESTAMP,
    started_at TIMESTAMP NOT NULL,
    last_charged_date TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    UNIQUE(author_id, guild_id)
);
"""

CREATE_ROLE_COLOR_FREE_CHANGE_TABLE = """
CREATE TABLE IF NOT EXISTS role_color_free_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    last_free_change_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP NOT NULL,
    UNIQUE(author_id, guild_id)
);
"""

CREATE_FRENBOT_ACCESS_GRANTS_TABLE = """
CREATE TABLE IF NOT EXISTS frenbot_access_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id TEXT NOT NULL,
    author_name TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    points_spent INTEGER NOT NULL,
    hours_granted INTEGER NOT NULL,
    granted_at TIMESTAMP NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    swept INTEGER NOT NULL DEFAULT 0
);
"""

CREATE_INDEX_AUTHOR = "CREATE INDEX IF NOT EXISTS idx_author_id ON messages (author_id);"
CREATE_INDEX_CHANNEL = "CREATE INDEX IF NOT EXISTS idx_channel_id ON messages (channel_id);"
CREATE_INDEX_GUILD = "CREATE INDEX IF NOT EXISTS idx_guild_id ON messages (guild_id);"
CREATE_INDEX_CREATED = "CREATE INDEX IF NOT EXISTS idx_created_at ON messages (created_at);"
CREATE_INDEX_COMMAND = "CREATE INDEX IF NOT EXISTS idx_is_command ON messages (is_command);"
CREATE_INDEX_SUMMARY_CHANNEL = "CREATE INDEX IF NOT EXISTS idx_summary_channel_id ON channel_summaries (channel_id);"
CREATE_INDEX_SUMMARY_DATE = "CREATE INDEX IF NOT EXISTS idx_summary_date ON channel_summaries (date);"
CREATE_INDEX_USER_POINTS_AUTHOR = "CREATE INDEX IF NOT EXISTS idx_user_points_author_id ON user_points (author_id);"
CREATE_INDEX_USER_POINTS_GUILD = "CREATE INDEX IF NOT EXISTS idx_user_points_guild_id ON user_points (guild_id);"
CREATE_INDEX_DAILY_AWARDS_DATE = "CREATE INDEX IF NOT EXISTS idx_daily_awards_date ON daily_point_awards (date);"
CREATE_INDEX_DAILY_AWARDS_AUTHOR = "CREATE INDEX IF NOT EXISTS idx_daily_awards_author_id ON daily_point_awards (author_id);"
CREATE_INDEX_ROLE_COLORS_AUTHOR = "CREATE INDEX IF NOT EXISTS idx_role_colors_author_id ON user_role_colors (author_id);"
CREATE_INDEX_ROLE_COLORS_GUILD = "CREATE INDEX IF NOT EXISTS idx_role_colors_guild_id ON user_role_colors (guild_id);"
CREATE_INDEX_FRENBOT_GRANTS_USER = "CREATE INDEX IF NOT EXISTS idx_frenbot_grants_user ON frenbot_access_grants (guild_id, author_id);"
CREATE_INDEX_FRENBOT_GRANTS_EXPIRES = "CREATE INDEX IF NOT EXISTS idx_frenbot_grants_expires ON frenbot_access_grants (expires_at);"
CREATE_INDEX_REPLY_TO = "CREATE INDEX IF NOT EXISTS idx_reply_to_message_id ON messages (reply_to_message_id);"

# --- honeypot trap ---------------------------------------------------------

CREATE_HONEYPOT_CHANNELS_TABLE = """
CREATE TABLE IF NOT EXISTS honeypot_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    guild_name TEXT,
    created_at TIMESTAMP NOT NULL,
    created_by_id TEXT NOT NULL,
    created_by_name TEXT NOT NULL,
    UNIQUE(channel_id, guild_id)
);
"""

# Audit trail for the honeypot. Every scored hit lands here whether or not it was
# enforced, so a dry run still produces evidence to tune the thresholds against.
CREATE_HONEYPOT_HITS_TABLE = """
CREATE TABLE IF NOT EXISTS honeypot_hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    user_name TEXT,
    channel_id TEXT NOT NULL,
    channel_name TEXT,
    guild_id TEXT NOT NULL,
    score INTEGER NOT NULL,
    action TEXT NOT NULL,
    enforced INTEGER NOT NULL DEFAULT 0,
    reasons TEXT,
    content TEXT,
    created_at TIMESTAMP NOT NULL
);
"""

# Durable per-member record. The messages table is pruned to ~24h by the daily
# summary task, so "has this account ever spoken here?" cannot be answered from
# it. One row per (user, guild), written on join and on first message.
CREATE_MEMBER_FIRST_SEEN_TABLE = """
CREATE TABLE IF NOT EXISTS member_first_seen (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    user_name TEXT,
    joined_at TIMESTAMP,
    first_message_at TIMESTAMP,
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL,
    UNIQUE(user_id, guild_id)
);
"""

CREATE_INDEX_HONEYPOT_CHANNEL = "CREATE INDEX IF NOT EXISTS idx_honeypot_channel_id ON honeypot_channels (channel_id);"
CREATE_INDEX_HONEYPOT_GUILD = "CREATE INDEX IF NOT EXISTS idx_honeypot_guild_id ON honeypot_channels (guild_id);"
CREATE_INDEX_HONEYPOT_HITS_USER = "CREATE INDEX IF NOT EXISTS idx_honeypot_hits_user ON honeypot_hits (guild_id, user_id);"
CREATE_INDEX_HONEYPOT_HITS_CREATED = "CREATE INDEX IF NOT EXISTS idx_honeypot_hits_created ON honeypot_hits (created_at);"
CREATE_INDEX_MEMBER_FIRST_SEEN_USER = "CREATE INDEX IF NOT EXISTS idx_member_first_seen_user ON member_first_seen (guild_id, user_id);"
CREATE_INDEX_MEMBER_FIRST_SEEN_JOINED = "CREATE INDEX IF NOT EXISTS idx_member_first_seen_joined ON member_first_seen (joined_at);"

# Durable per-message record for the promo-only check. The messages table is
# pruned to ~24h, so "has this member ever posted anything that is not promo?"
# cannot be answered from it. One row per message, kept until the account is
# gone. is_promo is decided by promo_only.is_promotional at write time.
CREATE_PROMO_MESSAGES_TABLE = """
CREATE TABLE IF NOT EXISTS promo_messages (
    message_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    is_promo INTEGER NOT NULL,
    content TEXT,
    created_at TIMESTAMP NOT NULL
);
"""

CREATE_INDEX_PROMO_MESSAGES_USER = "CREATE INDEX IF NOT EXISTS idx_promo_messages_user ON promo_messages (guild_id, user_id);"

CREATE_PROMO_HISTORY_LOADS_TABLE = """
CREATE TABLE IF NOT EXISTS promo_history_loads (
    user_id TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    loaded_at TIMESTAMP NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);
"""



INSERT_MESSAGE = """
INSERT INTO messages (
    id, author_id, author_name, channel_id, channel_name,
    guild_id, guild_name, content, created_at, is_bot, is_command, command_type,
    scraped_url, scraped_content_summary, scraped_content_key_points, image_descriptions,
    reply_to_message_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

INSERT_CHANNEL_SUMMARY = """
INSERT INTO channel_summaries (
    channel_id, channel_name, guild_id, guild_name, date,
    summary_text, message_count, active_users, active_users_list,
    created_at, metadata
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

def migrate_database() -> None:
    """
    Run database migrations to update schema for existing databases.
    Also ensures indexes exist for columns that may have been created by CREATE_MESSAGES_TABLE.
    """
    try:
        with sqlite3.connect(DB_FILE) as conn:
            cursor = conn.cursor()

            # Check which columns exist
            cursor.execute("PRAGMA table_info(messages)")
            columns = [column[1] for column in cursor.fetchall()]

            if 'image_descriptions' not in columns:
                logger.info("Adding image_descriptions column to messages table")
                cursor.execute("ALTER TABLE messages ADD COLUMN image_descriptions TEXT")
                conn.commit()
                logger.info("Successfully added image_descriptions column")

            # Check if reply_to_message_id column exists
            if 'reply_to_message_id' not in columns:
                logger.info("Adding reply_to_message_id column to messages table")
                cursor.execute("ALTER TABLE messages ADD COLUMN reply_to_message_id TEXT")
                conn.commit()
                logger.info("Successfully added reply_to_message_id column")

            # Always ensure the reply_to index exists (handles both new DBs and migrated DBs)
            # CREATE INDEX IF NOT EXISTS is idempotent, so this is safe to run always
            cursor.execute(CREATE_INDEX_REPLY_TO)
            cursor.execute(CREATE_ROLE_COLOR_FREE_CHANGE_TABLE)
            cursor.execute(CREATE_FRENBOT_ACCESS_GRANTS_TABLE)
            cursor.execute(CREATE_INDEX_FRENBOT_GRANTS_USER)
            cursor.execute(CREATE_INDEX_FRENBOT_GRANTS_EXPIRES)

            # Honeypot trap tables (idempotent: CREATE TABLE IF NOT EXISTS)
            cursor.execute(CREATE_HONEYPOT_CHANNELS_TABLE)
            cursor.execute(CREATE_HONEYPOT_HITS_TABLE)
            cursor.execute(CREATE_MEMBER_FIRST_SEEN_TABLE)
            cursor.execute(CREATE_PROMO_MESSAGES_TABLE)
            cursor.execute(CREATE_PROMO_HISTORY_LOADS_TABLE)
            cursor.execute(CREATE_INDEX_HONEYPOT_CHANNEL)
            cursor.execute(CREATE_INDEX_HONEYPOT_GUILD)
            cursor.execute(CREATE_INDEX_HONEYPOT_HITS_USER)
            cursor.execute(CREATE_INDEX_HONEYPOT_HITS_CREATED)
            cursor.execute(CREATE_INDEX_MEMBER_FIRST_SEEN_USER)
            cursor.execute(CREATE_INDEX_MEMBER_FIRST_SEEN_JOINED)
            cursor.execute(CREATE_INDEX_PROMO_MESSAGES_USER)

            # Ensure free_change_started_at column exists on user_role_colors
            cursor.execute("PRAGMA table_info(user_role_colors)")
            role_color_columns = [column[1] for column in cursor.fetchall()]
            if 'free_change_started_at' not in role_color_columns:
                logger.info("Adding free_change_started_at column to user_role_colors table")
                cursor.execute("ALTER TABLE user_role_colors ADD COLUMN free_change_started_at TIMESTAMP")
                conn.commit()
                logger.info("Successfully added free_change_started_at column")

            # total_points is a wallet: colours, GIF bypasses and frenbot access
            # all spend it, so it stops being an answer to "how much has
            # this member earned". lifetime_points only ever goes up.
            #
            # The backfill reads daily_point_awards, which has recorded every
            # award since the first one, and floors the result at the current
            # balance so nobody can come out of the migration with less than they
            # are holding.
            cursor.execute("PRAGMA table_info(user_points)")
            user_points_columns = [column[1] for column in cursor.fetchall()]
            if 'lifetime_points' not in user_points_columns:
                logger.info("Adding lifetime_points column to user_points table")
                cursor.execute(
                    "ALTER TABLE user_points ADD COLUMN lifetime_points INTEGER NOT NULL DEFAULT 0"
                )
                cursor.execute(
                    """
                    UPDATE user_points
                    SET lifetime_points = MAX(
                        total_points,
                        COALESCE((
                            SELECT SUM(points_awarded)
                            FROM daily_point_awards d
                            WHERE d.author_id = user_points.author_id
                              AND d.guild_id = user_points.guild_id
                        ), 0)
                    )
                    """
                )
                backfilled = cursor.rowcount
                conn.commit()
                logger.info(
                    "Successfully added lifetime_points column and backfilled %d members "
                    "from the daily award history",
                    backfilled,
                )

            conn.commit()
            logger.debug("Ensured migration tables/indexes exist")

    except Exception as e:
        logger.error(f"Error running database migrations: {str(e)}", exc_info=True)

def init_database() -> None:
    """
    Initialize the database by creating the necessary directory and tables.
    """
    try:
        # Create the data directory if it doesn't exist
        if not os.path.exists(DB_DIRECTORY):
            os.makedirs(DB_DIRECTORY)
            logger.info(f"Created database directory: {DB_DIRECTORY}")

        # Connect to the database and create tables using context manager
        with sqlite3.connect(DB_FILE) as conn:
            # Enable foreign keys
            conn.execute("PRAGMA foreign_keys = ON")

            # Set a shorter timeout for better error reporting
            conn.execute("PRAGMA busy_timeout = 5000")  # 5 seconds

            cursor = conn.cursor()

            # Create tables and indexes
            cursor.execute(CREATE_MESSAGES_TABLE)
            cursor.execute(CREATE_CHANNEL_SUMMARIES_TABLE)
            cursor.execute(CREATE_USER_POINTS_TABLE)
            cursor.execute(CREATE_DAILY_POINT_AWARDS_TABLE)
            cursor.execute(CREATE_USER_ROLE_COLORS_TABLE)
            cursor.execute(CREATE_ROLE_COLOR_FREE_CHANGE_TABLE)
            cursor.execute(CREATE_FRENBOT_ACCESS_GRANTS_TABLE)
            cursor.execute(CREATE_HONEYPOT_CHANNELS_TABLE)
            cursor.execute(CREATE_HONEYPOT_HITS_TABLE)
            cursor.execute(CREATE_MEMBER_FIRST_SEEN_TABLE)
            cursor.execute(CREATE_PROMO_MESSAGES_TABLE)
            cursor.execute(CREATE_PROMO_HISTORY_LOADS_TABLE)

            # Create indexes for messages table
            cursor.execute(CREATE_INDEX_AUTHOR)
            cursor.execute(CREATE_INDEX_CHANNEL)
            cursor.execute(CREATE_INDEX_GUILD)
            cursor.execute(CREATE_INDEX_CREATED)
            cursor.execute(CREATE_INDEX_COMMAND)

            # Create indexes for channel_summaries table
            cursor.execute(CREATE_INDEX_SUMMARY_CHANNEL)
            cursor.execute(CREATE_INDEX_SUMMARY_DATE)

            # Create indexes for user_points table
            cursor.execute(CREATE_INDEX_USER_POINTS_AUTHOR)
            cursor.execute(CREATE_INDEX_USER_POINTS_GUILD)

            # Create indexes for daily_point_awards table
            cursor.execute(CREATE_INDEX_DAILY_AWARDS_DATE)
            cursor.execute(CREATE_INDEX_DAILY_AWARDS_AUTHOR)

            # Create indexes for user_role_colors table
            cursor.execute(CREATE_INDEX_ROLE_COLORS_AUTHOR)
            cursor.execute(CREATE_INDEX_ROLE_COLORS_GUILD)

            # Create indexes for frenbot_access_grants table
            cursor.execute(CREATE_INDEX_FRENBOT_GRANTS_USER)
            cursor.execute(CREATE_INDEX_FRENBOT_GRANTS_EXPIRES)

            # Create indexes for the honeypot trap tables
            cursor.execute(CREATE_INDEX_HONEYPOT_CHANNEL)
            cursor.execute(CREATE_INDEX_HONEYPOT_GUILD)
            cursor.execute(CREATE_INDEX_HONEYPOT_HITS_USER)
            cursor.execute(CREATE_INDEX_HONEYPOT_HITS_CREATED)
            cursor.execute(CREATE_INDEX_MEMBER_FIRST_SEEN_USER)
            cursor.execute(CREATE_INDEX_MEMBER_FIRST_SEEN_JOINED)
            cursor.execute(CREATE_INDEX_PROMO_MESSAGES_USER)

            # NOTE: CREATE_INDEX_REPLY_TO is created in migrate_database() to ensure
            # the column exists first (handles both new DBs and existing DBs)

            # Insert a test message to ensure the database is working
            try:
                test_message_id = f"test-init-{datetime.now().timestamp()}"
                cursor.execute(
                    INSERT_MESSAGE,
                    (
                        test_message_id,
                        "system",
                        "System",
                        "system",
                        "System",
                        None,
                        None,
                        "Database initialization test message",
                        datetime.now().isoformat(),
                        1,  # is_bot
                        0,  # is_command
                        None,
                        None,
                        None,
                        None,
                        None,  # image_descriptions
                        None   # reply_to_message_id
                    )
                )
                logger.info("Successfully inserted test message during database initialization")
            except sqlite3.IntegrityError:
                # This is fine, it means the test message already exists
                logger.info("Test message already exists in database")
            except Exception as e:
                logger.warning(f"Failed to insert test message during initialization: {str(e)}")

            conn.commit()

        # Run migrations for existing databases
        migrate_database()

        logger.info(f"Database initialized successfully at {DB_FILE}")
    except Exception as e:
        logger.error(f"Error initializing database: {str(e)}", exc_info=True)
        raise

def get_connection() -> sqlite3.Connection:
    """
    Get a connection to the SQLite database.
    The connection supports context managers (with statements).

    Returns:
        sqlite3.Connection: A connection to the database.
    """
    try:
        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row  # This enables column access by name

        # Set a shorter timeout for better error reporting
        conn.execute("PRAGMA busy_timeout = 5000")  # 5 seconds

        # Enable foreign keys
        conn.execute("PRAGMA foreign_keys = ON")

        return conn
    except Exception as e:
        logger.error(f"Error connecting to database: {str(e)}", exc_info=True)
        raise

def check_database_connection() -> bool:
    """
    Check if the database connection is working properly.

    Returns:
        bool: True if the connection is working, False otherwise
    """
    try:
        # First check if the database file exists
        if not os.path.exists(DB_FILE):
            logger.error(f"Database file does not exist: {DB_FILE}")
            return False

        # Check if the file is readable and writable
        if not os.access(DB_FILE, os.R_OK | os.W_OK):
            logger.error(f"Database file is not readable or writable: {DB_FILE}")
            return False

        # Check the file size
        file_size = os.path.getsize(DB_FILE)
        logger.info(f"Database file size: {file_size} bytes")

        # Try to connect and execute a simple query
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            result = cursor.fetchone()

            # Check if the messages table exists and has the expected schema
            cursor.execute("PRAGMA table_info(messages)")
            columns = cursor.fetchall()
            if not columns:
                logger.error("Messages table does not exist in the database")
                return False

            # Log the schema
            column_names = [col['name'] for col in columns]
            logger.info(f"Messages table columns: {', '.join(column_names)}")

            return result is not None and result[0] == 1
    except Exception as e:
        logger.error(f"Database connection check failed: {str(e)}", exc_info=True)
        return False

def store_message(
    message_id: str,
    author_id: str,
    author_name: str,
    channel_id: str,
    channel_name: str,
    content: str,
    created_at: datetime,
    guild_id: Optional[str] = None,
    guild_name: Optional[str] = None,
    is_bot: bool = False,
    is_command: bool = False,
    command_type: Optional[str] = None,
    scraped_url: Optional[str] = None,
    scraped_content_summary: Optional[str] = None,
    scraped_content_key_points: Optional[str] = None,
    image_descriptions: Optional[str] = None,
    reply_to_message_id: Optional[str] = None
) -> bool:
    """
    Store a message in the database.

    Args:
        message_id (str): The Discord message ID
        author_id (str): The Discord user ID of the message author
        author_name (str): The username of the message author
        channel_id (str): The Discord channel ID where the message was sent
        channel_name (str): The name of the channel where the message was sent
        content (str): The content of the message
        created_at (datetime): The timestamp when the message was created
        guild_id (Optional[str]): The Discord guild ID (if applicable)
        guild_name (Optional[str]): The name of the guild (if applicable)
        is_bot (bool): Whether the message was sent by a bot
        is_command (bool): Whether the message is a command
        command_type (Optional[str]): The type of command (if applicable)
        scraped_url (Optional[str]): The URL that was scraped from the message (if any)
        scraped_content_summary (Optional[str]): Summary of the scraped content (if any)
        scraped_content_key_points (Optional[str]): JSON string of key points from scraped content (if any)
        image_descriptions (Optional[str]): JSON string of image analysis results (if any)
        reply_to_message_id (Optional[str]): The ID of the message this is replying to (if any)

    Returns:
        bool: True if the message was stored successfully, False otherwise
    """
    try:
        # Use context manager to ensure connection is properly closed
        with get_connection() as conn:
            cursor = conn.cursor()

# Ensure consistent datetime format for storage (always UTC, no timezone info for SQLite compatibility)
            created_at_str = created_at.replace(tzinfo=None).isoformat()

            cursor.execute(
                INSERT_MESSAGE,
                (
                    message_id,
                    author_id,
                    author_name,
                    channel_id,
                    channel_name,
                    guild_id,
                    guild_name,
                    content,
                    created_at_str,
                    1 if is_bot else 0,
                    1 if is_command else 0,
                    command_type,
                    scraped_url,
                    scraped_content_summary,
                    scraped_content_key_points,
                    image_descriptions,
                    reply_to_message_id
                )
            )

            # Same durable write: keep the per-member activity record current so
            # the honeypot can answer "has this account ever spoken here?".
            # Piggybacked on this transaction rather than opened separately
            # because this runs for every message.
            if not is_bot and guild_id:
                _touch_member_activity_cursor(cursor, author_id, guild_id, author_name, created_at_str)

            conn.commit()

        logger.debug(f"Message {message_id} stored in database")
        return True
    except sqlite3.IntegrityError:
        # This could happen if we try to insert a message with the same ID twice
        # This is normal when the bot restarts and processes recent messages
        logger.debug(f"Message {message_id} already exists in database (skipping duplicate)")
        return False
    except Exception as e:
        logger.error(f"Error storing message {message_id}: {str(e)}", exc_info=True)
        return False

async def store_messages_batch(messages: List[Dict[str, Any]]) -> bool:
    """
    Store multiple messages in a single transaction for better performance and consistency.

    Args:
        messages (List[Dict[str, Any]]): List of message dictionaries with required fields

    Returns:
        bool: True if all messages were stored successfully, False otherwise
    """
    if not messages:
        return True
        
    try:
        def _store_batch():
            with get_connection() as conn:
                cursor = conn.cursor()
                
                for msg in messages:
                    # Ensure consistent datetime format for storage (always UTC, no timezone info for SQLite compatibility)
                    created_at = msg['created_at']
                    created_at_str = created_at.replace(tzinfo=None).isoformat()
                    
                    cursor.execute(
                        INSERT_MESSAGE,
                        (
                            msg['message_id'],
                            msg['author_id'],
                            msg['author_name'],
                            msg['channel_id'],
                            msg['channel_name'],
                            msg.get('guild_id'),
                            msg.get('guild_name'),
                            msg['content'],
                            created_at_str,
                            int(msg.get('is_bot', False)),
                            int(msg.get('is_command', False)),
                            msg.get('command_type'),
                            msg.get('scraped_url'),
                            msg.get('scraped_content_summary'),
                            msg.get('scraped_content_key_points'),
                            msg.get('image_descriptions'),
                            msg.get('reply_to_message_id')
                        )
                    )
                
                conn.commit()
                return True

        result = await asyncio.to_thread(_store_batch)
        logger.info(f"Stored {len(messages)} messages in batch transaction")
        return result
    except sqlite3.IntegrityError as e:
        logger.warning(f"Integrity error in batch message storage: {str(e)}")
        return False
    except Exception as e:
        logger.error(f"Error storing message batch: {str(e)}", exc_info=True)
        return False

async def update_message_with_scraped_data(
    message_id: str,
    scraped_url: str,
    scraped_content_summary: str,
    scraped_content_key_points: str
) -> bool:
    """
    Update an existing message with scraped URL data.

    Args:
        message_id (str): The Discord message ID to update
        scraped_url (str): The URL that was scraped
        scraped_content_summary (str): Summary of the scraped content
        scraped_content_key_points (str): JSON string of key points from scraped content

    Returns:
        bool: True if the message was updated successfully, False otherwise
    """
    try:
        # Define a synchronous function to run in a thread pool
        def _update_message_sync():
            with get_connection() as conn:
                cursor = conn.cursor()

                # Update the message with scraped data
                cursor.execute(
                    """
                    UPDATE messages
                    SET scraped_url = ?,
                        scraped_content_summary = ?,
                        scraped_content_key_points = ?
                    WHERE id = ?
                    """,
                    (
                        scraped_url,
                        scraped_content_summary,
                        scraped_content_key_points,
                        message_id
                    )
                )

                # Check if any rows were affected
                rows_affected = cursor.rowcount == 0
                conn.commit()
                return rows_affected

        # Run the synchronous function in a thread pool to avoid blocking the event loop
        no_rows_affected = await asyncio.to_thread(_update_message_sync)

        if no_rows_affected:
            logger.warning(f"No message found with ID {message_id} to update with scraped data")
            return False

        logger.info(f"Message {message_id} updated with scraped data from URL: {scraped_url}")
        return True
    except Exception as e:
        logger.error(f"Error updating message {message_id} with scraped data: {str(e)}", exc_info=True)
        return False

def remap_message_id(old_message_id: str, new_message_id: str) -> bool:
    """Move a stored message row onto a new Discord message ID.

    Used when the bot reposts someone's message with fixed X links and deletes the
    original: the row keeps the human author (and their point credit) but points at
    the message that actually still exists, so jump links in summaries stay alive.

    Args:
        old_message_id: ID of the message that was deleted
        new_message_id: ID of the bot's replacement message

    Returns:
        bool: True if a row was remapped, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            # A row for the new ID would violate the primary key - bail out instead
            cursor.execute("SELECT 1 FROM messages WHERE id = ?", (new_message_id,))
            if cursor.fetchone():
                logger.warning(
                    f"Cannot remap message {old_message_id}: {new_message_id} already stored"
                )
                return False

            cursor.execute(
                "UPDATE messages SET id = ? WHERE id = ?",
                (new_message_id, old_message_id)
            )
            rows_affected = cursor.rowcount

            # Keep reply chains pointing at the surviving message
            cursor.execute(
                "UPDATE messages SET reply_to_message_id = ? WHERE reply_to_message_id = ?",
                (new_message_id, old_message_id)
            )

            conn.commit()

        return rows_affected > 0
    except Exception as e:
        logger.error(
            f"Error remapping message {old_message_id} to {new_message_id}: {str(e)}",
            exc_info=True
        )
        return False


def get_message_count() -> int:
    """
    Get the total number of messages in the database.

    Returns:
        int: The number of messages
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM messages")
            count = cursor.fetchone()[0]

        return count
    except Exception as e:
        logger.error(f"Error getting message count: {str(e)}", exc_info=True)
        # Return 0 instead of -1 for consistency with other error cases
        return 0

def get_user_message_count(user_id: str) -> int:
    """
    Get the number of messages from a specific user.

    Args:
        user_id (str): The Discord user ID

    Returns:
        int: The number of messages from the user
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM messages WHERE author_id = ?", (user_id,))
            count = cursor.fetchone()[0]

        return count
    except Exception as e:
        logger.error(f"Error getting message count for user {user_id}: {str(e)}", exc_info=True)
        # Return 0 instead of -1 for consistency with other error cases
        return 0

def get_all_channel_messages(channel_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    """
    Get all messages from a specific channel, regardless of date.

    Args:
        channel_id (str): The Discord channel ID
        limit (int): Maximum number of messages to return

    Returns:
        List[Dict[str, Any]]: A list of messages as dictionaries
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            # Query all messages for the channel
            cursor.execute(
                """
                SELECT author_name, content, created_at, is_bot, is_command,
                       scraped_url, scraped_content_summary, scraped_content_key_points, image_descriptions
                FROM messages
                WHERE channel_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (channel_id, limit)
            )

            # Convert rows to dictionaries
            messages = []
            for row in cursor.fetchall():
                messages.append({
                    'author_name': row['author_name'],
                    'content': row['content'],
                    'created_at': datetime.fromisoformat(row['created_at']),
                    'is_bot': bool(row['is_bot']),
                    'is_command': bool(row['is_command']),
                    'scraped_url': row['scraped_url'],
                    'scraped_content_summary': row['scraped_content_summary'],
                    'scraped_content_key_points': row['scraped_content_key_points'],
                    'image_descriptions': row['image_descriptions']
                })

        logger.info(f"Retrieved {len(messages)} messages from channel {channel_id} (all time)")
        return messages
    except Exception as e:
        logger.error(f"Error getting all messages for channel {channel_id}: {str(e)}", exc_info=True)
        return []

def get_channel_messages_for_day(channel_id: str, date: datetime) -> List[Dict[str, Any]]:
    """
    Get all messages from a specific channel for the past 24 hours from the given date.

    Args:
        channel_id (str): The Discord channel ID
        date (datetime): The reference date (will get messages for 24 hours before this date)

    Returns:
        List[Dict[str, Any]]: A list of messages as dictionaries
    """
    return get_channel_messages_for_hours(channel_id, date, 24)

def get_channel_messages_for_hours(channel_id: str, date: datetime, hours: int) -> List[Dict[str, Any]]:
    """
    Get all messages from a specific channel for the past specified hours from the given date.

    Args:
        channel_id (str): The Discord channel ID
        date (datetime): The reference date (will get messages for specified hours before this date)
        hours (int): Number of hours to look back

    Returns:
        List[Dict[str, Any]]: A list of messages as dictionaries
    """
    try:
        # Ensure we're working with UTC timezone
        if date.tzinfo is None:
            # If naive datetime, assume it's UTC
            date = date.replace(tzinfo=timezone.utc)
        elif date.tzinfo != timezone.utc:
            # Convert to UTC if it's in a different timezone
            date = date.astimezone(timezone.utc)

        # Calculate the time range for the past specified hours
        # Add a small buffer (1 minute) to ensure we capture very recent messages
        end_date = date + timedelta(minutes=1)
        start_date = date - timedelta(hours=hours)

        # Convert to ISO format for database query (remove timezone info for SQLite compatibility)
        # For SQLite, we need to handle timezone-aware datetime strings properly
        start_date_str = start_date.replace(tzinfo=None).isoformat()
        end_date_str = end_date.replace(tzinfo=None).isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()

            # Query messages for the channel within the time range
            # Use datetime comparison that works with SQLite's text storage
            # Handle both timezone-aware and naive datetime strings in the database
            cursor.execute(
                """
                SELECT id, author_name, content, created_at, is_bot, is_command,
                       scraped_url, scraped_content_summary, scraped_content_key_points,
                       image_descriptions, guild_id
                FROM messages
                WHERE channel_id = ?
                AND (
                    datetime(created_at) BETWEEN datetime(?) AND datetime(?)
                    OR datetime(substr(created_at, 1, 19)) BETWEEN datetime(?) AND datetime(?)
                )
                ORDER BY created_at ASC
                """,
                (channel_id, start_date_str, end_date_str, start_date_str, end_date_str)
            )

            # Convert rows to dictionaries
            messages = []
            for row in cursor.fetchall():
                messages.append({
                    'id': row['id'],
                    'author_name': row['author_name'],
                    'content': row['content'],
                    'created_at': datetime.fromisoformat(row['created_at']),
                    'is_bot': bool(row['is_bot']),
                    'is_command': bool(row['is_command']),
                    'scraped_url': row['scraped_url'],
                    'scraped_content_summary': row['scraped_content_summary'],
                    'scraped_content_key_points': row['scraped_content_key_points'],
                    'image_descriptions': row['image_descriptions'],
                    'guild_id': row['guild_id'],
                    'channel_id': channel_id
                })

        logger.info(f"Retrieved {len(messages)} messages from channel {channel_id} for the past {hours} hours from {start_date.isoformat()} to {end_date.isoformat()}")
        return messages
    except Exception as e:
        logger.error(f"Error getting messages for channel {channel_id} for the past {hours} hours from {date.isoformat()}: {str(e)}", exc_info=True)
        return []

def get_messages_for_time_range(start_time: datetime, end_time: datetime) -> Dict[str, List[Dict[str, Any]]]:
    """
    Get all messages from all channels within a specific time range, grouped by channel.

    Args:
        start_time (datetime): The start time for the range
        end_time (datetime): The end time for the range

    Returns:
        Dict[str, List[Dict[str, Any]]]: A dictionary mapping channel_id to a list of messages
    """
    try:
        start_date_str = start_time.isoformat()
        end_date_str = end_time.isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()

            # Query messages within the time range
            cursor.execute(
                """
                SELECT
                    id, author_id, author_name, channel_id, channel_name,
                    guild_id, guild_name, content, created_at, is_bot, is_command,
                    scraped_url, scraped_content_summary, scraped_content_key_points, image_descriptions,
                    reply_to_message_id
                FROM messages
                WHERE created_at BETWEEN ? AND ?
                ORDER BY channel_id, created_at ASC
                """,
                (start_date_str, end_date_str)
            )

            # Group messages by channel
            messages_by_channel = {}
            for row in cursor.fetchall():
                channel_id = row['channel_id']

                if channel_id not in messages_by_channel:
                    messages_by_channel[channel_id] = {
                        'channel_id': channel_id,
                        'channel_name': row['channel_name'],
                        'guild_id': row['guild_id'],
                        'guild_name': row['guild_name'],
                        'messages': []
                    }

                messages_by_channel[channel_id]['messages'].append({
                    'id': row['id'],
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'content': row['content'],
                    'created_at': datetime.fromisoformat(row['created_at']),
                    'is_bot': bool(row['is_bot']),
                    'is_command': bool(row['is_command']),
                    'scraped_url': row['scraped_url'],
                    'scraped_content_summary': row['scraped_content_summary'],
                    'scraped_content_key_points': row['scraped_content_key_points'],
                    'image_descriptions': row['image_descriptions'],
                    'reply_to_message_id': row['reply_to_message_id'],
                })

        total_messages = sum(len(channel_data['messages']) for channel_data in messages_by_channel.values())
        logger.info(f"Retrieved {total_messages} messages from {len(messages_by_channel)} channels between {start_time} and {end_time}")
        return messages_by_channel
    except Exception as e:
        logger.error(f"Error getting messages between {start_time} and {end_time}: {str(e)}", exc_info=True)
        return {}

def store_channel_summary(
    channel_id: str,
    channel_name: str,
    date: datetime,
    summary_text: str,
    message_count: int,
    active_users: List[str],
    guild_id: Optional[str] = None,
    guild_name: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None
) -> bool:
    """
    Store a channel summary in the database.

    Args:
        channel_id (str): The Discord channel ID
        channel_name (str): The name of the channel
        date (datetime): The date of the summary
        summary_text (str): The summary text
        message_count (int): The number of messages summarized
        active_users (List[str]): List of active user names
        guild_id (Optional[str]): The Discord guild ID (if applicable)
        guild_name (Optional[str]): The name of the guild (if applicable)
        metadata (Optional[Dict[str, Any]]): Additional metadata for the summary

    Returns:
        bool: True if the summary was stored successfully, False otherwise
    """
    try:
        # Convert active_users list to JSON string
        active_users_json = json.dumps(active_users)

        # Convert metadata to JSON string if provided
        metadata_json = json.dumps(metadata) if metadata else None

        # Format date as YYYY-MM-DD
        date_str = date.strftime('%Y-%m-%d')

        # Current timestamp
        created_at = datetime.now().isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                INSERT_CHANNEL_SUMMARY,
                (
                    channel_id,
                    channel_name,
                    guild_id,
                    guild_name,
                    date_str,
                    summary_text,
                    message_count,
                    len(active_users),
                    active_users_json,
                    created_at,
                    metadata_json
                )
            )

            conn.commit()

        logger.info(f"Stored summary for channel {channel_name} ({channel_id}) for {date_str}")
        return True
    except Exception as e:
        logger.error(f"Error storing summary for channel {channel_id} on {date.strftime('%Y-%m-%d')}: {str(e)}", exc_info=True)
        return False

def delete_messages_older_than(cutoff_time: datetime) -> int:
    """
    Delete messages older than the specified cutoff time.

    Args:
        cutoff_time (datetime): Messages older than this time will be deleted

    Returns:
        int: The number of messages deleted
    """
    try:
        cutoff_time_str = cutoff_time.isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()

            # First, count how many messages will be deleted
            cursor.execute(
                "SELECT COUNT(*) FROM messages WHERE created_at < ?",
                (cutoff_time_str,)
            )
            count = cursor.fetchone()[0]

            # Then delete them
            cursor.execute(
                "DELETE FROM messages WHERE created_at < ?",
                (cutoff_time_str,)
            )

            conn.commit()

        logger.info(f"Deleted {count} messages older than {cutoff_time}")
        return count
    except Exception as e:
        logger.error(f"Error deleting messages older than {cutoff_time}: {str(e)}", exc_info=True)
        return 0

def get_active_channels(hours: int = 24) -> List[Dict[str, Any]]:
    """
    Get channels with non-bot, non-command activity in the last specified hours.

    Args:
        hours (int): Number of hours to look back for activity

    Returns:
        List[Dict[str, Any]]: A list of active channels with their details
    """
    try:
        # Calculate the cutoff time
        cutoff_time = (datetime.now() - timedelta(hours=hours)).isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()

            # Query for active channels
            cursor.execute(
                """
                SELECT
                    channel_id,
                    channel_name,
                    guild_id,
                    guild_name,
                    COUNT(*) as message_count
                FROM messages
                WHERE created_at >= ?
                AND is_bot = 0
                AND is_command = 0
                GROUP BY channel_id
                ORDER BY message_count DESC
                """,
                (cutoff_time,)
            )

            # Convert rows to dictionaries
            channels = []
            for row in cursor.fetchall():
                channels.append({
                    'channel_id': row['channel_id'],
                    'channel_name': row['channel_name'],
                    'guild_id': row['guild_id'],
                    'guild_name': row['guild_name'],
                    'message_count': row['message_count']
                })

        logger.info(f"Found {len(channels)} active channels in the last {hours} hours")
        return channels
    except Exception as e:
        logger.error(f"Error getting active channels for the last {hours} hours: {str(e)}", exc_info=True)
        return []

def get_scraped_content_by_url(url: str) -> Optional[Dict[str, Any]]:
    """
    Retrieve scraped content for a specific URL from the database.

    Args:
        url (str): The URL to search for

    Returns:
        Optional[Dict[str, Any]]: Dictionary containing scraped content if found, None otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            # Query for messages with scraped content for this URL
            cursor.execute(
                """
                SELECT
                    scraped_url,
                    scraped_content_summary,
                    scraped_content_key_points,
                    created_at
                FROM messages
                WHERE scraped_url = ? AND scraped_content_summary IS NOT NULL
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (url,)
            )

            row = cursor.fetchone()
            if not row:
                logger.debug(f"No scraped content found for URL: {url}")
                return None

            # Parse key points JSON
            key_points = []
            if row['scraped_content_key_points']:
                try:
                    key_points = json.loads(row['scraped_content_key_points'])
                except json.JSONDecodeError:
                    logger.warning(f"Invalid JSON in scraped_content_key_points for URL {url}")

            result = {
                'url': row['scraped_url'],
                'summary': row['scraped_content_summary'],
                'key_points': key_points,
                'created_at': row['created_at']
            }

            logger.debug(f"Retrieved scraped content for URL: {url}")
            return result

    except Exception as e:
        logger.error(f"Error retrieving scraped content for URL {url}: {str(e)}", exc_info=True)
        return None

def award_points_to_user(
    author_id: str,
    author_name: str,
    guild_id: str,
    points: int,
    counts_as_earned: bool = True
) -> bool:
    """
    Award points to a user, updating their balance and their lifetime total.

    Args:
        author_id (str): The Discord user ID
        author_name (str): The username
        guild_id (str): The Discord guild ID
        points (int): Number of points to award (must be 1-20)
        counts_as_earned (bool): Whether this credit is something the member
            earned. False for a refund — giving back points the member already
            earned once must not count them twice in lifetime_points.

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Validate author_id is present
        if not author_id or not author_id.strip():
            logger.error("Cannot award points: author_id is empty or None")
            return False

        # Validate points are positive (reject zero or negative)
        if points <= 0:
            logger.warning(f"Skipping point award for {author_name}: points={points} (must be > 0)")
            return False

        # Clamp points to maximum of 20 per award
        if points > 20:
            logger.warning(f"Clamping points for {author_name} from {points} to 20 (max per user per day)")
            points = 20

        with get_connection() as conn:
            cursor = conn.cursor()

            # Insert or update user points. total_points is the spendable
            # balance; lifetime_points is the running total of everything ever
            # earned and is never reduced, so it survives the member spending it.
            earned = points if counts_as_earned else 0
            cursor.execute(
                """
                INSERT INTO user_points (
                    author_id, author_name, guild_id, total_points, lifetime_points, last_updated
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(author_id, guild_id) DO UPDATE SET
                    total_points = total_points + ?,
                    lifetime_points = lifetime_points + ?,
                    author_name = ?,
                    last_updated = ?
                """,
                (
                    author_id,
                    author_name,
                    guild_id,
                    points,
                    earned,
                    datetime.now().isoformat(),
                    points,
                    earned,
                    author_name,
                    datetime.now().isoformat()
                )
            )

            conn.commit()

        if counts_as_earned:
            logger.info(f"Awarded {points} points to user {author_name} ({author_id}) in guild {guild_id}")
        else:
            logger.info(f"Refunded {points} points to user {author_name} ({author_id}) in guild {guild_id}")
        return True
    except Exception as e:
        logger.error(f"Error awarding points to user {author_id}: {str(e)}", exc_info=True)
        return False

def get_user_points(author_id: str, guild_id: str) -> int:
    """
    Get the total points for a specific user in a guild.

    Args:
        author_id (str): The Discord user ID
        guild_id (str): The Discord guild ID

    Returns:
        int: Total points for the user
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                "SELECT total_points FROM user_points WHERE author_id = ? AND guild_id = ?",
                (author_id, guild_id)
            )

            row = cursor.fetchone()
            if row:
                return row['total_points']
            return 0
    except Exception as e:
        logger.error(f"Error getting points for user {author_id}: {str(e)}", exc_info=True)
        return 0

def get_user_points_summary(author_id: str, guild_id: str) -> Dict[str, int]:
    """
    Get a user's spendable balance alongside everything they have ever earned.

    `points` is what they can spend now; `lifetime_points` is what they have
    earned in total, which spending never reduces; `spent` is the difference.

    Args:
        author_id (str): The Discord user ID
        guild_id (str): The Discord guild ID

    Returns:
        Dict[str, int]: {'points', 'lifetime_points', 'spent'}, all zero for an
        unknown user.
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                "SELECT total_points, lifetime_points FROM user_points WHERE author_id = ? AND guild_id = ?",
                (author_id, guild_id)
            )

            row = cursor.fetchone()
            if not row:
                return {'points': 0, 'lifetime_points': 0, 'spent': 0}
            points = row['total_points'] or 0
            # A balance above the lifetime total would mean the counter missed an
            # award; report the balance rather than a "spent" figure below zero.
            lifetime = max(row['lifetime_points'] or 0, points)
            return {'points': points, 'lifetime_points': lifetime, 'spent': lifetime - points}
    except Exception as e:
        logger.error(f"Error getting point summary for user {author_id}: {str(e)}", exc_info=True)
        return {'points': 0, 'lifetime_points': 0, 'spent': 0}

# How a board is ordered. "lifetime" is the default: a member who spends points
# on a colour or a GIF bypass should not slide down the board for it, or the
# ranking rewards hoarding. "spent" is the mirror image — who actually used them.
_LEADERBOARD_ORDERS = {
    "lifetime": "MAX(lifetime_points, total_points) DESC, total_points DESC",
    "balance": "total_points DESC, MAX(lifetime_points, total_points) DESC",
    "spent": (
        "(MAX(lifetime_points, total_points) - total_points) DESC, "
        "MAX(lifetime_points, total_points) DESC"
    ),
}


def get_leaderboard(guild_id: str, limit: int = 10, order_by: str = "lifetime") -> List[Dict[str, Any]]:
    """
    Get the top users by points in a guild.

    Args:
        guild_id (str): The Discord guild ID
        limit (int): Maximum number of users to return
        order_by (str): 'lifetime' (everything ever earned), 'balance' (what is
            spendable now) or 'spent' (how much has been spent)

    Returns:
        List[Dict[str, Any]]: List of users with their points
    """
    if order_by not in _LEADERBOARD_ORDERS:
        raise ValueError(f"Unknown leaderboard order: {order_by!r}")

    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            # Ranked on everything the member has earned, with the spendable
            # balance alongside it so a reader can tell a quiet member from one
            # who spent what they earned.
            cursor.execute(
                f"""
                SELECT author_id, author_name, total_points, lifetime_points, last_updated
                FROM user_points
                WHERE guild_id = ?
                ORDER BY {_LEADERBOARD_ORDERS[order_by]}
                LIMIT ?
                """,
                (guild_id, limit)
            )

            leaderboard = []
            for row in cursor.fetchall():
                total_points = row['total_points'] or 0
                lifetime_points = max(row['lifetime_points'] or 0, total_points)
                leaderboard.append({
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'total_points': total_points,
                    'lifetime_points': lifetime_points,
                    'spent': lifetime_points - total_points,
                    'last_updated': row['last_updated']
                })

        logger.info(f"Retrieved leaderboard ({order_by}) for guild {guild_id} with {len(leaderboard)} users")
        return leaderboard
    except Exception as e:
        logger.error(f"Error getting leaderboard for guild {guild_id}: {str(e)}", exc_info=True)
        return []


def get_recent_channel_summaries(days: int = 7, limit: int = 100) -> List[Dict[str, Any]]:
    """
    Get the most recent daily channel summaries.

    Args:
        days (int): How many days back to include, counted from today
        limit (int): Maximum number of summaries to return

    Returns:
        List[Dict[str, Any]]: Summaries, newest date first
    """
    try:
        cutoff = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')

        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT channel_id, channel_name, guild_id, date, summary_text,
                       message_count, active_users, created_at, metadata
                FROM channel_summaries
                WHERE date >= ?
                ORDER BY date DESC, created_at DESC
                LIMIT ?
                """,
                (cutoff, limit)
            )

            summaries = []
            for row in cursor.fetchall():
                summaries.append({
                    'channel_id': row['channel_id'],
                    'channel_name': row['channel_name'],
                    'guild_id': row['guild_id'],
                    'date': row['date'],
                    'summary_text': row['summary_text'],
                    'message_count': row['message_count'],
                    'active_users': row['active_users'],
                    'created_at': row['created_at'],
                    'automated': '"automated_daily"' in (row['metadata'] or '')
                })

        logger.info(f"Retrieved {len(summaries)} channel summaries from the last {days} days")
        return summaries
    except Exception as e:
        logger.error(f"Error getting recent channel summaries: {str(e)}", exc_info=True)
        return []


def get_user_engagement_metrics(
    guild_id: str,
    start_time: datetime,
    end_time: datetime
) -> Dict[str, Dict[str, Any]]:
    """
    Calculate engagement metrics for users based on replies to their messages.

    This helps identify users whose messages sparked discussions, even if they
    didn't post many messages themselves.

    Args:
        guild_id (str): The Discord guild ID
        start_time (datetime): Start of the time range
        end_time (datetime): End of the time range

    Returns:
        Dict[str, Dict[str, Any]]: Dictionary mapping author_id to engagement metrics:
            - author_name: The username
            - message_count: Number of messages they posted
            - replies_received: Number of replies their messages received
            - unique_repliers: Number of unique users who replied to them
            - replies_given: Number of replies they gave to other users' messages
            - mentions_received: Number of @mentions they received from others
            - mentions_given: Number of @mentions they gave to others
            - engagement_score: Calculated engagement score (replies weighted more than messages)
    """
    try:
        start_time_str = start_time.replace(tzinfo=None).isoformat()
        end_time_str = end_time.replace(tzinfo=None).isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()

            # Get all messages in the time range for this guild
            cursor.execute(
                """
                SELECT id, author_id, author_name, reply_to_message_id, content
                FROM messages
                WHERE guild_id = ?
                AND is_bot = 0
                AND is_command = 0
                AND (
                    datetime(created_at) BETWEEN datetime(?) AND datetime(?)
                    OR datetime(substr(created_at, 1, 19)) BETWEEN datetime(?) AND datetime(?)
                )
                """,
                (guild_id, start_time_str, end_time_str, start_time_str, end_time_str)
            )

            messages = cursor.fetchall()

            # Build a map of message_id -> author_id for messages in this time range
            # Also build author_id -> author_id map for mention detection
            message_authors = {}
            user_message_counts = {}
            user_names = {}
            author_id_set = set()  # All author IDs in this time range

            for row in messages:
                msg_id = row['id']
                author_id = row['author_id']
                author_name = row['author_name']

                message_authors[msg_id] = author_id
                user_message_counts[author_id] = user_message_counts.get(author_id, 0) + 1
                user_names[author_id] = author_name
                author_id_set.add(author_id)

            # Count replies to each user's messages
            # Also count @mentions as a form of engagement (when someone mentions another user)
            user_replies_received = {}  # author_id -> count of replies
            user_unique_repliers = {}   # author_id -> set of replier author_ids
            user_replies_given = {}     # author_id -> count of replies they gave to others
            user_mentions_received = {} # author_id -> count of @mentions they received
            user_mentions_given = {}    # author_id -> count of @mentions they gave

            # Regex to find Discord user mentions: <@user_id> or <@!user_id>
            import re
            mention_pattern = re.compile(r'<@!?(\d+)>')

            for row in messages:
                reply_to_id = row['reply_to_message_id']
                replier_id = row['author_id']
                content = row['content'] or ''

                # Track explicit replies
                # NOTE: We intentionally only count replies to messages that are also within
                # the current analysis time window (i.e., reply_to_id exists in message_authors).
                # This ensures engagement scoring focuses on conversations happening together
                # within the same period. Replies to very old messages (sent before the window)
                # don't represent ongoing engagement within the analysis period being scored.
                if reply_to_id and reply_to_id in message_authors:
                    original_author_id = message_authors[reply_to_id]

                    # Don't count self-replies
                    if original_author_id != replier_id:
                        user_replies_received[original_author_id] = \
                            user_replies_received.get(original_author_id, 0) + 1

                        if original_author_id not in user_unique_repliers:
                            user_unique_repliers[original_author_id] = set()
                        user_unique_repliers[original_author_id].add(replier_id)

                        # Track that this user gave a reply to someone else
                        user_replies_given[replier_id] = \
                            user_replies_given.get(replier_id, 0) + 1

                # Track @mentions as an additional engagement signal
                # This catches responses written without using the reply button
                mentioned_ids = mention_pattern.findall(content)
                for mentioned_id in mentioned_ids:
                    # Only count mentions of users who are active in this time period
                    # and don't count self-mentions
                    if mentioned_id in author_id_set and mentioned_id != replier_id:
                        user_mentions_received[mentioned_id] = \
                            user_mentions_received.get(mentioned_id, 0) + 1
                        user_mentions_given[replier_id] = \
                            user_mentions_given.get(replier_id, 0) + 1

            # Build the result with engagement scores
            result = {}
            all_author_ids = set(user_message_counts.keys())

            for author_id in all_author_ids:
                message_count = user_message_counts.get(author_id, 0)
                replies_received = user_replies_received.get(author_id, 0)
                unique_repliers = len(user_unique_repliers.get(author_id, set()))
                replies_given = user_replies_given.get(author_id, 0)
                mentions_received = user_mentions_received.get(author_id, 0)
                mentions_given = user_mentions_given.get(author_id, 0)

                # Engagement score formula:
                # - Each reply received is worth 3 points (shows their content sparked discussion)
                # - Each unique replier adds 2 bonus points (shows broad engagement)
                # - Each reply given to others is worth 2 points (shows they're helping others)
                # - Each @mention received is worth 2 points (someone addressed them directly)
                # - Each @mention given is worth 1 point (they're engaging with others)
                # - Each message sent is worth 1 point (baseline activity)
                # This rewards quality engagement over quantity
                engagement_score = (
                    (replies_received * 3) +
                    (unique_repliers * 2) +
                    (replies_given * 2) +
                    (mentions_received * 2) +
                    (mentions_given * 1) +
                    message_count
                )

                result[author_id] = {
                    'author_name': user_names.get(author_id, 'Unknown'),
                    'message_count': message_count,
                    'replies_received': replies_received,
                    'unique_repliers': unique_repliers,
                    'replies_given': replies_given,
                    'mentions_received': mentions_received,
                    'mentions_given': mentions_given,
                    'engagement_score': engagement_score
                }

            logger.info(f"Calculated engagement metrics for {len(result)} users in guild {guild_id}")
            return result

    except Exception as e:
        logger.error(f"Error calculating engagement metrics for guild {guild_id}: {str(e)}", exc_info=True)
        return {}


def store_daily_point_award(
    author_id: str,
    author_name: str,
    guild_id: str,
    date: datetime,
    points: int,
    reason: str
) -> bool:
    """
    Store a record of points awarded to a user on a specific date.

    Args:
        author_id (str): The Discord user ID
        author_name (str): The username
        guild_id (str): The Discord guild ID
        date (datetime): The date of the award
        points (int): Number of points awarded (must be 1-20)
        reason (str): Reason for the award

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Validate author_id is present
        if not author_id or not author_id.strip():
            logger.error("Cannot store daily point award: author_id is empty or None")
            return False

        # Validate points are within acceptable range (1-20)
        if points <= 0:
            logger.warning(f"Skipping award for {author_name}: points={points} (must be > 0)")
            return False

        if points > 20:
            logger.warning(f"Clamping points for {author_name} from {points} to 20 (max per user)")
            points = 20

        date_str = date.strftime('%Y-%m-%d')

        with get_connection() as conn:
            cursor = conn.cursor()

            # Check if award already exists for this user/guild/date
            cursor.execute(
                """
                SELECT points_awarded FROM daily_point_awards
                WHERE author_id = ? AND guild_id = ? AND date = ?
                """,
                (author_id, guild_id, date_str)
            )

            existing = cursor.fetchone()
            if existing:
                logger.warning(f"Points already awarded to {author_name} ({author_id}) on {date_str}. Skipping duplicate.")
                return False

            cursor.execute(
                """
                INSERT INTO daily_point_awards (
                    author_id, author_name, guild_id, date, points_awarded, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    author_id,
                    author_name,
                    guild_id,
                    date_str,
                    points,
                    reason,
                    datetime.now().isoformat()
                )
            )

            conn.commit()

        logger.info(f"Stored daily point award for {author_name} ({author_id}): {points} points for {reason}")
        return True
    except sqlite3.IntegrityError as e:
        # This handles the UNIQUE constraint violation as a backup
        logger.warning(f"Duplicate daily point award prevented for {author_name} ({author_id}) on {date.strftime('%Y-%m-%d')}: {str(e)}")
        return False
    except Exception as e:
        logger.error(f"Error storing daily point award: {str(e)}", exc_info=True)
        return False

def get_daily_point_awards(guild_id: str, date: datetime) -> List[Dict[str, Any]]:
    """
    Get all point awards for a specific date in a guild.

    Args:
        guild_id (str): The Discord guild ID
        date (datetime): The date to retrieve awards for

    Returns:
        List[Dict[str, Any]]: List of point awards for that date
    """
    try:
        date_str = date.strftime('%Y-%m-%d')

        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT author_id, author_name, points_awarded, reason, created_at
                FROM daily_point_awards
                WHERE guild_id = ? AND date = ?
                ORDER BY points_awarded DESC
                """,
                (guild_id, date_str)
            )

            awards = []
            for row in cursor.fetchall():
                awards.append({
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'points_awarded': row['points_awarded'],
                    'reason': row['reason'],
                    'created_at': row['created_at']
                })

        logger.info(f"Retrieved {len(awards)} point awards for guild {guild_id} on {date_str}")
        return awards
    except Exception as e:
        logger.error(f"Error getting daily point awards: {str(e)}", exc_info=True)
        return []


def search_messages_by_keywords(
    keywords: List[str],
    guild_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    hours: Optional[int] = None,
    limit: int = 50
) -> List[Dict[str, Any]]:
    """
    Search messages by keywords, optionally within a time range.

    Args:
        keywords: List of keywords to search for (uses OR matching)
        guild_id: Optional guild ID to filter by
        channel_id: Optional channel ID to filter by
        hours: Optional number of hours to look back (if None, no time filter applied)
        limit: Maximum number of messages to return (default: 50)

    Returns:
        List of messages matching the search criteria
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            # Build the query with keyword matching
            # Use LIKE for each keyword with OR logic
            keyword_conditions = []
            keyword_params = []

            for keyword in keywords:
                keyword_conditions.append("LOWER(content) LIKE ?")
                keyword_params.append(f"%{keyword.lower()}%")

            keyword_clause = " OR ".join(keyword_conditions)

            # Build the full query
            query = """
                SELECT
                    id, author_id, author_name, channel_id, channel_name,
                    guild_id, guild_name, content, created_at, is_bot, is_command,
                    scraped_url, scraped_content_summary, scraped_content_key_points,
                    image_descriptions
                FROM messages
                WHERE is_command = 0
                AND is_bot = 0
            """
            params = []

            # Add time filter only if hours is specified
            if hours is not None:
                end_time = datetime.now(timezone.utc)
                start_time = end_time - timedelta(hours=hours)
                start_time_str = start_time.replace(tzinfo=None).isoformat()
                end_time_str = end_time.replace(tzinfo=None).isoformat()
                query += """
                AND (
                    datetime(created_at) BETWEEN datetime(?) AND datetime(?)
                    OR datetime(substr(created_at, 1, 19)) BETWEEN datetime(?) AND datetime(?)
                )
                """
                params.extend([start_time_str, end_time_str, start_time_str, end_time_str])

            # Add keyword filter
            query += f" AND ({keyword_clause})"
            params.extend(keyword_params)

            # Add optional filters
            if guild_id:
                query += " AND guild_id = ?"
                params.append(guild_id)

            if channel_id:
                query += " AND channel_id = ?"
                params.append(channel_id)

            # Order by relevance (more recent first) and limit
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)

            cursor.execute(query, params)

            messages = []
            for row in cursor.fetchall():
                messages.append({
                    'id': row['id'],
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'channel_id': row['channel_id'],
                    'channel_name': row['channel_name'],
                    'guild_id': row['guild_id'],
                    'guild_name': row['guild_name'],
                    'content': row['content'],
                    'created_at': datetime.fromisoformat(row['created_at']),
                    'is_bot': bool(row['is_bot']),
                    'is_command': bool(row['is_command']),
                    'scraped_url': row['scraped_url'],
                    'scraped_content_summary': row['scraped_content_summary'],
                    'scraped_content_key_points': row['scraped_content_key_points'],
                    'image_descriptions': row['image_descriptions']
                })

        logger.info(f"Found {len(messages)} messages matching keywords: {keywords}")
        return messages

    except Exception as e:
        logger.error(f"Error searching messages by keywords: {str(e)}", exc_info=True)
        return []


def get_recent_messages_for_context(
    guild_id: str,
    channel_id: Optional[str] = None,
    hours: Optional[int] = None,
    limit: int = 100
) -> List[Dict[str, Any]]:
    """
    Get recent messages for providing context to the LLM.

    Args:
        guild_id: The guild ID to get messages from
        channel_id: Optional channel ID to filter by (if None, gets from all channels)
        hours: Optional number of hours to look back (if None, no time filter applied)
        limit: Maximum number of messages to return (default: 100)

    Returns:
        List of recent messages sorted by time (oldest first for conversation flow)
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            query = """
                SELECT
                    id, author_id, author_name, channel_id, channel_name,
                    guild_id, guild_name, content, created_at, is_bot, is_command,
                    scraped_url, scraped_content_summary, scraped_content_key_points,
                    image_descriptions
                FROM messages
                WHERE guild_id = ?
                AND is_command = 0
            """
            params = [guild_id]

            # Add time filter only if hours is specified
            if hours is not None:
                end_time = datetime.now(timezone.utc)
                start_time = end_time - timedelta(hours=hours)
                start_time_str = start_time.replace(tzinfo=None).isoformat()
                end_time_str = end_time.replace(tzinfo=None).isoformat()
                query += """
                AND (
                    datetime(created_at) BETWEEN datetime(?) AND datetime(?)
                    OR datetime(substr(created_at, 1, 19)) BETWEEN datetime(?) AND datetime(?)
                )
                """
                params.extend([start_time_str, end_time_str, start_time_str, end_time_str])

            if channel_id:
                query += " AND channel_id = ?"
                params.append(channel_id)

            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)

            cursor.execute(query, params)

            messages = []
            for row in cursor.fetchall():
                messages.append({
                    'id': row['id'],
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'channel_id': row['channel_id'],
                    'channel_name': row['channel_name'],
                    'guild_id': row['guild_id'],
                    'guild_name': row['guild_name'],
                    'content': row['content'],
                    'created_at': datetime.fromisoformat(row['created_at']),
                    'is_bot': bool(row['is_bot']),
                    'is_command': bool(row['is_command']),
                    'scraped_url': row['scraped_url'],
                    'scraped_content_summary': row['scraped_content_summary'],
                    'scraped_content_key_points': row['scraped_content_key_points'],
                    'image_descriptions': row['image_descriptions']
                })

        # Reverse to get chronological order (oldest first)
        messages.reverse()
        logger.info(f"Retrieved {len(messages)} recent messages for context in guild {guild_id}")
        return messages

    except Exception as e:
        logger.error(f"Error getting recent messages for context: {str(e)}", exc_info=True)
        return []


# ==================== User Role Colors Functions ====================

def set_user_role_color(
    author_id: str,
    author_name: str,
    guild_id: str,
    role_id: str,
    color_hex: str,
    color_name: str,
    points_per_day: int,
    free_change_started_at: Optional[str] = None
) -> bool:
    """
    Set or update a user's active role color.

    Args:
        author_id: The Discord user ID
        author_name: The username
        guild_id: The Discord guild ID
        role_id: The Discord role ID assigned to the user
        color_hex: The hex color code (e.g., "#FF5733")
        color_name: Human-readable color name
        points_per_day: Points to deduct per day
        free_change_started_at: ISO timestamp when the free weekly change was claimed (None if paid)

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        now = datetime.now(timezone.utc)
        today_str = now.strftime('%Y-%m-%d')

        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                INSERT INTO user_role_colors (
                    author_id, author_name, guild_id, role_id, color_hex,
                    color_name, points_per_day, free_change_started_at, started_at, last_charged_date, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(author_id, guild_id) DO UPDATE SET
                    author_name = ?,
                    role_id = ?,
                    color_hex = ?,
                    color_name = ?,
                    points_per_day = ?,
                    free_change_started_at = ?,
                    started_at = ?,
                    last_charged_date = ?
                """,
                (
                    author_id, author_name, guild_id, role_id, color_hex,
                    color_name, points_per_day, free_change_started_at, now.isoformat(), today_str, now.isoformat(),
                    author_name, role_id, color_hex, color_name, points_per_day,
                    free_change_started_at, now.isoformat(), today_str
                )
            )

            conn.commit()

        logger.info(f"Set role color {color_name} ({color_hex}) for user {author_name} ({author_id})")
        return True
    except Exception as e:
        logger.error(f"Error setting role color for user {author_id}: {str(e)}", exc_info=True)
        return False


def get_user_role_color(author_id: str, guild_id: str) -> Optional[Dict[str, Any]]:
    """
    Get a user's active role color.

    Args:
        author_id: The Discord user ID
        guild_id: The Discord guild ID

    Returns:
        Dict with role color info or None if not found
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT author_id, author_name, guild_id, role_id, color_hex,
                       color_name, points_per_day, free_change_started_at, started_at, last_charged_date, created_at
                FROM user_role_colors
                WHERE author_id = ? AND guild_id = ?
                """,
                (author_id, guild_id)
            )

            row = cursor.fetchone()
            if row:
                return {
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'guild_id': row['guild_id'],
                    'role_id': row['role_id'],
                    'color_hex': row['color_hex'],
                    'color_name': row['color_name'],
                    'points_per_day': row['points_per_day'],
                    'free_change_started_at': row['free_change_started_at'],
                    'started_at': row['started_at'],
                    'last_charged_date': row['last_charged_date'],
                    'created_at': row['created_at']
                }
            return None
    except Exception as e:
        logger.error(f"Error getting role color for user {author_id}: {str(e)}", exc_info=True)
        return None


def remove_user_role_color(author_id: str, guild_id: str) -> bool:
    """
    Remove a user's active role color.

    Args:
        author_id: The Discord user ID
        guild_id: The Discord guild ID

    Returns:
        bool: True if removed, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                "DELETE FROM user_role_colors WHERE author_id = ? AND guild_id = ?",
                (author_id, guild_id)
            )

            rows_affected = cursor.rowcount
            conn.commit()

        if rows_affected > 0:
            logger.info(f"Removed role color for user {author_id} in guild {guild_id}")
            return True
        return False
    except Exception as e:
        logger.error(f"Error removing role color for user {author_id}: {str(e)}", exc_info=True)
        return False


def get_all_active_role_colors(guild_id: str) -> List[Dict[str, Any]]:
    """
    Get all active role colors for a guild.

    Args:
        guild_id: The Discord guild ID

    Returns:
        List of role color records
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT author_id, author_name, guild_id, role_id, color_hex,
                       color_name, points_per_day, free_change_started_at, started_at, last_charged_date, created_at
                FROM user_role_colors
                WHERE guild_id = ?
                """,
                (guild_id,)
            )

            results = []
            for row in cursor.fetchall():
                results.append({
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                    'guild_id': row['guild_id'],
                    'role_id': row['role_id'],
                    'color_hex': row['color_hex'],
                    'color_name': row['color_name'],
                    'points_per_day': row['points_per_day'],
                    'free_change_started_at': row['free_change_started_at'],
                    'started_at': row['started_at'],
                    'last_charged_date': row['last_charged_date'],
                    'created_at': row['created_at']
                })

        logger.info(f"Retrieved {len(results)} active role colors for guild {guild_id}")
        return results
    except Exception as e:
        logger.error(f"Error getting active role colors for guild {guild_id}: {str(e)}", exc_info=True)
        return []


def update_role_color_last_charged(author_id: str, guild_id: str, date_str: str) -> bool:
    """
    Update the last charged date for a user's role color.

    Args:
        author_id: The Discord user ID
        guild_id: The Discord guild ID
        date_str: The date string (YYYY-MM-DD format)

    Returns:
        bool: True if updated, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                UPDATE user_role_colors
                SET last_charged_date = ?
                WHERE author_id = ? AND guild_id = ?
                """,
                (date_str, author_id, guild_id)
            )

            rows_affected = cursor.rowcount
            conn.commit()

        return rows_affected > 0
    except Exception as e:
        logger.error(f"Error updating last charged date for user {author_id}: {str(e)}", exc_info=True)
        return False


def can_use_free_role_color_change(author_id: str, guild_id: str, cooldown_days: int = 7) -> bool:
    """
    Check whether the user can claim a free role color change based on cooldown.

    Args:
        author_id: Discord user ID
        guild_id: Discord guild ID
        cooldown_days: Cooldown window in days

    Returns:
        bool: True if the user can use a free change now, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT last_free_change_at
                FROM role_color_free_changes
                WHERE author_id = ? AND guild_id = ?
                """,
                (author_id, guild_id)
            )
            row = cursor.fetchone()

        if not row:
            return True

        last_free_change = datetime.fromisoformat(row['last_free_change_at'])
        if last_free_change.tzinfo is None:
            last_free_change = last_free_change.replace(tzinfo=timezone.utc)

        next_available = last_free_change + timedelta(days=max(1, cooldown_days))
        return datetime.now(timezone.utc) >= next_available
    except Exception as e:
        logger.error(f"Error checking free role color change eligibility for user {author_id}: {str(e)}", exc_info=True)
        return False


def claim_free_role_color_change(author_id: str, guild_id: str, cooldown_days: int = 7) -> bool:
    """
    Atomically claim a free role color change if eligible.
    Checks cooldown and records usage in a single transaction to prevent
    concurrent calls from both getting a free change within the cooldown window.

    Args:
        author_id: Discord user ID
        guild_id: Discord guild ID
        cooldown_days: Cooldown window in days

    Returns:
        bool: True if claimed successfully, False if not eligible or error
    """
    claimed, _ = claim_free_role_color_change_with_rollback(author_id, guild_id, cooldown_days)
    return claimed


def claim_free_role_color_change_with_rollback(
    author_id: str, guild_id: str, cooldown_days: int = 7
) -> Tuple[bool, Optional[str]]:
    """
    Atomically claim a free role color change if eligible.
    Checks cooldown and records usage in a single transaction to prevent
    concurrent calls from both getting a free change within the cooldown window.

    Returns the previous last_free_change_at timestamp so callers can rollback
    on later failures (e.g. role creation / DB write) to avoid burning the
    cooldown when the color change does not fully succeed.

    Args:
        author_id: Discord user ID
        guild_id: Discord guild ID
        cooldown_days: Cooldown window in days

    Returns:
        Tuple[bool, Optional[str]]:
            (True, previous_timestamp) if claimed successfully.
            (False, None) if not eligible or error.
            previous_timestamp is the old last_free_change_at (or None if no
            prior record existed).
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")

            cursor.execute(
                """
                SELECT last_free_change_at
                FROM role_color_free_changes
                WHERE author_id = ? AND guild_id = ?
                """,
                (author_id, guild_id)
            )
            row = cursor.fetchone()

            previous_timestamp: Optional[str] = None
            if row:
                previous_timestamp = row['last_free_change_at']
                last_free_change = datetime.fromisoformat(previous_timestamp)
                if last_free_change.tzinfo is None:
                    last_free_change = last_free_change.replace(tzinfo=timezone.utc)
                next_available = last_free_change + timedelta(days=max(1, cooldown_days))
                if datetime.now(timezone.utc) < next_available:
                    conn.rollback()
                    return False, None

            cursor.execute(
                """
                INSERT INTO role_color_free_changes (author_id, guild_id, last_free_change_at, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(author_id, guild_id) DO UPDATE SET
                    last_free_change_at = excluded.last_free_change_at
                """,
                (author_id, guild_id, now, now)
            )
            conn.commit()
        return True, previous_timestamp
    except Exception as e:
        logger.error(f"Error claiming free role color change for user {author_id}: {str(e)}", exc_info=True)
        return False, None


def rollback_free_role_color_change(author_id: str, guild_id: str, previous_timestamp: Optional[str]) -> bool:
    """
    Rollback a previously claimed free role color change.

    If previous_timestamp is None the row did not exist before the claim,
    so we delete the newly inserted row.
    If previous_timestamp is set we restore it so the original cooldown
    remains intact.

    Args:
        author_id: Discord user ID
        guild_id: Discord guild ID
        previous_timestamp: The last_free_change_at value before the claim,
                            or None if there was no prior record.

    Returns:
        bool: True if rollback succeeded, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            if previous_timestamp is None:
                cursor.execute(
                    """
                    DELETE FROM role_color_free_changes
                    WHERE author_id = ? AND guild_id = ?
                    """,
                    (author_id, guild_id)
                )
            else:
                cursor.execute(
                    """
                    UPDATE role_color_free_changes
                    SET last_free_change_at = ?
                    WHERE author_id = ? AND guild_id = ?
                    """,
                    (previous_timestamp, author_id, guild_id)
                )
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error rolling back free role color change for user {author_id}: {str(e)}", exc_info=True)
        return False


def record_free_role_color_change(author_id: str, guild_id: str) -> bool:
    """
    Record usage of a free role color change for cooldown tracking.

    Args:
        author_id: Discord user ID
        guild_id: Discord guild ID

    Returns:
        bool: True if recorded successfully, False otherwise
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO role_color_free_changes (author_id, guild_id, last_free_change_at, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(author_id, guild_id) DO UPDATE SET
                    last_free_change_at = excluded.last_free_change_at
                """,
                (author_id, guild_id, now, now)
            )
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error recording free role color change for user {author_id}: {str(e)}", exc_info=True)
        return False


def deduct_user_points(author_id: str, guild_id: str, points: int) -> bool:
    """
    Deduct points from a user's total using atomic operation to prevent race conditions.

    Args:
        author_id: The Discord user ID
        guild_id: The Discord guild ID
        points: Number of points to deduct

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Validate points is positive
        if points <= 0:
            logger.warning(f"Cannot deduct non-positive points ({points}) from user {author_id}")
            return False

        with get_connection() as conn:
            cursor = conn.cursor()

            # Atomic update: only deduct if user has enough points
            # This prevents race conditions where multiple concurrent requests
            # could overdraft the user's points
            cursor.execute(
                """
                UPDATE user_points
                SET total_points = total_points - ?,
                    last_updated = ?
                WHERE author_id = ? AND guild_id = ? AND total_points >= ?
                """,
                (points, datetime.now().isoformat(), author_id, guild_id, points)
            )

            rows_affected = cursor.rowcount
            conn.commit()

        if rows_affected == 0:
            # Either user doesn't exist or has insufficient points
            logger.warning(f"Could not deduct {points} points from user {author_id} in guild {guild_id} (insufficient points or user not found)")
            return False

        logger.info(f"Deducted {points} points from user {author_id} in guild {guild_id}")
        return True
    except Exception as e:
        logger.error(f"Error deducting points from user {author_id}: {str(e)}", exc_info=True)
        return False


def get_all_guilds_with_role_colors() -> List[str]:
    """
    Get all guild IDs that have active role colors.

    Returns:
        List of guild IDs
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                "SELECT DISTINCT guild_id FROM user_role_colors"
            )

            return [row['guild_id'] for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error getting guilds with role colors: {str(e)}", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# frenbot access grants
#
# Append-only: one row per redemption. There is no "active" column because
# active access is simply MAX(expires_at) > now, which cannot go stale between
# sweeper passes. The `swept` flag exists only so the expiry sweeper does not
# re-hit the Discord API for users it has already handled.
# ---------------------------------------------------------------------------

def _parse_utc_timestamp(value: Optional[str]) -> Optional[datetime]:
    """
    Parse a stored ISO timestamp as an aware UTC datetime.

    Rows written by this module are aware UTC, but older/naive values are
    treated as UTC rather than local time (mirrors the role color parsing).
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def get_frenbot_access_expiry(author_id: str, guild_id: str) -> Optional[datetime]:
    """
    Get the furthest-out expiry for a user's frenbot access.

    Args:
        author_id: The Discord user ID
        guild_id: The Discord guild ID

    Returns:
        Aware UTC datetime of the latest expiry, or None if the user has never
        redeemed. May be in the past (expired).
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT MAX(expires_at) AS max_expires
                FROM frenbot_access_grants
                WHERE author_id = ? AND guild_id = ?
                """,
                (author_id, guild_id)
            )
            row = cursor.fetchone()
            return _parse_utc_timestamp(row['max_expires']) if row else None
    except Exception as e:
        logger.error(f"Error getting frenbot access expiry for {author_id}: {str(e)}", exc_info=True)
        return None


def record_frenbot_access_grant(
    author_id: str,
    author_name: str,
    guild_id: str,
    points_spent: int,
    hours: int
) -> Optional[Dict[str, Any]]:
    """
    Record a frenbot access redemption, stacking onto any active grant.

    The read of the current expiry and the insert happen inside a single
    BEGIN IMMEDIATE transaction so two concurrent redemptions cannot both
    stack onto the same base timestamp (lost update).

    New expiry = max(now, current_max_expiry) + hours. An expired grant that
    the sweeper has not yet processed correctly stacks from `now`, not from
    the stale past expiry.

    Args:
        author_id: The Discord user ID
        author_name: The username
        guild_id: The Discord guild ID
        points_spent: Points charged for this redemption (recorded as positive)
        hours: Hours of access granted

    Returns:
        Dict with 'expires_at' (aware UTC datetime) and 'stacked' (bool), or
        None on failure.
    """
    try:
        now = datetime.now(timezone.utc)

        conn = get_connection()
        try:
            # BEGIN IMMEDIATE takes the write lock up front so the SELECT below
            # cannot be interleaved with another redemption's INSERT.
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT MAX(expires_at) AS max_expires
                FROM frenbot_access_grants
                WHERE author_id = ? AND guild_id = ?
                """,
                (author_id, guild_id)
            )
            row = cursor.fetchone()
            current_expiry = _parse_utc_timestamp(row['max_expires']) if row else None

            stacked = bool(current_expiry and current_expiry > now)
            base = current_expiry if stacked else now
            new_expiry = base + timedelta(hours=hours)

            cursor.execute(
                """
                INSERT INTO frenbot_access_grants (
                    author_id, author_name, guild_id, points_spent,
                    hours_granted, granted_at, expires_at, swept
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    author_id,
                    author_name,
                    guild_id,
                    points_spent,
                    hours,
                    now.isoformat(),
                    new_expiry.isoformat(),
                )
            )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        logger.info(
            f"Recorded frenbot access grant for {author_name} ({author_id}) in guild {guild_id}: "
            f"{points_spent} points, +{hours}h, expires {new_expiry.isoformat()} (stacked={stacked})"
        )
        return {'expires_at': new_expiry, 'stacked': stacked}
    except Exception as e:
        logger.error(f"Error recording frenbot access grant for {author_id}: {str(e)}", exc_info=True)
        return None


def get_expired_frenbot_access_users() -> List[Dict[str, str]]:
    """
    Get users whose frenbot access has lapsed and not yet been swept.

    A user is returned only when every one of their grants has expired, so
    stacked access is never revoked early.

    Returns:
        List of dicts with 'author_id', 'author_name' and 'guild_id'.
    """
    try:
        now_iso = datetime.now(timezone.utc).isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT guild_id, author_id, MAX(author_name) AS author_name
                FROM frenbot_access_grants
                WHERE swept = 0
                GROUP BY guild_id, author_id
                HAVING MAX(expires_at) <= ?
                """,
                (now_iso,)
            )
            return [
                {
                    'guild_id': row['guild_id'],
                    'author_id': row['author_id'],
                    'author_name': row['author_name'],
                }
                for row in cursor.fetchall()
            ]
    except Exception as e:
        logger.error(f"Error getting expired frenbot access users: {str(e)}", exc_info=True)
        return []


def mark_frenbot_access_swept(author_id: str, guild_id: str) -> bool:
    """
    Mark a user's expired frenbot grants as swept.

    Only rows that have actually expired are marked, so a redemption landing
    mid-sweep is not silently discarded.

    Args:
        author_id: The Discord user ID
        guild_id: The Discord guild ID

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        now_iso = datetime.now(timezone.utc).isoformat()

        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE frenbot_access_grants
                SET swept = 1
                WHERE author_id = ? AND guild_id = ? AND swept = 0 AND expires_at <= ?
                """,
                (author_id, guild_id, now_iso)
            )
            rows_affected = cursor.rowcount
            conn.commit()

        logger.debug(f"Marked {rows_affected} frenbot grant row(s) swept for {author_id} in guild {guild_id}")
        return True
    except Exception as e:
        logger.error(f"Error marking frenbot access swept for {author_id}: {str(e)}", exc_info=True)
        return False


# =============================================================================
# HONEYPOT TRAP
#
# Supporting tables and queries for honeypot_handler.py. Registrations live in
# `honeypot_channels`, every scored hit lands in `honeypot_hits` (enforced or
# not), and `member_first_seen` keeps the one durable per-member fact the trap
# needs: whether this account has ever spoken in this guild. The messages table
# cannot answer that because the daily summary task prunes it to ~24h.
# =============================================================================

def add_honeypot_channel(
    channel_id: str,
    channel_name: str,
    guild_id: str,
    guild_name: Optional[str],
    created_by_id: str,
    created_by_name: str
) -> bool:
    """
    Register a channel as a honeypot.

    Args:
        channel_id (str): The Discord channel ID
        channel_name (str): The channel name
        guild_id (str): The Discord guild ID
        guild_name (Optional[str]): The guild name
        created_by_id (str): The ID of the moderator who registered it
        created_by_name (str): The name of that moderator

    Returns:
        bool: True if the channel is registered, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO honeypot_channels (
                    channel_id, channel_name, guild_id, guild_name,
                    created_at, created_by_id, created_by_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, guild_id) DO UPDATE SET
                    channel_name = excluded.channel_name
                """,
                (
                    channel_id,
                    channel_name,
                    guild_id,
                    guild_name,
                    datetime.now(timezone.utc).isoformat(),
                    created_by_id,
                    created_by_name
                )
            )
            conn.commit()
        logger.info(f"Registered honeypot channel {channel_name} ({channel_id}) in guild {guild_id}")
        return True
    except Exception as e:
        logger.error(f"Error registering honeypot channel {channel_id}: {str(e)}", exc_info=True)
        return False


def remove_honeypot_channel(channel_id: str, guild_id: str) -> bool:
    """
    Remove a channel's honeypot status.

    Args:
        channel_id (str): The Discord channel ID
        guild_id (str): The Discord guild ID

    Returns:
        bool: True if a registration was removed, False if there was none
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM honeypot_channels WHERE channel_id = ? AND guild_id = ?",
                (channel_id, guild_id)
            )
            rows_affected = cursor.rowcount
            conn.commit()
        if rows_affected:
            logger.info(f"Removed honeypot channel {channel_id} from guild {guild_id}")
        return bool(rows_affected)
    except Exception as e:
        logger.error(f"Error removing honeypot channel {channel_id}: {str(e)}", exc_info=True)
        return False


def is_honeypot_channel(channel_id: str, guild_id: str) -> bool:
    """
    Check whether a channel is registered as a honeypot in a guild.

    Args:
        channel_id (str): The Discord channel ID
        guild_id (str): The Discord guild ID

    Returns:
        bool: True if the channel is a honeypot, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM honeypot_channels WHERE channel_id = ? AND guild_id = ? LIMIT 1",
                (channel_id, guild_id)
            )
            return cursor.fetchone() is not None
    except Exception as e:
        logger.error(f"Error checking honeypot status for channel {channel_id}: {str(e)}", exc_info=True)
        return False


def get_honeypot_channels_for_guild(guild_id: str) -> List[Dict[str, Any]]:
    """
    List the honeypot channels registered in a guild.

    Args:
        guild_id (str): The Discord guild ID

    Returns:
        List[Dict[str, Any]]: Registration rows, oldest first
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT channel_id, channel_name, guild_id, guild_name,
                       created_at, created_by_id, created_by_name
                FROM honeypot_channels
                WHERE guild_id = ?
                ORDER BY created_at ASC
                """,
                (guild_id,)
            )
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error listing honeypot channels for guild {guild_id}: {str(e)}", exc_info=True)
        return []


def record_honeypot_hit(
    user_id: str,
    user_name: str,
    channel_id: str,
    channel_name: str,
    guild_id: str,
    score: int,
    action: str,
    enforced: bool,
    reasons: str,
    content: str
) -> bool:
    """
    Record a honeypot hit for review.

    Rows are written whether or not the action was enforced, so a dry run still
    leaves evidence for tuning the thresholds.

    Args:
        user_id (str): The Discord user ID that triggered the trap
        user_name (str): The username at the time of the hit
        channel_id (str): The honeypot channel ID
        channel_name (str): The honeypot channel name
        guild_id (str): The Discord guild ID
        score (int): The computed suspicion score
        action (str): The action that was decided ('ban', 'timeout', 'log')
        enforced (bool): Whether the action was actually applied
        reasons (str): Human-readable signal summary
        content (str): The triggering message content

    Returns:
        bool: True if the hit was recorded, False otherwise
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO honeypot_hits (
                    user_id, user_name, channel_id, channel_name, guild_id,
                    score, action, enforced, reasons, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    user_name,
                    channel_id,
                    channel_name,
                    guild_id,
                    int(score),
                    action,
                    1 if enforced else 0,
                    reasons,
                    (content or "")[:2000],
                    datetime.now(timezone.utc).isoformat()
                )
            )
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error recording honeypot hit for {user_id}: {str(e)}", exc_info=True)
        return False


def get_recent_honeypot_hits(guild_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    """
    Most recent honeypot hits in a guild.

    Args:
        guild_id (str): The Discord guild ID
        limit (int): Maximum number of rows to return

    Returns:
        List[Dict[str, Any]]: Hit rows, newest first
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT user_id, user_name, channel_id, channel_name, score,
                       action, enforced, reasons, content, created_at
                FROM honeypot_hits
                WHERE guild_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (guild_id, int(limit))
            )
            return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error listing honeypot hits for guild {guild_id}: {str(e)}", exc_info=True)
        return []


def count_honeypot_hits(user_id: str, guild_id: str) -> int:
    """
    Number of honeypot hits recorded against a user in a guild.

    Used to tell a first strike from a repeat offender: a ban requires either a
    prior recorded hit or several independent primary signals.

    Args:
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID

    Returns:
        int: Hit count, 0 when unknown
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM honeypot_hits WHERE user_id = ? AND guild_id = ?",
                (user_id, guild_id)
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0
    except Exception as e:
        logger.error(f"Error counting honeypot hits for {user_id}: {str(e)}", exc_info=True)
        return 0


def record_member_join(
    user_id: str,
    guild_id: str,
    user_name: str,
    joined_at: Optional[datetime] = None
) -> bool:
    """
    Record that a member joined the guild. Idempotent: an existing row is kept.

    Args:
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID
        user_name (str): The username at join time
        joined_at (Optional[datetime]): When they joined, defaults to now

    Returns:
        bool: True if the row exists after the call, False on error
    """
    try:
        timestamp = (joined_at or datetime.now(timezone.utc)).replace(tzinfo=None).isoformat()
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO member_first_seen (user_id, guild_id, user_name, joined_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, guild_id) DO NOTHING
                """,
                (
                    user_id,
                    guild_id,
                    user_name,
                    timestamp,
                    datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                )
            )
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error recording member join for {user_id}: {str(e)}", exc_info=True)
        return False


def _touch_member_activity_cursor(
    cursor: sqlite3.Cursor,
    user_id: str,
    guild_id: str,
    user_name: str,
    timestamp_iso: str
) -> None:
    """
    Upsert a member's durable activity row using an existing cursor/transaction.

    The caller owns the commit. Used by store_message so the counter costs no
    extra connection on the per-message path.

    Args:
        cursor (sqlite3.Cursor): Cursor inside an open transaction
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID
        user_name (str): The username at the time of the message
        timestamp_iso (str): Message time, naive UTC ISO format
    """
    cursor.execute(
        """
        INSERT INTO member_first_seen (
            user_id, guild_id, user_name, first_message_at, message_count, created_at
        ) VALUES (?, ?, ?, ?, 1, ?)
        ON CONFLICT(user_id, guild_id) DO UPDATE SET
            message_count = member_first_seen.message_count + 1,
            first_message_at = COALESCE(member_first_seen.first_message_at, excluded.first_message_at),
            user_name = excluded.user_name
        """,
        (
            user_id,
            guild_id,
            user_name,
            timestamp_iso,
            datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        )
    )


def touch_member_activity(
    user_id: str,
    guild_id: str,
    user_name: str,
    at: Optional[datetime] = None
) -> bool:
    """
    Count a message against a member's durable activity record.

    Creates the row if the member was never seen joining (the bot was offline, or
    they predate this feature) and sets `first_message_at` only once.

    Args:
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID
        user_name (str): The username at the time of the message
        at (Optional[datetime]): Message time, defaults to now

    Returns:
        bool: True if the counter was updated, False on error
    """
    try:
        timestamp = (at or datetime.now(timezone.utc)).replace(tzinfo=None).isoformat()
        with get_connection() as conn:
            cursor = conn.cursor()
            _touch_member_activity_cursor(cursor, user_id, guild_id, user_name, timestamp)
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error updating member activity for {user_id}: {str(e)}", exc_info=True)
        return False


def get_member_activity(user_id: str, guild_id: str) -> Optional[Dict[str, Any]]:
    """
    Durable activity record for one member.

    Args:
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID

    Returns:
        Optional[Dict[str, Any]]: Keys joined_at, first_message_at and
        message_count, or None when the member has never been recorded.
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT joined_at, first_message_at, message_count
                FROM member_first_seen
                WHERE user_id = ? AND guild_id = ?
                """,
                (user_id, guild_id)
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {
                'joined_at': row['joined_at'],
                'first_message_at': row['first_message_at'],
                'message_count': row['message_count'] or 0
            }
    except Exception as e:
        logger.error(f"Error reading member activity for {user_id}: {str(e)}", exc_info=True)
        return None


def get_recent_channel_ids(
    user_id: str,
    guild_id: str,
    seconds: int = 60
) -> List[str]:
    """
    Distinct channels an author posted in recently, for blast detection.

    Bounded by the messages table's retention (~24h), which is far longer than
    any blast window, so it is sufficient for this purpose.

    Args:
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID
        seconds (int): How far back to look

    Returns:
        List[str]: Distinct channel IDs
    """
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=int(seconds))).replace(tzinfo=None)
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT channel_id FROM messages
                WHERE author_id = ? AND guild_id = ? AND created_at >= ?
                """,
                (user_id, guild_id, cutoff.isoformat())
            )
            return [row['channel_id'] for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error reading recent channels for {user_id}: {str(e)}", exc_info=True)
        return []


def get_recent_message_ids(
    user_id: str,
    guild_id: str,
    seconds: int = 300,
) -> List[Dict]:
    """
    Recent messages from an author, for deleting a blast after a timeout.

    Returns ``{message_id, channel_id}`` dicts. Bounded by the messages table's
    retention; the caller passes a window covering both blast triggers.
    """
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=int(seconds))).replace(tzinfo=None)
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id AS message_id, channel_id FROM messages
                WHERE author_id = ? AND guild_id = ? AND created_at >= ?
                """,
                (user_id, guild_id, cutoff.isoformat())
            )
            return [
                {"message_id": row["message_id"], "channel_id": row["channel_id"]}
                for row in cursor.fetchall()
            ]
    except Exception as e:
        logger.error(f"Error reading recent messages for {user_id}: {str(e)}", exc_info=True)
        return []


def get_recent_duplicate_channels(
    user_id: str,
    guild_id: str,
    normalized_content: str,
    minutes: int = 5
) -> List[str]:
    """
    Channels where this author posted the same content recently.

    Comparison is on a normalized form (lowercased, whitespace collapsed) so
    trivial edits don't defeat it. Empty content matches nothing: identical
    one-word replies are not evidence of a blast.

    Args:
        user_id (str): The Discord user ID
        guild_id (str): The Discord guild ID
        normalized_content (str): Normalized content to match
        minutes (int): How far back to look

    Returns:
        List[str]: Distinct channel IDs
    """
    if not normalized_content:
        return []
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=int(minutes))).replace(tzinfo=None)
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT channel_id, content FROM messages
                WHERE author_id = ? AND guild_id = ? AND created_at >= ?
                """,
                (user_id, guild_id, cutoff.isoformat())
            )
            matches: List[str] = []
            for row in cursor.fetchall():
                # Normalize here rather than in SQL: whitespace collapsing has no
                # clean SQLite equivalent and the row count is small.
                candidate = " ".join((row['content'] or "").split()).lower()
                if candidate and candidate == normalized_content:
                    if row['channel_id'] not in matches:
                        matches.append(row['channel_id'])
            return matches
    except Exception as e:
        logger.error(f"Error reading duplicate content for {user_id}: {str(e)}", exc_info=True)
        return []


# =============================================================================
# PROMO-ONLY HISTORY
#
# One durable row per message so promo_only.py can answer "is every message
# this member has posted promotional?" after the messages table is pruned.
# =============================================================================

def record_promo_message(
    user_id: str,
    guild_id: str,
    message_id: str,
    content: str,
    is_promo: bool,
) -> bool:
    """
    Remember one message for the promo-only check.

    Inserting the same message id twice is a no-op, so a retried handler does
    not double-count.

    Returns:
        bool: True if the row was written or already present, False on error.
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO promo_messages (
                    message_id, user_id, guild_id, is_promo, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    is_promo = excluded.is_promo,
                    content = excluded.content
                WHERE promo_messages.is_promo != excluded.is_promo
                   OR promo_messages.content != excluded.content
                """,
                (
                    message_id,
                    user_id,
                    guild_id,
                    1 if is_promo else 0,
                    content,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Error recording promo message {message_id}: {str(e)}", exc_info=True)
        return False


def promo_message_exists(message_id: str) -> bool:
    """True when this message id is already in the promo record."""
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM promo_messages WHERE message_id = ?",
                (message_id,),
            )
            return cursor.fetchone() is not None
    except Exception as e:
        logger.error(f"Error reading promo message {message_id}: {str(e)}", exc_info=True)
        return False


def promo_message_counts(user_id: str, guild_id: str) -> Dict[str, int]:
    """
    How many messages this member has stored, and how many of them are promo.

    Returns {'total': 0, 'promo': 0} when the member has no rows or the read
    fails. A failed read must not look like an all-promo history.
    """
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT COUNT(*) AS total, COALESCE(SUM(is_promo), 0) AS promo
                FROM promo_messages
                WHERE user_id = ? AND guild_id = ?
                  AND content IS NOT NULL AND TRIM(content) != ''
                """,
                (user_id, guild_id),
            )
            row = cursor.fetchone()
        return {"total": int(row["total"]), "promo": int(row["promo"])}
    except Exception as e:
        logger.error(f"Error counting promo messages for {user_id}: {str(e)}", exc_info=True)
        return {"total": 0, "promo": 0}


def promo_history_loaded(user_id: str, guild_id: str) -> bool:
    """True once this member's older messages have been copied in."""
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM promo_history_loads WHERE user_id = ? AND guild_id = ?",
                (user_id, guild_id),
            )
            return cursor.fetchone() is not None
    except Exception as e:
        logger.error(f"Error reading promo history load for {user_id}: {str(e)}", exc_info=True)
        return False


def mark_promo_history_loaded(user_id: str, guild_id: str) -> None:
    """Remember that this member's older messages were copied in."""
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO promo_history_loads (user_id, guild_id, loaded_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, guild_id) DO NOTHING
                """,
                (user_id, guild_id, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
    except Exception as e:
        logger.error(f"Error marking promo history loaded for {user_id}: {str(e)}", exc_info=True)
