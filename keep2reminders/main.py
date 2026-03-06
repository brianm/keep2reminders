"""
keep2reminders — bidirectional sync daemon for Google Keep ↔ Apple Reminders
"""

import argparse
import asyncio
import getpass
import logging
import sys
from pathlib import Path

from .config import Config, load_config
from .keep_client import KeepClient
from .reminders_client import RemindersClient
from .sync_engine import SyncEngine


def setup_logging(debug: bool = False) -> None:
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        level=level,
        stream=sys.stderr,
    )


def do_setup(email: str | None = None) -> None:
    """Interactive first-run credential setup using browser-based OAuth token."""
    print("keep2reminders setup")
    print("--------------------")

    if not email:
        email = input("Google email: ").strip()
    else:
        print(f"Google email: {email}")

    if not email:
        print("Error: email cannot be empty", file=sys.stderr)
        sys.exit(1)

    print()
    print("To authenticate, you need a one-time OAuth token from Google.")
    print()
    print("Steps:")
    print("  1. Open this URL in your browser:")
    print("       https://accounts.google.com/EmbeddedSetup")
    print(f"  2. Log in as {email}")
    print('  3. Click "I agree" (the page may spin indefinitely — that\'s OK)')
    print("  4. Open browser DevTools → Application (Chrome) or Storage (Firefox)")
    print("       → Cookies → accounts.google.com")
    print('  5. Copy the value of the "oauth_token" cookie')
    print()

    oauth_token = input("Paste oauth_token cookie value: ").strip()
    if not oauth_token:
        print("Error: token cannot be empty", file=sys.stderr)
        sys.exit(1)

    keep = KeepClient(email)
    print("Testing connection to Google Keep...", end=" ", flush=True)
    try:
        keep.login_with_oauth_token(oauth_token)
        keep.sync()
        print("OK")
    except ValueError as e:
        print(f"FAILED\n\nError: {e}", file=sys.stderr)
        print("\nMake sure you copied the 'oauth_token' cookie (not a different one).", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"FAILED\n\nError: {e}", file=sys.stderr)
        sys.exit(1)

    print()
    print(f"Credentials saved to ~/.config/keep2reminders/credentials.json")
    print("Run 'brew services start brianm/tools/keep2reminders' to start the daemon.")


async def run_daemon(config: Config, debug: bool = False) -> None:
    logger = logging.getLogger(__name__)

    # Initialise clients
    keep = KeepClient(config.google_email)
    reminders = RemindersClient()

    # Load credentials from Keychain
    if not keep.resume():
        print(
            "Error: No credentials found. Run 'keep2reminders --setup' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Request Reminders access (may prompt user)
    reminders.request_access()

    # Initial Keep sync to fetch current state
    logger.info("Fetching initial Keep state...")
    keep.sync()

    engine = SyncEngine(keep, reminders)

    # Run initial sync for all pairs
    for pair in config.sync_pairs:
        try:
            engine.initial_sync(pair)
        except Exception:
            logger.exception("Error during initial sync for pair %r / %r",
                             pair.keep_note, pair.reminders_list)

    # Push any changes from Keep after initial sync
    logger.info("Pushing initial Keep state to server...")
    keep.sync()

    logger.info(
        "Daemon started. Polling Keep and Reminders every %ds.",
        config.keep_poll_interval,
    )

    # Main polling loop — checks both Keep and Reminders each cycle
    while True:
        await asyncio.sleep(config.keep_poll_interval)
        try:
            # Check Reminders for changes first
            for pair in config.sync_pairs:
                engine.on_reminders_changed(pair)
        except Exception:
            logger.exception("Error polling Reminders")
        try:
            # Then sync Keep and push any Keep-side changes
            keep.sync()
            for pair in config.sync_pairs:
                engine.on_keep_polled(pair)
            keep.sync()
        except Exception:
            logger.exception("Error during Keep poll")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bidirectional sync between Google Keep and Apple Reminders",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Interactive first-run credential setup",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help="Path to config.toml (default: ~/.config/keep2reminders/config.toml)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    setup_logging(debug=args.debug)

    if args.setup:
        # Try to read email from config if it exists, but don't require it
        email = None
        try:
            config = load_config(args.config)
            email = config.google_email
        except (FileNotFoundError, ValueError):
            pass
        do_setup(email)
        return

    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        asyncio.run(run_daemon(config, debug=args.debug))
    except KeyboardInterrupt:
        print("\nShutting down.", file=sys.stderr)


if __name__ == "__main__":
    main()
