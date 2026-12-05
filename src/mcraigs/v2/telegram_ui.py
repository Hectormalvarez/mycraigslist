"""v2 Telegram UI: thin PTB glue over cards + store (ADR-008).

Handlers only marshal: read update -> call watches/store/cards -> send or
edit. All rendering lives in cards.py (pure, tested). Owner-only by chat id.

`on_callback` splits callback data on ":" and dispatches on the first field;
the grammar of every namespace is documented at the top of cards.py, which is
also the file that builds the buttons.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from datetime import datetime

from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from mcraigs.v2 import cards, flows, live, market, scraper, store, urlseed, watches
from mcraigs.v2.settings import Settings

log = logging.getLogger(__name__)

ON_DEMAND_GAP = 2.0  # seconds between two on-demand detail reads
# A band screen puts a fistful of unread cars on the glass at once, and the
# poll will never read them (it only enriches rows it is about to alert on).
# Three per tap bounds the cost by attention: a tap is a human action, reads
# are spaced by ON_DEMAND_GAP, and the screen redraws once when they land.
SCREEN_ENRICH = 3


def market_target(args: list[str], scope: str | None) -> tuple[str | None, str | None]:
    """(watch, page) for an `mk:` callback; page None means "show the chooser".

    Three shapes share the namespace: `mk:home` (chooser), `mk:<page>` from a
    message sent before scoping (falls back to the sole watch, or the global
    pool), and `mk:<watch>:<page>` from any scoped page.
    """
    if not args or (len(args) == 1 and args[0] == "home"):
        return None, None
    if len(args) >= 2:
        scope, page = args[0], args[1]
    else:
        scope, page = scope, args[0]
    if page not in cards.MARKET_PAGES and page != "items":
        page = "overview"
    return scope, page


class Bridge:
    """One owner chat, one connection, one pending flow slot at a time.

    Three attributes carry the only state that outlives a single update. Each
    is a handshake where the bot asked a question and the owner's next text
    message is the answer:

    ``pending_setup``      the Seed on the setup card. Preset taps and typed
                           values both rewrite it; the `go` verb commits it.
    ``pending_input``      ``(field, watch)`` for a value being typed in, where
                           field is price | miles | area | query.
    ``pending_rename_of``  the watch whose rename is being typed.

    At most one is set: `on_text` dispatches on them in that order and every
    handler clears the slot it consumed. Setup-card taps and typed values also
    compare the name they carry against ``pending_setup.suggested_name``, so a
    keyboard left over from a replaced card cannot write to a new watch.
    """

    def __init__(
        self,
        settings: Settings,
        conn,  # noqa: ANN001 - sqlite3.Connection
        on_watch_created=None,  # callable: kick a baseline poll (M5)
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.on_watch_created = on_watch_created or (lambda watch: None)
        self.pending_setup: urlseed.Seed | None = None
        self.pending_rename_of: str | None = None
        self.pending_input: tuple[str, str] | None = None  # (price|miles|area|query, watch)
        self._detail_lock = asyncio.Lock()  # one on-demand read at a time
        self._last_detail_fetch = 0.0  # monotonic; throttles rapid taps
        # The bot object arrives with the Application; the anchor id is read
        # from the store now so a restart edits the message that is already
        # there instead of posting another one.
        self.live = live.LiveMessage(None, int(settings.chat_id), conn)
        self.app: Application = (
            ApplicationBuilder()
            .token(settings.bot_token)
            .post_init(self._post_init)
            .build()
        )
        self._register()

    async def _post_init(self, app: Application) -> None:
        await app.bot.set_my_commands(
            [
                BotCommand("home", "dashboard: searches, counts, shortcuts"),
                BotCommand("watches", "your searches: budgets, counts, market"),
                BotCommand("market", "one search's pool: prices, makes, deals"),
                BotCommand("shortlist", "your saved cars"),
            ]
        )
        # A watch that predates watch_history gets one starting row, so the
        # trail never reads as "this search always was what it is now".
        adopted = watches.adopt_existing_history(self.conn)
        if adopted:
            log.info("watch_history: adopted %d existing watch(es)", adopted)
        self.live.bot = app.bot
        # One message, always: a restart rewrites the card that is already
        # there instead of greeting the chat a second time.
        log.info(
            "live message: id=%s view=%s", self.live.message_id, self.live.view
        )
        text, markup = self._home_view()
        await self.live.show(text, markup, view="home")
        log.info("live message after startup: id=%s view=%s", self.live.message_id, self.live.view)

    def _register(self) -> None:
        # First in the chain: every update says what it is, so "the bot heard me
        # and did nothing" and "the bot never heard me" stop looking identical.
        self.app.add_handler(TypeHandler(Update, self._audit), group=-1)
        self.app.add_error_handler(self._on_error)
        self.app.add_handler(CommandHandler("home", self.cmd_home))
        self.app.add_handler(CommandHandler("start", self.cmd_home))
        self.app.add_handler(CommandHandler("watches", self.cmd_watches))
        self.app.add_handler(CommandHandler("market", self.cmd_market))
        self.app.add_handler(CommandHandler("shortlist", self.cmd_shortlist))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        self.app.add_handler(CallbackQueryHandler(self.on_callback))

    async def _audit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """One line per update received, before any handler decides anything."""
        message = getattr(update, "message", None)
        query = getattr(update, "callback_query", None)
        chat = getattr(update, "effective_chat", None)
        if message is not None:
            body = (message.text or "")[:40]
        elif query is not None:
            body = f"tap {query.data}"
        else:
            body = "other"
        log.info("heard: chat=%s %r", getattr(chat, "id", None), body)
        # The owner's own command bubbles are not part of a one-card chat.
        if message is not None:
            try:
                await message.delete()
            except Exception as exc:  # noqa: BLE001 - too old, or Telegram said no
                # Not debug: a bubble that will not go away is something the
                # owner can see and the log should be able to explain.
                log.warning("could not delete the owner's message: %s", exc)

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A handler that blows up must say so in the log, with a traceback."""
        log.error("handler failed for %r", update, exc_info=context.error)

    def _is_owner(self, update: Update) -> bool:
        """Only the owner's chat is served - and a rejection is never silent.

        This used to `return False` with no trace, which is indistinguishable
        from a bot that is down: the message arrives, nothing happens, and the
        log says nothing at all. A refused update now names itself.
        """
        chat = update.effective_chat
        if chat is not None and str(chat.id) == self.settings.chat_id:
            return True
        log.warning(
            "ignoring update from chat %s (owner is %s)",
            getattr(chat, "id", None),
            self.settings.chat_id,
        )
        return False

    async def _reply(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        text: str,
        markup=None,  # noqa: ANN001
        parse_mode=None,  # noqa: ANN001
        view: str | None = None,
    ) -> None:
        """Answer in the single live message - a command never adds a bubble."""
        if self.live.bot is not None:
            await self.live.show(text, markup, parse_mode, view=view)
            return
        await context.bot.send_message(
            chat_id=int(self.settings.chat_id),
            text=text,
            reply_markup=markup,
            parse_mode=parse_mode,
        )

    def _home_view(self) -> tuple[str, dict]:
        return cards.home_card(
            self._market_items(), market.home_stats(self.conn), datetime.now()
        )

    def _shortlist_view(self) -> tuple[str, dict]:
        rows = [
            dict(row)
            for row in self.conn.execute(
                "SELECT title, price, url, removed_at, last_seen FROM listings"
                " WHERE status = ? ORDER BY removed_at IS NULL DESC, last_seen DESC",
                (store.STATUS_SHORTLISTED,),
            )
        ]
        return cards.shortlist_card(rows), cards.home_only()

    async def cmd_home(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/home - the dashboard every other surface hangs off."""
        if not self._is_owner(update):
            return
        text, markup = self._home_view()
        await self._reply(context, text, markup, view="home")

    async def refresh_dashboard(self) -> bool:
        """Redraw the dashboard in place, after a poll has changed its numbers.

        Only when home is what is on the glass: the card is a snapshot, and a
        timestamp from an hour ago reads as a dead bot - but a poll must never
        pull the owner out of a car page they are reading. Returns whether it
        redrew.
        """
        if not self.live.showing("home"):
            return False
        text, markup = self._home_view()
        await self.live.show(text, markup, view="home")
        return True

    def _watches_view(self) -> tuple[str, dict]:
        """One row per watch, counted the same way /market counts its pool."""
        items = self._market_items()
        return cards.watches_card(
            items,
            next_poll_minutes=scraper.poll_interval_minutes(
                datetime.now().hour, len(items)
            ),
            updated_at=datetime.now(),
        )

    async def _watches_callback(self, query) -> None:
        """`wk:home` - the dashboard, edited into whatever market page is open.

        One message, two views: /market and /watches are the same room seen from
        different sides, so neither should be a dead end for the other.
        """
        text, markup = self._watches_view()
        await self._render_plain(query, text, markup, view="watches")

    async def _render(
        self,
        query,
        text: str,
        markup: dict | None = None,
        parse_mode: str | None = None,
        view: str | None = None,
        ack: bool = True,
    ) -> None:
        """Draw a card into the one live message - every tap, one way.

        Every handler used to call `query.edit_message_text` itself and swallow
        its own errors, which meant a card Telegram refuses to edit (a photo
        caption, a stale message, a parse error) answered a tap with *nothing*:
        the screen stayed on the card that was tapped, looking ignored. Routing
        every render through the live message fixes that at the source - a
        failed edit replaces the card instead of doing nothing - and keeps the
        bot's idea of "the message on screen" true, so the next alert or typed
        answer lands in the card in front of the owner rather than in an older
        one above it.
        """
        self.live.adopt(getattr(getattr(query, "message", None), "message_id", None))
        await self.live.show(text, markup, parse_mode, view=view)
        if ack:
            try:
                await query.answer()
            except Exception:  # noqa: BLE001 - a tap answered twice is not fatal
                log.debug("answer failed", exc_info=True)

    async def _render_plain(self, query, text: str, markup: dict | None, view=None) -> None:
        """A card with no markup in it."""
        await self._render(query, text, markup, view=view)

    async def _home_callback(self, query, action: str) -> None:
        """`hm:home`, `hm:shortlist`, `hm:add` - the three ways off the dashboard."""
        if action == "shortlist":
            await self._render_plain(query, *self._shortlist_view(), view="shortlist")
            return
        if action == "add":
            # With a search already in place the bot can supply the city, zip
            # and radius, so picking a kind replaces pasting a category URL.
            if watches.list_watches(self.conn):
                await self._render_plain(query, *cards.flow_picker_card(), view="flow")
            else:
                await self._render_plain(
                query, cards.usage_card(), cards.home_only(), view="usage"
            )
            return
        if action == "paste":
            await self._render_plain(
                query, cards.usage_card(), cards.home_only(), view="usage"
            )
            return
        await self._render_plain(query, *self._home_view(), view="home")

    async def _alert_callback(self, query, listing_id: str) -> None:
        """A tap on a digest row opens that car's own card, in place.

        The card is read back from the alert it was sent as, so a burst of new
        cars stays fully triageable without one message per car.
        """
        payload = None
        row = self.conn.execute(
            "SELECT payload FROM alerts WHERE listing_id = ? AND channel = 'telegram'"
            " ORDER BY rowid DESC LIMIT 1",
            (listing_id,),
        ).fetchone()
        if row is not None:
            try:
                payload = json.loads(row["payload"])
            except json.JSONDecodeError:
                payload = None  # a v1 payload is a bare sentence: nothing to open
        if not payload or not payload.get("text"):
            await query.answer("That car is no longer in the alert log.")
            return
        await self._render_plain(query, payload["text"], payload.get("markup"))

    async def cmd_watches(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            return
        text, markup = self._watches_view()
        await self._reply(context, text, markup, view="watches")

    async def cmd_shortlist(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            return
        text, markup = self._shortlist_view()
        await self._reply(context, text, markup, view="shortlist")

    async def cmd_market(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/market - one search's pool, or the chooser when several exist."""
        if not self._is_owner(update):
            return
        items = self._market_items()
        if len(items) == 1:
            await self._send_market(context, "overview", items[0][0].name)
        elif items:
            text, markup = cards.market_watches_card(items)
            await self._reply(context, text, markup)
        else:
            # No watches yet: the unscoped pool is still the honest answer.
            await self._send_market(context, "overview")

    def _market_items(self) -> list[tuple[watches.Watch, dict]]:
        return [
            (watch, market.watch_stats(self.conn, watch.name))
            for watch in watches.list_watches(self.conn)
        ]

    def _market_scope(self) -> str | None:
        """The one watch a legacy `mk:<page>` tap should land in, if any."""
        items = self._market_items()
        return items[0][0].name if len(items) == 1 else None

    async def _send_market(
        self, context: ContextTypes.DEFAULT_TYPE, page: str, watch: str | None = None
    ) -> None:
        data = market.page_data(self.conn, page, watch=watch)
        text, markup = cards.market_card(page, data)
        # /market is the only surface that sends HTML: its tables live in <pre>
        # blocks, and every dynamic string in them is escaped by cards.
        await self._reply(context, text, markup, parse_mode="HTML")

    async def _market_callback(self, query, args: list[str]) -> None:
        watch, page = market_target(args, self._market_scope())
        if page is None:
            await self._show_market_chooser(query)
            return
        if watch is not None and watches.get_watch(self.conn, watch) is None:
            await query.answer("That watch was dropped.")
            await self._show_market_chooser(query)
            return
        data = market.page_data(self.conn, page, watch=watch)
        text, markup = cards.market_card(page, data)
        await self._edit_market(query, text, markup, view=f"mk:{watch}:{page}")

    async def _render_market(self, query, text: str, markup: dict, view=None) -> None:
        """A card whose tables live inside <pre>, so it renders as HTML."""
        await self._render(query, text, markup, parse_mode="HTML", view=view, ack=False)

    async def _edit_market(self, query, text: str, markup: dict, view=None) -> None:
        await self._render_market(query, text, markup, view=view)
        await query.answer()

    async def _enrich_listing(self, listing_id: str, *, throttle: bool = True) -> bool:
        """Fill a car's stored facts the first time it is opened.

        The poll loop only enriches listings it is about to alert on, so a row
        that arrived any other way stays bare forever. Reading it here bounds
        the cost by attention: one request for a car someone actually looked
        at, and never again once its facts are stored.

        A page we already hold is re-parsed instead of re-fetched (no request),
        rapid taps are throttled, reads are serialized, and a failure returns
        False so the card still renders with its unknowns. `throttle=False` is
        for a screen sweep, which spaces its own reads rather than being cut
        off by the gap that exists to stop one tap firing twice.
        """
        listing = store.get_listing(self.conn, listing_id)
        if listing is None:
            return False
        if listing.get("posted_at") and listing.get("miles") and listing.get("attrs"):
            return False  # already complete: nothing to gain
        stored = store.get_detail_html(self.conn, listing_id)
        if stored:
            store.update_detail(
                self.conn,
                listing_id,
                scraper.parse_detail_page(stored),
                photo_url=scraper.extract_photo_url(stored),
                html=stored,
            )
            return True
        now = time.monotonic()
        if throttle and now - self._last_detail_fetch < ON_DEMAND_GAP:
            return False  # a second tap in the same breath reuses the first read
        self._last_detail_fetch = now
        async with self._detail_lock, scraper.make_client(timeout=8.0) as client:
            result = await scraper.enrich_one(client, listing_id, listing["url"])
        if result is None:
            return False
        store.update_detail(
            self.conn,
            listing_id,
            result.info,
            photo_url=result.photo_url,
            html=result.html,
        )
        log.info("on-demand detail read for %s", listing_id)
        return True

    async def _car_callback(self, query, watch: str, listing_id: str) -> None:
        """`cc:<watch>:<listing_id>` - everything the watcher stored about one car.

        Opening a car is the moment it can become a real record: if nobody has
        read its detail page yet, this tap is its one chance.
        """
        scope = self._car_scope(watch)
        detail = market.car_detail(self.conn, listing_id, watch=scope)
        if detail is None:
            await query.answer("That listing is gone.")
            return
        # Named, so a poll knows this screen is not the dashboard to redraw.
        view = f"cc:{watch}:{listing_id}"
        if detail.get("posted_at") and detail.get("miles"):
            text, markup = cards.car_card(detail, scope)
            await self._edit_market(query, text, markup, view=view)
            return
        await query.answer("Reading this car's page\u2026")
        if await self._enrich_listing(listing_id):
            detail = market.car_detail(self.conn, listing_id, watch=scope) or detail
        text, markup = cards.car_card(detail, scope)
        await self._render_market(query, text, markup, view=view)

    @staticmethod
    def _car_scope(watch: str | None) -> str | None:
        """`-` in a car callback means the unscoped pool, not a watch named '-'."""
        return None if watch in (None, cards.NO_WATCH) else watch

    async def _enrich_screen(self, items: list[dict]) -> int:
        """Read a few bare cards on the screen the owner is looking at.

        Returns how many rows gained facts. Complete cards are skipped, a row
        whose page we already hold is re-parsed for free, and the rest are
        spaced by ON_DEMAND_GAP so a sweep never bursts requests. Bounded by
        SCREEN_ENRICH: the next tap reads the next few, so browsing a band
        fills it in without the bot ever fetching what nobody looked at.
        """
        bare = [
            car
            for car in items
            if not (car.get("posted_at") and car.get("miles"))
        ][:SCREEN_ENRICH]
        filled = 0
        for index, car in enumerate(bare):
            listing_id = car["listing_id"]
            offline = store.get_detail_html(self.conn, listing_id) is not None
            if index and not offline:
                await asyncio.sleep(ON_DEMAND_GAP)  # politeness: between reads
            if await self._enrich_listing(listing_id, throttle=index == 0):
                filled += 1
        return filled

    async def _cars_callback(self, query, watch: str, token: str | None) -> None:
        """`cr:<watch>:<band><page>` - one screen of individual cars.

        The screen is drawn first from what is already stored, then a few of
        its cards are read: a tap must never wait on the network for its own
        answer. If a read filled a card and the owner is still on this exact
        screen, it is redrawn once - the car page's rule, applied to a list.
        """
        scope = self._car_scope(watch)
        if scope is not None and watches.get_watch(self.conn, scope) is None:
            await query.answer("That watch was dropped.")
            await self._show_market_chooser(query)
            return
        band, index = market.parse_car_token(token)
        # The token rides in the view so a redraw after a read can never
        # overwrite the band or page the owner has since moved to. "-" is the
        # unscoped pool, the same token the callback namespace uses.
        view = f"cr:{scope or cards.NO_WATCH}:{market.car_token(band, index)}"
        data = market.page_data(self.conn, "car", watch=scope, band=band, index=index)
        text, markup = cards.car_list_card(data)
        await self._edit_market(query, text, markup, view=view)

        if not await self._enrich_screen(data["cars"]["items"]):
            return
        if not self.live.showing(view):
            return  # they moved on: never snap a reader back
        data = market.page_data(self.conn, "car", watch=scope, band=band, index=index)
        text, markup = cards.car_list_card(data)
        await self._render_market(query, text, markup, view=view)

    async def _show_market_chooser(self, query) -> None:
        text, markup = cards.market_watches_card(self._market_items())
        await self._render_plain(query, text, markup, view="mk:choose")

    def _seed_template(self) -> str | None:
        """Where a new search looks: the newest watch's city, zip and radius."""
        items = watches.list_watches(self.conn)
        if items:
            return max(items, key=lambda w: w.created_at or "").url
        return self.settings.seed_url

    async def _flow_callback(self, query, key: str) -> None:
        """A kind was picked: ask for its words, or start it straight away."""
        flow = flows.by_key(key)
        if flow is None:
            await query.answer("Unknown kind.")
            return
        await query.answer()
        self.pending_input = ("flow", flow.key)
        await self._render_plain(query, *cards.keywords_prompt_card(flow), view="flow")

    async def _create_from_flow(self, context, key: str, text: str) -> None:
        """Build the search from a flow plus words, then show the usual card."""
        flow = flows.by_key(key)
        template = self._seed_template()
        if flow is None or template is None:
            await self._reply(context, cards.usage_card(), cards.home_only(), view="usage")
            return
        keywords = None if text.strip() in ("-", "") else urlseed.parse_query_input(text)
        if flow.keywords_required and not keywords:
            self.pending_input = ("flow", flow.key)
            await self._reply(
                context, *cards.keywords_prompt_card(flow, reminder=True), view="flow"
            )
            return
        url = urlseed.build_search_url(template, flow.codes[0], keywords)
        existing = {w.name for w in watches.list_watches(self.conn)}
        seed = urlseed.find_seed(url, existing, any_noun=flow.noun)
        if seed is None:
            await self._reply(context, cards.usage_card(), cards.home_only(), view="usage")
            return
        self.pending_setup = seed
        card_text, markup = cards.setup_card(seed, seed.max_price, seed.max_miles)
        await self._reply(context, card_text, markup, view="st")

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Rename answers, URL pastes, and the usage fallback."""
        if not self._is_owner(update):
            return
        text = (update.message.text or "").strip()

        if self.pending_input is not None:
            field, name = self.pending_input
            if field == "flow":  # the picker asked for words, not a limit
                self.pending_input = None
                await self._create_from_flow(context, name, text)
                return
            await self._apply_custom(context, field, name, text)
            return

        if self.pending_rename_of is not None:
            old = self.pending_rename_of
            self.pending_rename_of = None
            try:
                if watches.rename_watch(self.conn, old, text):
                    await self._reply(context, f"Renamed to {watches.validate_name(text)}.")
                else:
                    await self._reply(context, f"A watch named {text!r} already exists - try another name.")
            except ValueError as exc:
                await self._reply(context, f"That name does not work: {exc}. Send another.")
            return

        existing = {w.name for w in watches.list_watches(self.conn)}
        seed = urlseed.find_seed(text, existing)
        if seed is None:
            await self._reply(context, cards.usage_card(), cards.home_only(), view="usage")
            return
        self.pending_setup = seed
        card_text, markup = cards.setup_card(seed, seed.max_price, seed.max_miles)
        await self._reply(context, card_text, markup, view="st")

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            return
        query = update.callback_query
        data = query.data or ""
        parts = data.split(":")
        # Whatever the owner tapped is the live message from now on: a card sent
        # before this existed (or one whose anchor was deleted) becomes the
        # anchor, so the next render edits something they can see.
        self.live.adopt(getattr(getattr(query, "message", None), "message_id", None))
        try:
            if parts[0] == "st":
                await self._setup_callback(query, parts)
            elif parts[0] == "fl" and len(parts) == 2:
                await self._flow_callback(query, parts[1])
            elif parts[0] == "hm" and len(parts) == 2:
                await self._home_callback(query, parts[1])
            elif parts[0] == "al" and len(parts) == 2:
                await self._alert_callback(query, parts[1])
            elif parts[0] == "mk":
                await self._market_callback(query, parts[1:])
            elif parts[0] == cards.CAR_LIST and len(parts) >= 2:
                await self._cars_callback(
                    query, parts[1], parts[2] if len(parts) > 2 else None
                )
            elif parts[0] == cards.CAR_ONE and len(parts) == 3:
                await self._car_callback(query, parts[1], parts[2])
            elif parts[0] == "wk" and parts[1:] == ["home"]:
                await self._watches_callback(query)
            elif parts[0] == "wk" and len(parts) == 3:
                await self._watch_callback(query, parts[1], parts[2])
            elif parts[0] == "tg" and len(parts) == 3:
                await self._triage_callback(query, parts[1], parts[2])
            else:
                await query.answer("Unknown action.")
        except Exception:  # noqa: BLE001 - a bad tap must never kill polling
            log.exception("callback failed: %s", data)
            await query.answer("Something went wrong - try again.")

    async def _apply_custom(
        self, context: ContextTypes.DEFAULT_TYPE, field: str, name: str, text: str
    ) -> None:
        """Apply a typed custom value to the pending setup card, then re-render."""
        seed = self.pending_setup
        if seed is None or seed.suggested_name != name:
            self.pending_input = None
            await self._reply(context, "That card expired - paste the URL again.")
            return
        if field == "price":
            value = urlseed.parse_price_input(text)
            if value is None:
                await self._reply(context, "Send a dollar amount, like 8500.")
                return
            seed = dataclasses.replace(seed, max_price=value)
        elif field == "miles":
            value = urlseed.parse_miles_input(text)
            if value is None:
                await self._reply(context, "Send a mileage, like 120k or 120000.")
                return
            seed = dataclasses.replace(seed, max_miles=value)
        elif field == "query":
            value = urlseed.parse_query_input(text)
            if value is None:
                await self._reply(
                    context, "Send at least one keyword - a make and model, like honda odyssey ex-l."
                )
                return
            # The URL is the only place the search's words live, so editing
            # keywords *is* rewriting the `query` param; the old version stays
            # in watch_history.
            seed = dataclasses.replace(
                seed,
                query=value,
                url=urlseed.replace_params(seed.url, query=value),
            )
        else:  # area
            postal, radius = urlseed.parse_area_input(text)
            if postal is None and radius is None:
                await self._reply(context, "Send a 5-digit zip or a radius, like 40 mi.")
                return
            if postal is not None:
                seed = dataclasses.replace(
                    seed,
                    postal=postal,
                    url=urlseed.replace_params(seed.url, postal=postal),
                )
            else:
                seed = dataclasses.replace(
                    seed,
                    radius_miles=radius,
                    url=urlseed.replace_params(seed.url, radius=str(radius)),
                )
        self.pending_setup = seed
        self.pending_input = None
        card_text, markup = cards.setup_card(seed, seed.max_price, seed.max_miles)
        await self._reply(context, card_text, markup, view="st")

    async def _setup_callback(self, query, parts: list[str]) -> None:
        """One setup-card tap, routed by its verb.

        The card is the only place a watch is created or its limits edited, so
        this is where the `st:` grammar turns into database writes. The verb
        decides which handler runs; everything shared lives in `_show_setup`
        and `_pending_seed` below.
        """
        tap = cards.parse_setup(parts)
        handlers = {
            "p": self._setup_budget,
            "m": self._setup_budget,
            "q": self._setup_keywords,
            "y": self._setup_purveyor,
            "a": self._setup_area,
            "rn": self._setup_rename,
            "go": self._setup_start,
        }
        handler = handlers.get(tap.verb)
        if handler is None:
            await query.answer("Unknown action.")
            return
        await handler(query, tap)

    async def _pending_seed(self, query, name: str) -> urlseed.Seed | None:
        """The setup card this tap belongs to, or None once the tap is answered.

        A tap carries the name its card was drawn with. If the pending seed
        names something else, the keyboard on screen is older than the state
        behind it - and answering nothing would leave the owner tapping a card
        that can never respond again.
        """
        seed = self.pending_setup
        if seed is None or seed.suggested_name != name:
            await query.answer("This card expired - paste the URL again.")
            return None
        return seed

    async def _show_setup(
        self,
        query,
        seed,
        price: int | None,
        miles: int | None,
        prompt: str | None = None,
    ) -> None:
        """Redraw the setup card, with the question that caused it on top."""
        text, markup = cards.setup_card(seed, price, miles)
        await self._render_plain(
            query, f"{prompt}\n\n{text}" if prompt else text, markup, view="st"
        )

    async def _setup_budget(self, query, tap: cards.SetupTap) -> None:
        """A price or mileage preset, or the button that asks for a typed one."""
        seed = await self._pending_seed(query, tap.name)
        if seed is None:
            return
        if tap.value == "c":
            field = "price" if tap.verb == "p" else "miles"
            self.pending_input = (field, tap.name)
            noun = (
                "max price in dollars (e.g. 8500)"
                if field == "price"
                else "mileage ceiling (e.g. 120k)"
            )
            # The ask rides on the card itself: a typed answer needs no second
            # bubble to explain what it is answering.
            await self._show_setup(
                query, seed, tap.price, tap.miles, prompt=f"\u270f\ufe0f Send the {noun}."
            )
            return
        value = int(tap.value)  # a preset amount: the card only offers numbers
        price = value if tap.verb == "p" else tap.price
        miles = value if tap.verb == "m" else tap.miles
        await self._show_setup(query, seed, price, miles)

    async def _setup_keywords(self, query, tap: cards.SetupTap) -> None:
        """Ask for the words this search should use, keeping every other filter."""
        seed = await self._pending_seed(query, tap.name)
        if seed is None:
            return
        self.pending_input = ("query", tap.name)
        await self._show_setup(
            query,
            seed,
            tap.price,
            tap.miles,
            prompt=(
                "\u270f\ufe0f Send the keywords for this search - a make and model,"
                " like honda odyssey ex-l."
            ),
        )

    async def _setup_purveyor(self, query, tap: cards.SetupTap) -> None:
        """Who may list it: owner, dealer, or anyone ('a', the default)."""
        seed = await self._pending_seed(query, tap.name)
        if seed is None:
            return
        purveyor = {"o": "owner", "d": "dealer"}.get(tap.value)  # 'a' -> anyone
        seed = dataclasses.replace(
            seed,
            owner_only=purveyor == "owner",
            # `purveyor` is the search's own filter, so it belongs in the URL
            # like the keywords do - not in a column that only some pages read.
            url=urlseed.replace_params(seed.url, purveyor=purveyor),
        )
        self.pending_setup = seed
        await self._show_setup(query, seed, tap.price, tap.miles)

    async def _setup_area(self, query, tap: cards.SetupTap) -> None:
        """A radius preset, or the button that asks for a zip or a radius."""
        seed = await self._pending_seed(query, tap.name)
        if seed is None:
            return
        if tap.value == "c":
            self.pending_input = ("area", tap.name)
            await self._show_setup(
                query,
                seed,
                tap.price,
                tap.miles,
                prompt="\u270f\ufe0f Send a 5-digit zip or a radius, like 40 mi.",
            )
            return
        radius = int(tap.value)
        seed = dataclasses.replace(
            seed,
            radius_miles=radius,
            url=urlseed.replace_params(seed.url, radius=str(radius)),
        )
        self.pending_setup = seed
        await self._show_setup(query, seed, tap.price, tap.miles)

    async def _setup_rename(self, query, tap: cards.SetupTap) -> None:
        """Rename the watch this card belongs to; the new name is typed next.

        No pending-card check: renaming targets the stored watch by name, so it
        does not depend on the card that carried the button.
        """
        self.pending_rename_of = tap.name
        text, markup = self._watches_view()
        await self._render_plain(
            query,
            "\u270f\ufe0f Send the new name (lowercase letters, digits, dashes)."
            f"\n\n{text}",
            markup,
            view="watches",
        )

    async def _setup_start(self, query, tap: cards.SetupTap) -> None:
        """Commit the card: create the watch, or update the limits of one."""
        seed = await self._pending_seed(query, tap.name)
        if seed is None:
            return
        try:
            created = watches.upsert_watch(
                self.conn, tap.name, seed.url, tap.price, tap.miles
            )
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        self.pending_setup = None
        miles_txt = f"{tap.miles // 1000}k mi" if tap.miles else "any miles"
        if created:
            text = (
                f"\u2705 Watching {tap.name} - \u2264${tap.price:,} \u00b7 {miles_txt}."
                " First scan starts now."
            )
        else:
            text = (
                f"\u270f\ufe0f Limits updated for {tap.name}"
                f" - \u2264${tap.price:,} \u00b7 {miles_txt}."
            )
        # Saving must not be a dead end: both surfaces are one tap away,
        # whether the card came from /watches or from a pasted URL.
        await self._render_plain(
            query,
            text,
            {
                "inline_keyboard": [
                    [
                        {"text": "\U0001f4e1 Watches", "callback_data": "wk:home"},
                        {
                            "text": "\U0001f4ca Market",
                            "callback_data": f"mk:{tap.name}:overview",
                        },
                    ]
                ]
            },
        )
        if created:
            self.on_watch_created(watches.get_watch(self.conn, tap.name))

    async def _watch_callback(self, query, name: str, action: str) -> None:
        watch = watches.get_watch(self.conn, name)
        if watch is None:
            await query.answer("No such watch - it may have been dropped.")
            return
        if action in ("pause", "resume"):
            watches.set_paused(self.conn, name, action == "pause")
        elif action == "drop":
            watches.delete_watch(self.conn, name)
        elif action == "edit":
            # Re-derive the seed from the stored URL so zip/radius light up too.
            base = urlseed.find_seed(watch.url, set()) or urlseed.Seed(
                url=watch.url, query=name, owner_only=False, suggested_name=watch.name
            )
            seed = dataclasses.replace(
                base,
                suggested_name=watch.name,
                max_price=watch.max_price,
                max_miles=watch.max_miles,
            )
            self.pending_setup = seed  # the preset taps validate against this
            text, markup = cards.setup_card(seed, watch.max_price, watch.max_miles)
            await self._render_plain(query, text, markup, view="st")
            return
        text, markup = self._watches_view()
        await self._render_plain(query, text, markup, view="watches")

    async def _triage_callback(self, query, listing_id: str, action: str) -> None:
        status = {
            "shortlist": store.STATUS_SHORTLISTED,
            "unshortlist": store.STATUS_NEW,
            "hide": store.STATUS_HIDDEN,
            "unhide": store.STATUS_NEW,
        }.get(action)
        if status is None:
            await query.answer("Unknown action.")
            return
        store.set_listing_status(self.conn, listing_id, status)
        # Swap the button on the card that was tapped. Prefer the message's own
        # keyboard: a car page has rows an alert card does not, and rebuilding
        # from alert_card would silently drop them.
        markup = None
        current = getattr(query.message, "reply_markup", None)
        if current is not None:
            markup = current.to_dict()
        if markup is None:
            listing = store.get_listing(self.conn, listing_id)
            if listing is not None:
                _, markup = cards.alert_card(listing, "")
        if markup is not None:
            await query.edit_message_reply_markup(
                cards.triage_confirmed(markup, listing_id, status)
            )
        verb = {
            store.STATUS_SHORTLISTED: "Shortlisted",
            store.STATUS_HIDDEN: "Hidden",
            store.STATUS_NEW: "Back in play",
        }[status]
        await query.answer(verb)
