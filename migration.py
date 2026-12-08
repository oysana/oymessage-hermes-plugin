"""Bridge lists that installs enabled before 05.12 implied.

The bridge applies them in memory when a config has no explicit list, and
``oymessage setup`` writes them out only when a person runs it.
"""

from .pairing import SITE_ORIGINS

LEGACY_ORIGINS = (*SITE_ORIGINS, "http://127.0.0.1:5181", "http://127.0.0.1:5182")
LEGACY_PROFILES = ("h2", "jqecea", "sqecea", "yqecea", "omh-tui")
