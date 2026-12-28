"""The one-time link that ``/oymessage`` gives in a chat. It opens nothing until the person says yes in that chat.

The key store holds at most one, in its own ``chat`` slot. A bridge from before 25.12 may still run on the same file and
would turn any row of ``tickets`` into a key without a question, so the link is never there.

    made -> asks (one browser is bound, the chat is asked) -> yes -> a device session
                                                            -> declined | two-browsers

The functions change the state inside the caller's store write, so two requests at once cannot both be first.
"""

import hmac
import secrets
from dataclasses import dataclass

CHAT_SECONDS = 5 * 60
YES, DECLINED, TWO_BROWSERS = "yes", "declined", "two-browsers"
LET_IN = object()


@dataclass(frozen=True)
class Waiting:
    """The browser is bound and the chat has not answered. The page and the question show the same ``number``."""

    number: str
    expires: float


def make(state, ticket_digest, profiles, moment):
    """The new link takes the slot, which ends the one before it."""
    state["chat"] = {"ticket": ticket_digest, "profiles": list(profiles), "issued": moment,
                     "expires": moment + CHAT_SECONDS, "asks": None, "said": None}


def named(state, ticket_digest):
    link = state["chat"]
    return link if link is not None and hmac.compare_digest(link["ticket"], ticket_digest) else None


def live(state, ticket_digest, moment):
    """The link while its five minutes run. A clock set back to before the link was made ends it too."""
    link = named(state, ticket_digest)
    return link if link is not None and link["issued"] <= moment < link["expires"] else None


def knock(link, secret_digest, label):
    """One request of a browser: LET_IN, Waiting, or the word for why the link is over.

    The first secret binds the link. Any other request with the same link, before or after the yes, ends it for both,
    because nobody can tell which of the two browsers is the person's. A site without secrets cannot be bound.
    """
    if link["said"] in (DECLINED, TWO_BROWSERS):
        return link["said"]
    if secret_digest is None or (link["asks"] and not hmac.compare_digest(link["asks"]["sha256"], secret_digest)):
        link["said"] = TWO_BROWSERS
        return TWO_BROWSERS
    if link["asks"] is None:
        link["asks"] = {"sha256": secret_digest, "label": label, "number": str(10 + secrets.randbelow(90))}
    return LET_IN if link["said"] == YES else Waiting(link["asks"]["number"], link["expires"])


def answer(link, asks, yes):
    """What the person said about the browser they were asked about. False when that question is over."""
    if link["said"] is not None or link["asks"] != asks:
        return False
    link["said"] = YES if yes else DECLINED
    return True
