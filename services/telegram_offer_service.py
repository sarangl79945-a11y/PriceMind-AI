"""Read recent offers from the public LootScanner Telegram channel."""

import asyncio
import getpass
import os
import re
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    AuthKeyUnregisteredError,
    ChannelInvalidError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    RPCError,
    SessionPasswordNeededError,
)
from database import get_db_connection
from services.telegram_offer_parser import parse_messages
from services.telegram_offer_storage import save_message_offers


SESSION_PATH = PROJECT_DIR / "telegram_offer_session"
CHANNEL = "@lootscanner"


def ingest_messages(connection, messages):
    """Parse and idempotently store an already-fetched message collection."""
    parsed_offers = parse_messages(messages)
    save_message_offers(connection, parsed_offers)
    return parsed_offers


def _message_links(message):
    """Return visible URLs and URLs embedded in Telegram text entities."""
    links = set(re.findall(r"https?://\S+", message.message or ""))
    for entity in message.entities or []:
        url = getattr(entity, "url", None)
        if url:
            links.add(url)
    return sorted(links)


async def fetch_latest_offers():
    load_dotenv(PROJECT_DIR / ".env")
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        print("Telegram credentials are missing. Set TELEGRAM_API_ID and TELEGRAM_API_HASH in the project .env file.")
        return
    try:
        api_id = int(api_id)
    except ValueError:
        print("TELEGRAM_API_ID must be a number. Check the project .env file.")
        return

    client = TelegramClient(str(SESSION_PATH), api_id, api_hash)
    try:
        await client.connect()

        # Telethon stores authorization in SESSION_PATH, so later runs reuse it.
        if not await client.is_user_authorized():
            print("Sign in to Telegram to authorize this local session.")
            print("At the phone number prompt, enter your number with its country code.")
            phone = input("Telegram phone number: ").strip()

            await client.send_code_request(phone)
            print("Telegram sent a verification code to your account.")
            print("Enter the latest code below. The code is used only to sign in.")
            code = input("Telegram verification code: ").strip()

            try:
                await client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                print("Two-step verification is enabled for this Telegram account.")
                print("Enter your Telegram password; it will not be displayed.")
                password = getpass.getpass("Telegram 2-step verification password: ")
                await client.sign_in(password=password)

        if not await client.is_user_authorized():
            print("Telegram authorization did not complete. Please try again.")
            return

        channel = await client.get_entity(CHANNEL)
        messages = await client.get_messages(channel, limit=10)

        if not messages:
            print(f"No messages were returned from {CHANNEL}.")
            return

        connection = get_db_connection()
        try:
            parsed_offers = ingest_messages(connection, messages)
            print(f"Stored or updated {len(parsed_offers)} Telegram offer(s).")
        finally:
            connection.close()

        for message in messages:
            print(f"Message ID: {message.id}")
            print(f"Message date: {message.date}")
            print(f"Offer message:\n{message.message or '[No text]'}")
            print(f"Contains product image: {'Yes' if message.photo else 'No'}")
            links = _message_links(message)
            print("Available message links:")
            if links:
                for link in links:
                    print(f"  {link}")
            else:
                print("  None")
            print("-" * 60)
    except AuthKeyUnregisteredError:
        print("Telegram rejected the saved session. Sign in again to create a new authorized session.")
    except PhoneNumberInvalidError:
        print("Telegram rejected the phone number. Include the country code and try again.")
    except PhoneCodeInvalidError:
        print("Telegram rejected the verification code. Run the script again and enter the latest code.")
    except PhoneCodeExpiredError:
        print("The Telegram verification code expired. Run the script again to request a new code.")
    except (SessionPasswordNeededError, PasswordHashInvalidError):
        print("Telegram two-step verification failed. Check the password and try again.")
    except FloodWaitError as exc:
        print(f"Telegram rate limited the request. Retry after {exc.seconds} seconds.")
    except (ChannelInvalidError, ValueError) as exc:
        print(f"Could not access {CHANNEL} ({type(exc).__name__}).")
    except RPCError as exc:
        print(f"Telegram API error ({type(exc).__name__}). Check channel access and try again.")
    except OSError as exc:
        print(f"Could not connect to Telegram ({type(exc).__name__}).")
    except (EOFError, KeyboardInterrupt):
        print("Telegram sign-in was cancelled before it completed.")
    except Exception as exc:
        print(f"Unexpected Telegram connection error ({type(exc).__name__}).")
    finally:
        if client.is_connected():
            await client.disconnect()


if __name__ == "__main__":
    asyncio.run(fetch_latest_offers())
