#!/usr/bin/env python3
"""
Pattern Project - Main Entry Point
AI Companion System with persistent memory and agency

Usage:
    python main.py           # Run in web UI mode (browser) - default
    python main.py --cli     # Run in CLI mode (console)
    python main.py -c        # Short form for CLI mode
    python main.py --dev     # Enable dev mode (debug tools in web UI)
    python main.py -d        # Short form for dev mode
    python main.py --dev -c  # Dev mode in CLI
"""

import os
import sys
import time
import signal
import threading
import argparse
from typing import Optional
from pathlib import Path

# Force UTF-8 output. Log lines carry emoji and box characters, and when
# output is not an interactive console (a service, a scheduled task, a
# redirect to a file) Windows defaults to a legacy code page that cannot
# encode them, which would crash startup on the first log line.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# Ensure we can import from project root
sys.path.insert(0, str(Path(__file__).parent))

import config
from core.logger import (
    setup_logging,
    log_startup_banner,
    log_section,
    log_subsection,
    log_success,
    log_warning,
    log_error,
    log_info,
    log_ready,
)
from core.database import init_database
from core.embeddings import (
    load_embedding_model,
    get_model_info,
    verify_embedding_model_pin,
    unload_embedding_model,
)
from core.temporal import init_temporal_tracker
from concurrency.locks import init_lock_manager, get_lock_manager
from llm.router import init_llm_router, get_llm_router
from memory.conversation import init_conversation_manager
from memory.vector_store import init_vector_store
from memory.extractor import init_memory_extractor
from interface.cli import init_cli, get_cli
from agency.pulse_schedule import init_pulse_scheduler, get_pulse_scheduler
from prompt_builder import init_prompt_builder


# Global shutdown event
_shutdown_event = threading.Event()


def signal_handler(signum, frame):
    """Handle shutdown signals gracefully."""
    print()  # New line after ^C
    log_warning("Shutdown signal received...")
    _shutdown_event.set()


def initialize_system() -> bool:
    """
    Initialize all system components.

    Returns:
        True if successful, False otherwise
    """
    # Setup logging first
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    setup_logging(
        log_file_path=config.DIAGNOSTIC_LOG_PATH,
        level=config.LOG_LEVEL,
        log_to_file=config.LOG_TO_FILE,
        log_to_console=config.LOG_TO_CONSOLE
    )

    # Print startup banner
    log_startup_banner(config.VERSION, config.PROJECT_NAME)

    # Initialize database
    if not init_database(
        db_path=config.DATABASE_PATH,
        busy_timeout_ms=config.DB_BUSY_TIMEOUT_MS
    ):
        log_error("Failed to initialize database")
        return False

    # Load embedding model (this can take a while)
    # System can run in degraded mode without embeddings (no semantic search)
    embedding_loaded = load_embedding_model(config.EMBEDDING_MODEL)
    if embedding_loaded and not verify_embedding_model_pin():
        # The store's embeddings and similarity thresholds belong to the
        # pinned model's metric space — degraded mode beats corrupting it.
        unload_embedding_model()
        embedding_loaded = False
    if not embedding_loaded:
        log_warning("=" * 60)
        log_warning("RUNNING IN DEGRADED MODE - Semantic memory disabled")
        log_warning("Conversations will still be stored and you can chat normally,")
        log_warning("but memory recall and extraction won't work.")
        log_warning("=" * 60)

    # Print configuration summary
    print_configuration()

    # Initialize components
    init_lock_manager()
    init_temporal_tracker()
    init_conversation_manager()

    init_vector_store()

    # Initialize LLM router and check providers
    init_llm_router(
        primary_provider=config.LLM_PRIMARY_PROVIDER
    )
    check_llm_providers()

    # Initialize memory extractor
    init_memory_extractor()

    # Initialize prompt builder (must come after memory/vector store)
    init_prompt_builder()

    # Memory graph: built off the main thread so the first turn after a
    # restart does not pay for it. Reflection rebuilds it every pulse.
    if config.MEMORY_WALK_ENABLED:
        from engine import memory_graph
        memory_graph.start_background_build(reason="startup")

    # Initialize the Telegram rate limiter, gateway and listener if enabled
    if config.TELEGRAM_ENABLED:
        from communication.rate_limiter import init_rate_limiter
        from communication.telegram_gateway import init_telegram_gateway
        from communication.telegram_listener import init_telegram_listener

        init_rate_limiter(
            telegram_max_per_hour=config.TELEGRAM_MAX_PER_HOUR
        )

        gateway = init_telegram_gateway()
        listener = init_telegram_listener()

        # Connect listener to gateway so auto-detected chat_id propagates
        def on_chat_id_detected(chat_id: str):
            gateway.set_chat_id(chat_id)
        listener.set_chat_id_callback(on_chat_id_detected)

    # Initialize Google Calendar gateway if enabled
    if config.GOOGLE_CALENDAR_ENABLED:
        from communication.calendar_gateway import init_calendar_gateway
        init_calendar_gateway()

    # Initialize Gmail gateway if enabled
    if config.GMAIL_ENABLED:
        from communication.gmail_gateway import init_gmail_gateway
        init_gmail_gateway()

    # Initialize Google Drive backup gateway if enabled
    if config.GOOGLE_DRIVE_BACKUP_ENABLED:
        from communication.drive_backup_gateway import init_drive_backup_gateway
        init_drive_backup_gateway()

    # Initialize the unified pulse scheduler (scheduled pulses + reminders).
    init_pulse_scheduler()

    # Image storage. Unconditional: every inbound image is persisted so the
    # sender can see it in the transcript, whether or not visual memory is on.
    config.IMAGE_STORAGE_DIR.mkdir(parents=True, exist_ok=True)

    # Load voice device tokens (none accepted if VOICE_API_TOKENS is empty;
    # load_voice_tokens logs the device count) and sanity-check the provider
    # names so a .env typo is visible at startup, not as 503s on the first
    # voice turn.
    from voice.auth import load_voice_tokens
    load_voice_tokens()
    for name, value in (("VOICE_STT_PROVIDER", config.VOICE_STT_PROVIDER),
                        ("VOICE_TTS_PROVIDER", config.VOICE_TTS_PROVIDER)):
        if value != "gemini":
            log_warning(f"{name}='{value}' is not a supported provider "
                        f"(expected 'gemini') — voice requests will fail")

    # Initialize CLI
    init_cli()

    return True


def print_configuration() -> None:
    """Print configuration summary."""
    log_section("Configuration", "📡")
    log_subsection(f"Database: {config.DATABASE_PATH}")
    log_subsection(f"Diagnostic Log: {config.DIAGNOSTIC_LOG_PATH}")
    if config.DEV_MODE_ENABLED:
        log_subsection("Dev Mode: ENABLED (debug tools active)")

    # Embedding model info
    model_info = get_model_info()
    if model_info["loaded"]:
        log_subsection(f"Embedding Model: {model_info['model_name']} ({model_info['dimensions']} dim)")

    # Database concurrency settings
    log_section("Database Concurrency", "🔒")
    log_subsection(f"Busy Timeout: {config.DB_BUSY_TIMEOUT_MS}ms")
    log_subsection(f"Max Retries: {config.DB_MAX_RETRIES}")
    log_subsection(f"Retry Initial Delay: {config.DB_RETRY_INITIAL_DELAY}s")
    log_subsection(f"Backoff Multiplier: {config.DB_RETRY_BACKOFF_MULTIPLIER}x")
    log_subsection(f"Lock monitoring: ACTIVE (stats printed every {config.LOCK_STATS_INTERVAL // 60}min)")

    # Background threads
    log_section("Background Threads", "🧵")
    log_subsection(f"Memory Extractor: WINDOWED (overflow at {config.CONTEXT_OVERFLOW_TRIGGER} turns)")
    log_subsection(f"Health Monitor: ENABLED (interval: {config.HEALTH_CHECK_INTERVAL}s)")
    log_subsection(f"Lock Stats: ENABLED (interval: {config.LOCK_STATS_INTERVAL}s)")

    # Memory settings
    log_section("Memory Settings", "🧠")
    log_subsection(f"Context Window: {config.CONTEXT_WINDOW_SIZE} turns (overflow trigger: {config.CONTEXT_OVERFLOW_TRIGGER})")
    log_subsection(f"Scoring: cosine x (1 + {config.MEMORY_IMPORTANCE_BOOST} importance "
                   f"+ {config.MEMORY_FRESHNESS_BOOST} freshness), "
                   f"total boost capped at {config.MEMORY_BOOST_CAP}")

    # Prompt Builder settings
    log_section("Prompt Builder", "📝")
    log_subsection(f"Conversation History: {config.CONTEXT_WINDOW_SIZE} turns (windowed)")
    log_subsection(f"Memory Promotion Threshold: {config.MEMORY_PROMOTION_THRESHOLD}")
    log_subsection(f"Deduplication: {'ENABLED' if config.MEMORY_DEDUP_ENABLED else 'DISABLED'} (threshold: {config.MEMORY_DEDUP_THRESHOLD})")

    # Image settings
    log_section("Images", "🖼️")
    log_subsection(f"Visual memory: {'ENABLED' if config.IMAGE_MEMORY_ENABLED else 'DISABLED'}")
    log_subsection(f"Unsaved images kept for {config.IMAGE_RETENTION_DAYS} days")

    # Communication settings
    if config.TELEGRAM_ENABLED or config.GOOGLE_CALENDAR_ENABLED or config.GOOGLE_DRIVE_BACKUP_ENABLED or config.GMAIL_ENABLED:
        log_section("Communication", "📱")
        log_subsection(f"Telegram: {'ENABLED' if config.TELEGRAM_ENABLED else 'DISABLED'}")
        if config.TELEGRAM_ENABLED:
            chat_id = config.TELEGRAM_CHAT_ID
            masked = f"...{chat_id[-4:]}" if len(chat_id) >= 4 else "auto-detect"
            log_subsection(f"Telegram Chat: {masked}")
        log_subsection(f"Google Calendar: {'ENABLED' if config.GOOGLE_CALENDAR_ENABLED else 'DISABLED'}")
        log_subsection(f"Gmail: {'ENABLED' if config.GMAIL_ENABLED else 'DISABLED'}")
        log_subsection(f"Drive Backup: {'ENABLED' if config.GOOGLE_DRIVE_BACKUP_ENABLED else 'DISABLED'}")
        log_subsection(f"Rate Limits: {config.TELEGRAM_MAX_PER_HOUR} telegram/hr")


def check_llm_providers() -> None:
    """Check and display LLM provider status."""
    log_section("LLM Routing", "🤖")

    router = get_llm_router()
    status = router.check_providers()

    # Primary provider
    primary = router.primary_provider
    primary_status = status.get(primary, (False, "Unknown"))
    if primary_status[0]:
        log_subsection(f"Primary ({primary.value}): ✅ {primary_status[1]}")
    else:
        log_subsection(f"Primary ({primary.value}): ❌ {primary_status[1]}")

    # Model failover status
    failover_map = getattr(config, 'ANTHROPIC_MODEL_FAILOVER', {})
    if failover_map:
        log_subsection("Model failover: ENABLED")
    else:
        log_subsection("Model failover: DISABLED")


def start_background_services() -> None:
    """Start all background services."""
    log_section("Starting Services", "🔧")

    # Process boundary: one ledger row per boot so restarts are countable
    # from health_check, not just inferable from the uptime line.
    try:
        from core.health_ledger import record_process_start
        record_process_start()
    except Exception as e:
        log_error(f"Process start not recorded to health ledger: {e}")

    # Memory extractor is threshold-triggered (no background thread to start)
    log_subsection("Memory extractor ready (threshold-triggered)")

    # Start the unified pulse scheduler (drives scheduled pulses + reminders).
    # Callbacks are wired by the web server / CLI; start() seeds the default
    # rhythm if the schedule is empty. Started unconditionally so reminders fire
    # even when SYSTEM_PULSE_ENABLED is false (that flag gates only the
    # autonomous scheduled pulses, not user reminders).
    get_pulse_scheduler().start()
    log_subsection("Pulse scheduler started")

    # Start the watch worker (background change-detection for tracked facts).
    # Detection runs independently of the engine; detected changes ride the next
    # action pulse, so no engine callback is needed here.
    if config.WATCHES_ENABLED:
        from agency.watches import get_watch_worker
        get_watch_worker().start()
        log_subsection(
            f"Watch worker started (interval: {config.WATCH_WORKER_CHECK_INTERVAL}s)"
        )

    # Start the newspaper (edition builder + briefing-seam delivery).
    # Composition-root wiring: registering here keeps the engine and the
    # feeds package free of any newspaper imports.
    #
    # ORDER MATTERS: this projects the policy's ratified source list onto the
    # feeds registry, and the feed worker fetches on its first tick. Started
    # after the worker, that first tick finds an empty registry and the boot
    # costs a whole check interval before anything is fetched.
    if config.NEWSPAPER_ENABLED:
        from agency.newspaper.delivery import start_newspaper
        start_newspaper()
        log_subsection(
            f"Newspaper started (builds at {config.NEWSPAPER_BUILD_TIME}; "
            f"delivery rides the next action pulse)"
        )

    # The Desk's clerk rounds: the tray and the quiet threads ride the
    # action pulse. Composition-root wiring,
    # like the newspaper: the engine stays free of desk imports.
    if getattr(config, "DESK_ENABLED", True):
        from agency.desk_briefing import register_desk_briefing
        register_desk_briefing()
        log_subsection("Desk briefing registered (the clerk's rounds ride the action pulse)")

    # Bearings review (agency/bearings_briefing.py): anchors never expire on
    # their own, so the action pulse lists the settled ones for retirement.
    if getattr(config, "TEMPORAL_BEARINGS_ENABLED", True):
        from agency.bearings_briefing import register_bearings_briefing
        register_bearings_briefing()
        log_subsection("Bearings review registered (settled anchors ride the action pulse)")

    # Start the feed worker (newspaper ingest: RSS/Atom conditional-GET
    # polling into the feed_items inventory). Same decoupling as watches —
    # nothing here calls the engine.
    if config.FEEDS_ENABLED:
        from agency.feeds import get_feed_worker
        get_feed_worker().start()
        log_subsection(
            f"Feed worker started (interval: {config.FEEDS_WORKER_CHECK_INTERVAL}s)"
        )

    # Start Telegram listener if enabled (the engine sets its callback).
    # start() does nothing, and logs a warning, when no bot token is set.
    if config.TELEGRAM_ENABLED:
        from communication.telegram_listener import get_telegram_listener
        telegram_listener = get_telegram_listener()
        telegram_listener.start()
        if telegram_listener.bot_token:
            log_subsection("Telegram listener started")


def stop_background_services() -> None:
    """Stop all background services gracefully."""
    log_section("Stopping Services", "🛑")

    # Wait for any in-progress memory extraction to complete cleanly
    try:
        from memory.extractor import get_memory_extractor

        extractor = get_memory_extractor()

        # Wait for extraction to finish so memories are fully written.
        # An extraction involves multiple LLM calls, so a short timeout
        # would kill it mid-write. 30s covers a typical batch without
        # stalling shutdown when nothing is running (returns at once if idle).
        if extractor.wait_for_completion(timeout=30.0):
            log_subsection("Memory extraction completed")
        else:
            log_subsection("Memory extraction timeout - some memories may be incomplete")

    except Exception as e:
        log_error(f"Error waiting for memory extraction: {e}")

    # Stop the unified pulse scheduler (always started, so always stopped)
    try:
        get_pulse_scheduler().stop()
        log_subsection("Pulse scheduler stopped")
    except Exception as e:
        log_error(f"Error stopping pulse scheduler: {e}")

    # Stop the watch worker
    if config.WATCHES_ENABLED:
        try:
            from agency.watches import get_watch_worker
            get_watch_worker().stop()
            log_subsection("Watch worker stopped")
        except Exception as e:
            log_error(f"Error stopping watch worker: {e}")

    # Stop the desk status worker
    if getattr(config, "DESK_ENABLED", True) and getattr(config, "DESK_STATUS_ENABLED", True):
        try:
            from agency.desk_status import stop_desk_status
            stop_desk_status()
            log_subsection("Desk status worker stopped")
        except Exception as e:
            log_error(f"Error stopping desk status worker: {e}")

    # Stop the feed worker
    if config.FEEDS_ENABLED:
        try:
            from agency.feeds import get_feed_worker
            get_feed_worker().stop()
            log_subsection("Feed worker stopped")
        except Exception as e:
            log_error(f"Error stopping feed worker: {e}")

    # Stop the newspaper edition worker
    if config.NEWSPAPER_ENABLED:
        try:
            from agency.newspaper.delivery import stop_newspaper
            stop_newspaper()
            log_subsection("Newspaper stopped")
        except Exception as e:
            log_error(f"Error stopping newspaper: {e}")

    # Stop Telegram listener if enabled
    if config.TELEGRAM_ENABLED:
        try:
            from communication.telegram_listener import get_telegram_listener
            telegram_listener = get_telegram_listener()
            telegram_listener.stop()
            if telegram_listener.bot_token:
                log_subsection("Telegram listener stopped")
        except Exception as e:
            log_error(f"Error stopping Telegram listener: {e}")

    # Log final lock stats
    try:
        lock_mgr = get_lock_manager()
        lock_mgr.log_stats()
    except Exception:
        pass


def main() -> int:
    """
    Main entry point.

    Returns:
        Exit code (0 for success, non-zero for error)
    """
    # Parse command line arguments
    parser = argparse.ArgumentParser(
        description="Pattern Project - AI Companion System",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--cli", "-c",
        action="store_true",
        help="Launch CLI mode (console interface)"
    )
    parser.add_argument(
        "--dev", "-d",
        action="store_true",
        help="Enable dev mode (debug tools showing internal operations)"
    )
    parser.add_argument(
        "--user", "-u",
        default=None,
        help=(
            "Username to log in as in CLI mode (default: the admin account). Ignored in web "
            "mode, where login happens through the browser."
        ),
    )
    args = parser.parse_args()

    # Set dev mode in config if requested
    if args.dev:
        config.DEV_MODE_ENABLED = True

    # CLI mode - only if explicitly requested
    if args.cli:
        return run_cli_mode(username=args.user)

    # Web mode - default
    return run_web_mode()


# ---------------------------------------------------------------------------
# Run control: a PID file and a stop-request file under data/.
#
# Windows has no way to deliver SIGTERM from another process, and closing the
# process any other way skips shutdown and can cut off a memory write. So a
# stop is requested by creating data/stop.request; a watcher thread notices it
# and asks the web server to exit the same way Ctrl+C does. `pattern stop`
# (installer/cli.py) uses this on every platform.
# ---------------------------------------------------------------------------
PID_FILE = config.DATA_DIR / "pattern.pid"
STOP_REQUEST_FILE = config.DATA_DIR / "stop.request"


def _write_pid_file() -> None:
    try:
        STOP_REQUEST_FILE.unlink(missing_ok=True)   # a stale request must not stop a fresh start
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as e:
        log_warning(f"Could not write {PID_FILE.name}: {e}")


def _remove_pid_file() -> None:
    for path in (PID_FILE, STOP_REQUEST_FILE):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _start_stop_watcher(uvi_server) -> None:
    """Poll for a stop request and ask uvicorn to exit when one appears."""
    def watch():
        while not uvi_server.should_exit:
            if STOP_REQUEST_FILE.exists():
                log_warning("Stop requested, shutting down...")
                uvi_server.should_exit = True
                return
            time.sleep(1.0)

    threading.Thread(target=watch, name="stop-watcher", daemon=True).start()


def _warn_if_login_is_open() -> None:
    """Say so loudly when the web UI will be served with no login."""
    try:
        from interface.web_server import _auth_required
        if _auth_required():
            return
    except Exception:
        return
    host = getattr(config, "WEB_HOST", "127.0.0.1")
    reach = ("this computer only" if host in ("127.0.0.1", "localhost", "::1")
             else "ANYONE who can reach this machine on the network")
    log_warning("=" * 60)
    log_warning("NO LOGIN IS SET UP: the web UI is open, with admin rights, to")
    log_warning(f"{reach}.")
    log_warning("Create an account with a password to close it:")
    log_warning("  python scripts/manage_users.py add <username> \"<Name>\"")
    log_warning("  python scripts/manage_users.py set-password <username>")
    log_warning("=" * 60)


def run_web_mode() -> int:
    """Run the application in web UI mode (FastAPI + WebSocket)."""
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    if hasattr(signal, "SIGBREAK"):
        # Windows: Ctrl+Break, and the stop signal some service wrappers send.
        # Without a handler the default action kills the process outright.
        signal.signal(signal.SIGBREAK, signal_handler)

    try:
        # Initialize system (same as CLI mode)
        if not initialize_system():
            log_error("System initialization failed")
            return 1

        # Start background services
        start_background_services()

        # Create shared engine and wire everything together
        from engine import ChatEngine
        engine = ChatEngine()

        # Connect the scheduler unconditionally so reminder dispatch and
        # generation pause/resume work even when scheduled pulses are disabled.
        engine.connect_pulse(get_pulse_scheduler())
        if config.TELEGRAM_ENABLED:
            from communication.telegram_listener import get_telegram_listener
            engine.connect_telegram(get_telegram_listener())

        # Create web server and wire backend
        from interface.web_server import init_web_server
        from core.temporal import get_temporal_tracker

        web_server = init_web_server()
        web_server.set_backend(
            engine=engine,
            pulse_scheduler=get_pulse_scheduler(),
            telegram_listener=(
                get_telegram_listener() if config.TELEGRAM_ENABLED else None
            ),
            temporal_tracker=get_temporal_tracker(),
        )

        # The Desk's live status: pull request chips refreshed from GitHub,
        # read-only, only while the desk's owner is connected. The worker gets two callables and
        # never imports the web layer.
        if getattr(config, "DESK_ENABLED", True) and getattr(config, "DESK_STATUS_ENABLED", True):
            from agency.desk_status import start_desk_status
            start_desk_status(
                is_owner_connected=lambda owner: owner in web_server.manager.connected_usernames(),
                on_change=web_server._broadcast_desk_state,
            )
            log_subsection(
                f"Desk status worker started (poll: {config.DESK_STATUS_POLL_SECONDS}s, "
                f"token: {'set' if config.DESK_GITHUB_TOKEN else 'none'})"
            )

        # Load initial dev state if dev mode is enabled
        if config.DEV_MODE_ENABLED:
            from interface.dev_events import (
                load_initial_active_thoughts,
                load_initial_curiosity,
                load_initial_intentions,
            )
            load_initial_active_thoughts()
            load_initial_curiosity()
            load_initial_intentions()
            log_info("Dev mode: initial state loaded for dev tools", prefix="🔧")

        # Print ready message
        web_host = getattr(config, "WEB_HOST", "127.0.0.1")
        web_port = getattr(config, "WEB_PORT", 8080)
        log_ready()
        _warn_if_login_is_open()
        log_info(f"Web UI starting on http://{web_host}:{web_port}", prefix="🌐")

        # Run uvicorn (blocks until shutdown)
        import uvicorn
        import asyncio

        # Store the event loop for thread-safe broadcasts
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        web_server.manager.set_loop(loop)
        web_server.dev_manager.set_loop(loop)

        uvi_config = uvicorn.Config(
            app=web_server.app,
            host=web_host,
            port=web_port,
            log_level="warning",
            loop="asyncio",
            # Pasted images travel as base64 inside a single WebSocket frame,
            # and uvicorn's 16 MiB default sits *below* IMAGE_MAX_UPLOAD_BYTES.
            # Left at the default, an image between ~12.6 MB and the configured
            # limit kills the socket instead of hitting the size check — the
            # user loses their typed message to a reconnect and never sees why.
            # Headroom covers base64 expansion plus the JSON envelope.
            ws_max_size=config.IMAGE_MAX_UPLOAD_BYTES * 4 // 3 + 65536,
        )
        uvi_server = uvicorn.Server(uvi_config)
        _write_pid_file()
        _start_stop_watcher(uvi_server)
        try:
            loop.run_until_complete(uvi_server.serve())
        finally:
            _remove_pid_file()

        # Graceful shutdown
        stop_background_services()
        log_success("Pattern Project shutdown complete")
        return 0

    except KeyboardInterrupt:
        log_warning("Interrupted")
        stop_background_services()
        return 130

    except Exception as e:
        log_error(f"Fatal error: {e}")
        import traceback
        traceback.print_exc()
        return 1


def run_cli_mode(username: Optional[str] = None) -> int:
    """Run the application in CLI mode.

    Args:
        username: The user to attribute messages to. Must exist in the users
            table. Falls back to 'unknown' (no tools, neutral attribution) if
            the requested user doesn't exist.
    """
    # Setup signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        # Initialize system (creates the database on first run)
        if not initialize_system():
            log_error("System initialization failed")
            return 1

        # Resolve and validate the CLI user. Done after initialize_system()
        # so the users table is guaranteed to exist.
        from core.users import get_user, admin_username, UNKNOWN_USERNAME
        username = username or admin_username() or UNKNOWN_USERNAME
        cli_user = get_user(username)
        if cli_user is None:
            log_warning(
                f"User '{username}' not found — falling back to '{UNKNOWN_USERNAME}'. "
                f"Add the user via scripts/manage_users.py if this was unintentional."
            )
            cli_user = get_user(UNKNOWN_USERNAME)

        # Start background services
        start_background_services()

        # Create shared engine and wire to CLI
        from engine import ChatEngine
        engine = ChatEngine()

        # Connect pulse and telegram to engine (scheduler connected
        # unconditionally so reminders/pause-resume work regardless of the flag)
        engine.connect_pulse(get_pulse_scheduler())
        if config.TELEGRAM_ENABLED:
            from communication.telegram_listener import get_telegram_listener
            engine.connect_telegram(get_telegram_listener())

        # Print ready message
        log_ready()
        log_info(f"CLI session as '{cli_user.username}' (display: {cli_user.display_name})", prefix="👤")

        # Start CLI (blocks until exit)
        cli = get_cli()
        cli.set_engine(engine)
        cli.set_current_user(cli_user.username)
        cli.start()

        # Graceful shutdown
        stop_background_services()

        log_success("Pattern Project shutdown complete")
        return 0

    except KeyboardInterrupt:
        log_warning("Interrupted")
        stop_background_services()
        return 130

    except Exception as e:
        log_error(f"Fatal error: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
