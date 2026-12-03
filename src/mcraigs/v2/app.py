"""v2 application entry: wire settings, store, bridge, manager; run polling."""

from __future__ import annotations

import asyncio
import logging

from mcraigs.v2 import store, telegram_ui, watches
from mcraigs.v2.manager import WatchManager
from mcraigs.v2.settings import load_settings

log = logging.getLogger(__name__)


def run(settings_path: str | None = None) -> None:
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
        bot = holder["app"].bot
        chat_id = int(settings.chat_id)
        if photo_url:
            try:
                await bot.send_photo(
                    chat_id=chat_id, photo=photo_url, caption=text, reply_markup=markup
                )
                return
            except Exception:  # noqa: BLE001 - craigslist blocks hotlinking:
                # Telegram's servers cannot fetch the image; the card still
                # matters more than the picture, so fall through to text.
                log.warning("photo send failed; falling back to text card")
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)

    manager = WatchManager(settings, conn, send)

    def on_watch_created(watch) -> None:  # called synchronously from a handler
        async def kick() -> None:
            await manager.on_watch_created(watch)

        asyncio.get_running_loop().create_task(kick())

    bridge = telegram_ui.Bridge(settings, conn, on_watch_created=on_watch_created)
    holder["app"] = bridge.app

    bridge_post_init = bridge.app.post_init

    async def startup(app) -> None:  # noqa: ANN001
        if bridge_post_init is not None:
            await bridge_post_init(app)
        await manager.start()  # per-watch tasks + outbox loop, for the whole run

    bridge.app.post_init = startup
    bridge.app.run_polling()
