"""One bot message per chat: edit it or replace it, never accumulate (ADR-014).

Telegram never forgets: every card a bot sends stays in the chat, and its
keyboard stays tappable long after the card is stale. This module owns the
single live message every surface renders into, so a chat holds the bot's
current screen instead of its whole history.

The anchor's id lives in the `meta` table, so a restart edits the message that
is already there instead of posting a second one.
"""

from __future__ import annotations

import logging

from telegram.error import BadRequest

from mcraigs.v2 import store

log = logging.getLogger(__name__)

ANCHOR_KEY = "ui:message"
VIEW_KEY = "ui:view"  # which screen the live message is holding
NOT_MODIFIED = "not modified"  # Telegram's way of saying "already like that"


class LiveMessage:
    """The one message the bot keeps alive in a chat."""

    def __init__(
        self, bot, chat_id: int, conn=None, key: str = ANCHOR_KEY  # noqa: ANN001
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.conn = conn
        self.key = key
        self.message_id: int | None = self._load()
        self.view: str | None = self._load_view()

    # ---- the anchor -----------------------------------------------------

    def _load(self) -> int | None:
        if self.conn is None:
            return None
        value = store.get_meta(self.conn, self.key)
        return int(value) if value and value.isdigit() else None

    def _remember(self, message_id: int | None) -> None:
        self.message_id = message_id
        if self.conn is not None:
            store.set_meta(
                self.conn, self.key, "" if message_id is None else str(message_id)
            )

    def _load_view(self) -> str | None:
        if self.conn is None:
            return None
        return store.get_meta(self.conn, VIEW_KEY) or None

    def _remember_view(self, view: str | None) -> None:
        """Which screen is on the glass, so a background redraw can leave it be.

        A poll must be able to refresh the dashboard, and must never yank the
        owner out of a car page while they are reading one.
        """
        self.view = view
        if self.conn is not None:
            store.set_meta(self.conn, VIEW_KEY, view or "")

    def showing(self, view: str) -> bool:
        """True when the live message is holding that screen."""
        return self.view == view

    def adopt(self, message_id: int | None) -> None:
        """A tap on any bot message makes *that* message the live one.

        Old messages from before this existed (or from a deleted anchor) are
        still usable: whoever was tapped becomes the anchor from now on.
        """
        if message_id is not None and message_id != self.message_id:
            self._remember(message_id)

    # ---- rendering ------------------------------------------------------

    async def show(
        self,
        text: str,
        markup=None,  # noqa: ANN001
        parse_mode=None,  # noqa: ANN001
        photo_url=None,  # noqa: ANN001
        view: str | None = None,
    ) -> None:
        """Render a card into the live message, replacing it when it is gone.

        `view` names the screen, so the bot knows what is on the glass: a poll
        may redraw the dashboard, and must never redraw over a car page.
        """
        if photo_url and await self._show_photo(text, markup, photo_url):
            self._remember_view(view)
            return
        if self.message_id is not None and await self._edit(text, markup, parse_mode):
            self._remember_view(view)
            return
        await self._send(text, markup, parse_mode)
        self._remember_view(view)

    async def _edit(self, text, markup, parse_mode) -> bool:  # noqa: ANN001
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                reply_markup=markup,
                parse_mode=parse_mode,
            )
            return True
        except BadRequest as exc:
            if NOT_MODIFIED in str(exc).lower():
                return True  # the card already says this: never an error
            log.debug("live message %s is stale: %s", self.message_id, exc)
        except Exception:  # noqa: BLE001 - a dead anchor must not break a handler
            log.warning("live message edit failed", exc_info=True)
        # A photo card cannot become a text card, and a message the owner
        # deleted is gone: either way it is replaced, not left behind.
        await self._delete()
        return False

    async def _send(self, text, markup, parse_mode) -> None:  # noqa: ANN001
        message = await self.bot.send_message(
            chat_id=self.chat_id,
            text=text,
            reply_markup=markup,
            parse_mode=parse_mode,
        )
        self._remember(getattr(message, "message_id", None))

    async def _show_photo(self, text, markup, photo_url) -> bool:  # noqa: ANN001
        try:
            message = await self.bot.send_photo(
                chat_id=self.chat_id,
                photo=photo_url,
                caption=text,
                reply_markup=markup,
            )
        except Exception:  # noqa: BLE001 - craigslist blocks hotlinking
            log.warning("photo send failed; falling back to text card")
            return False
        await self._delete()  # the text card it replaces is gone, not stacked
        self._remember(getattr(message, "message_id", None))
        return True

    async def _delete(self) -> None:
        message_id = self.message_id
        self._remember(None)
        if message_id is None or self.bot is None:
            return
        try:
            await self.bot.delete_message(chat_id=self.chat_id, message_id=message_id)
        except Exception:  # noqa: BLE001 - too old or already gone: not fatal
            log.debug("could not delete live message %s", message_id, exc_info=True)
