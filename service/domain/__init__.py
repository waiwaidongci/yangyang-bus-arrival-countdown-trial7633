"""Versioned intake, publishing, live exclusions, decisions and observations."""
from enum import StrEnum


class Operation(StrEnum):
    UPSERT = "upsert"
    WITHDRAW = "withdraw"


class Availability(StrEnum):
    READY = "ready"
    NO_MATCH = "no_match"
    EMPTY_RELEASE = "empty_release"
    ALL_EXCLUDED = "all_excluded"
