"""``/oymessage`` in the person's private Telegram chat with their own Hermes: a link for their phone, then one question.

The command gives the link and returns, so the chat stays usable. A thread waits for a browser to open the link and
asks in that same chat. Only this thread can say yes to the store, and it lives in the gateway's memory: after a restart
nobody can, and the link dies unanswered.
"""

import contextvars
import logging
import os
import threading
import time
from contextlib import suppress
from urllib.parse import urlsplit

from .chat_link import CHAT_SECONDS, DECLINED, TWO_BROWSERS, YES
from .pairing import PairingStore, StoreUnsafe, connect_link, ticket_profiles
from .service import current_profile

logger = logging.getLogger(__name__)

LOOK_SECONDS = 0.5
# Telegram can report a successful edit without changing the text in the first second after a send.
EDIT_DELAY = 1.1
SETUP, PAIR, DOCTOR = ("hermes oymessage setup", "hermes oymessage pair --link", "hermes oymessage doctor")

WORDS = {
    "not-telegram": (f"Телефон подключается с компьютера. Выполните на нём: {PAIR}",
                     f"Connect the phone from the computer. Run there: {PAIR}"),
    "not-private": ("Эта команда работает только в личном чате с ботом.", "This command works only in a private chat with the bot."),
    "not-admin": ("Извините, телефон может подключить только владелец этого Hermes.",
                  "Sorry, only the owner of this Hermes can connect a phone."),
    "no-admin": (f"Hermes не знает, кто здесь главный, поэтому подключите телефон с компьютера: {PAIR}",
                 f"Hermes cannot tell who is in charge here, so connect the phone from the computer: {PAIR}"),
    "not-ready": (f"Этот Hermes ещё не готов к телефону. Выполните на компьютере: {SETUP}",
                  f"This Hermes is not ready for a phone yet. Run on the computer: {SETUP}"),
    "no-road": (f"Телефон не дотянется до компьютера: его адрес работает только на нём самом. Включите на компьютере Tailscale и выполните: {SETUP}",
                f"The phone cannot reach the computer: its address works only on the computer itself. Turn on Tailscale there and run: {SETUP}"),
    "store": (f"Hermes никого не подключает, потому что не доверяет своему файлу ключей. Выполните на компьютере: {DOCTOR}",
              f"Hermes connects nobody, because it does not trust its key file. Run on the computer: {DOCTOR}"),
    "too-many": ("Слишком много ссылок подряд. Подождите минуту.", "Too many links in a row. Wait a minute."),
    "link": ("[Подключить телефон]({link})\n\nСсылка работает 5 минут и один раз, никому её не пересылайте. Если страница открылась "
             "внутри Telegram, выберите в её меню «Открыть в браузере». Когда нажмёте «Подключить», я спрошу здесь, пускать ли этот телефон.",
             "[Connect the phone]({link})\n\nThe link works once, for 5 minutes. Do not forward it. If the page opened inside "
             "Telegram, choose “Open in browser” in its menu. When you press “Connect”, I will ask here whether to let this phone in."),
    "not-sent": ("Не получилось отправить ссылку. Напишите /oymessage ещё раз.", "The link could not be sent. Write /oymessage again."),
    "unconfirmed": ("Не получил подтверждения. Телефон не подключён. Для новой ссылки напишите /oymessage.",
                    "I got no confirmation. The phone is not connected. For a new link, write /oymessage."),
    "closed": ("Эта ссылка больше не работает.", "This link no longer works."),
    "phone": ("Подключить этот телефон?", "Connect this phone?"),
    "device": ("Подключить это устройство? Это не телефон.", "Connect this device? It is not a phone."),
    "number": ("{label}\nНа его экране сейчас число {number}. Если вы видите другое число или не видите никакого, ответьте «Нет».",
               "{label}\nIts screen shows the number {number} now. If you see another number or none, answer “No”."),
    "yes": ("Да", "Yes"),
    "no": ("Нет", "No"),
    "go-back": ("Хорошо. Вернитесь на страницу, она подключится сама.", "Good. Go back to the page, it connects by itself."),
    "connected": ("Подключено: {label}. Отключить можно в Оу: «Настройки», «Устройства».",
                  "Connected: {label}. You can disconnect it in Oy: Settings, Devices."),
    DECLINED: ("Не подключаю. Ссылка больше не работает.", "Not connected. The link no longer works."),
    TWO_BROWSERS: ("Эту ссылку открыли два браузера, поэтому я никого не подключил. Напишите /oymessage ещё раз и никому не пересылайте ссылку.",
                   "Two browsers used this link, so I connected neither. Write /oymessage again and do not forward the link."),
    "unclear": ("В чате был открыт ещё один вопрос, и ответ мог относиться к нему, поэтому я никого не подключил. Ответьте на тот вопрос и напишите /oymessage ещё раз.",
                "Another question was open in this chat and the answer could belong to it, so I connected nobody. Answer that question, then write /oymessage again."),
    "unopened": (f"Пять минут прошли, ссылку никто не использовал. Новая: /oymessage. Если страница писала, что ссылка не работает, выполните на компьютере: {SETUP}",
                 f"Five minutes have passed and nobody used the link. For a new one: /oymessage. If the page said the link does not work, run on the computer: {SETUP}"),
    "late": ("Пять минут прошли, телефон не подключён. Новая ссылка: /oymessage", "Five minutes have passed, the phone is not connected. For a new link: /oymessage"),
}


def words():
    """The texts in the language chosen for this Hermes. Nobody chose: Russian, the language the app starts in."""
    chosen = None
    with suppress(Exception):  # the language is never a reason to fail
        from hermes_cli.config import read_user_config_raw

        # The file itself: Hermes's own reading says "en" when nobody chose.
        config = read_user_config_raw(current_profile()[0] / "config.yaml")
        chosen = os.environ.get("HERMES_LANGUAGE") or (config.get("display") or {}).get("language")
    column = 1 if chosen and chosen != "ru" else 0
    return {name: pair[column] for name, pair in WORDS.items()}


def refused(source):
    """Why this sender gets no link, or None. Whatever cannot be told for sure is a refusal."""
    platform = getattr(source, "platform", None)
    if getattr(platform, "value", platform) != "telegram":
        return "not-telegram"
    try:
        from gateway.run import _gateway_runner_ref
        from gateway.slash_access import is_private_chat, policy_for_runner_source
    except ImportError:
        return "not-telegram"
    person = str(source.user_id or "")
    # In a private Telegram chat the chat carries the person's own number, so the link reaches nobody else.
    if not person or not is_private_chat(source) or str(source.chat_id) != person:
        return "not-private"
    # A bot is nobody's admin, and behind a relay the sender's number is the relay's word.
    if getattr(source, "is_bot", False) or getattr(source, "delivered_via_upstream_relay", False):
        return "not-admin"
    policy = policy_for_runner_source(_gateway_runner_ref(), source)
    if not policy.enabled:  # Without a list Hermes calls everybody an admin.
        return "no-admin"
    return None if person in policy.admin_user_ids else "not-admin"


def another_question(session_key):
    """True when the chat has a second open question, so a typed yes could have been meant for it."""
    from approval.clarify_gateway import get_pending_for_session

    return get_pending_for_session(session_key, include_choice_prompts=True) is not None


def awaiting_answer(store, ticket, end):
    link, live = store.chat_link_state(ticket)
    return live and link["said"] is None and time.monotonic() < end


class Command:
    def __init__(self, ctx):
        from .bridge import RefusalBudget

        self.ctx = ctx
        self.budget = RefusalBudget(burst=5, seconds=60.0)  # as many as a paired browser may make
        self.asking = threading.Lock()
        self.outbound = threading.Lock()
        self.current = None
        self.edit_after = 0

    def __call__(self, _raw_args, source=None, session_key=""):
        say = words()
        why = refused(source)
        if why is None and not self.budget.take():
            why = "too-many"
        if why is not None:
            return say[why]
        from hermes_cli.config import read_user_config_raw

        from .bridge import LOOPBACK, opt_in_settings

        home, profile = current_profile()
        try:
            config = read_user_config_raw(home / "config.yaml")
            settings = opt_in_settings(config)
            if settings is None:
                return say["not-ready"]
            profiles = ticket_profiles(None, profile, settings)
            connect_link(config, "x" * 43, profile=profile)
        except ValueError:
            return say["not-ready"]
        if urlsplit(settings.connect_url).hostname in LOOPBACK:
            return say["no-road"]
        store = PairingStore(home)
        with self.outbound:
            try:
                ticket = store.issue_chat_link(profiles)
            except (StoreUnsafe, OSError):
                return say["store"]
            self.current = ticket
            note = self.post(say["link"].format(link=connect_link(config, ticket, profile=profile)))
            if not note.ok:
                self.current = None
                store.drop_chat_link(ticket)
                return say["not-sent"]
        # The copied context keeps the chat bound, so the question can only go to the chat the command came from.
        threading.Thread(target=contextvars.copy_context().run, args=(self.see_through, store, ticket, note, session_key, say),
                         name="oymessage-chat-link", daemon=True).start()
        return None

    def post(self, text):
        note = self.ctx.post_message(text)
        self.edit_after = time.monotonic() + EDIT_DELAY
        return note

    def close_note(self, note, text):
        while True:
            with self.outbound:
                delay = self.edit_after - time.monotonic()
                if delay <= 0:
                    note.edit(text)
                    self.edit_after = time.monotonic() + EDIT_DELAY
                    return
            time.sleep(delay)

    def see_through(self, store, ticket, note, session_key, say):
        try:
            ending = self.wait(store, ticket, session_key, say)
        except Exception as exc:  # The store lets nobody in without a yes, so a failure here only ends the link.
            logger.warning("OyMessage chat link ended: %s", type(exc).__name__)
            ending = "store" if isinstance(exc, (StoreUnsafe, OSError)) else "unconfirmed"
        label = None
        with suppress(StoreUnsafe, OSError):
            if ending not in (DECLINED, TWO_BROWSERS):  # Those stay on file, so the waiting page can say why.
                store.drop_chat_link(ticket)
            label = store.connected_by(ticket)
        self.close_note(note, say["closed"])
        with self.outbound:
            if self.current != ticket:
                return
            self.current = None
            if label:
                self.post(say["connected"].format(label=label))
            elif ending != "gone":
                self.post(say[ending])

    def wait(self, store, ticket, session_key, say):
        """How the link ended. This clock cannot be set back, unlike the one the store compares with."""
        end = time.monotonic() + CHAT_SECONDS
        told = False
        while True:
            link, live = store.chat_link_state(ticket)
            if link is None:
                return "gone"
            if link["said"] in (DECLINED, TWO_BROWSERS):
                return link["said"]
            if not live or time.monotonic() >= end:
                return "late" if link["asks"] else "unopened"
            if link["said"] == YES and not told:
                told = True
                with self.outbound:
                    if self.current == ticket:
                        self.post(say["go-back"])
            if link["asks"] is None or link["said"] == YES:
                time.sleep(LOOK_SECONDS)
                continue
            # A replacement waits for the previous Hermes waiter to retire its own question.
            with self.asking:
                if not awaiting_answer(store, ticket, end):
                    continue
                if another_question(session_key):
                    return "unclear"
                said = self.ask(store, ticket, end, link["asks"], say)
            if not awaiting_answer(store, ticket, end):
                continue
            if said is None:
                return "unconfirmed"
            if said == YES and another_question(session_key):
                return "unclear"
            store.answer_chat_link(ticket, link["asks"], said == YES)

    def ask(self, store, ticket, end, asks, say):
        from tools.context import set_interrupt

        phone = asks["label"].endswith(("iPhone", "iPad", "Android"))
        question = f"{say['phone' if phone else 'device']}\n{say['number'].format(**asks)}"
        # Hermes checks its calling thread's interrupt even with an unlimited clarify timeout.
        # Only this link uses that thread. Clearing the session would cancel other questions too.
        waiter = threading.get_ident()
        done = threading.Event()

        def watch():
            while not done.wait(LOOK_SECONDS):
                try:
                    if awaiting_answer(store, ticket, end):
                        continue
                except (StoreUnsafe, OSError):
                    pass
                set_interrupt(True, waiter)
                return

        watcher = threading.Thread(target=watch, name="oymessage-question", daemon=True)
        watcher.start()
        try:
            return self.ctx.ask_choice(question, [{"value": YES, "label": say["yes"]}, {"value": "no", "label": say["no"]}])
        finally:
            done.set()
            watcher.join()
            set_interrupt(False, waiter)


def register_chat_command(ctx):
    """False on a Hermes that cannot post into the chat or ask there: the command does not exist then."""
    if not all(callable(getattr(ctx, name, None)) for name in ("register_command", "ask_choice", "post_message")):
        return False
    try:
        ctx.register_command("oymessage", Command(ctx), description="Подключить телефон к Оу / Connect a phone to OyMessage",
                             busy_policy="dispatch")
    except TypeError:
        return False
    return True
