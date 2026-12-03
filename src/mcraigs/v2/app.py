"""v2 application entry: wire settings, store, bridge, manager; run polling."""

from __future__ import annotations

import asyncio
import logging

from mcraigs.v2 import store, telegram_ui, watches
from mcraigs.v2.manager import WatchManager
from mcraigs.v2.settings import load_settings

log = logging.getLogger(__name__)


def run(settings_path: str | None = None) -> None:
    """Wire settings, store, bridge and manager, then start the polling loop.

    Two pieces of ordering are load-bearing. The optional v1 seed is applied
    before the bridge exists, so the very first dashboard already lists the
    migrated watch. And `holder` exists because the dependencies form a cycle:
    the manager needs `send`, `send` needs the bridge, and the bridge needs
    `on_watch_created`, which belongs to the manager.

    The manager starts in a wrapped `post_init` rather than here, because PTB
    invokes it inside the running event loop - which is what the per-watch poll
    tasks and `create_task` require.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    # httpx logs full URLs at INFO and Telegram URLs embed the bot token.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = load_settings(settings_path)
    conn = store.connect(settings.db_path)
    if settings.seed_url:
        # One-time v1->v2 migration seed: the legacy search becomes watch `main`
        # and claims the existing pool. No-ops forever after (meta flag).
        watches.bootstrap_watches(
            conn,
            watches.Watch(
                name="main",
                url=settings.seed_url,
                max_price=settings.seed_max_price,
                max_miles=settings.seed_max_miles,
            ),
        )

    holder: dict = {}

    async def send(text: str, markup=None, photo_url: str | None = None) -> None:
        # Alerts land in the same single message as everything else: a new car
        # replaces the card on screen instead of stacking above it.
        await holder["bridge"].live.show(
            text, markup, photo_url=photo_url, view="alert"
        )

    manager = WatchManager(settings, conn, send)

    def on_watch_created(watch) -> None:  # called synchronously from a handler
        async def kick() -> None:
            await manager.on_watch_created(watch)

        asyncio.get_running_loop().create_task(kick())

    bridge = telegram_ui.Bridge(settings, conn, on_watch_created=on_watch_created)
    holder["bridge"] = bridge
    # A poll that lands refreshes the dashboard the owner is looking at - and
    # never replaces a car page they are reading.
    manager.on_cycle = bridge.refresh_dashboard
    holder["app"] = bridge.app

    bridge_post_init = bridge.app.post_init

    async def startup(app) -> None:  # noqa: ANN001
        if bridge_post_init is not None:
            await bridge_post_init(app)
        await manager.start()  # per-watch tasks + outbox loop, for the whole run

    bridge.app.post_init = startup
    bridge.app.run_polling()
