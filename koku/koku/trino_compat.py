"""Trino client types with placeholders for the PostgreSQL-only on-prem path."""
from koku import settings

__all__ = ["TrinoError", "TrinoExternalError", "TrinoQueryError", "TrinoUserError"]

if settings.ONPREM:

    class TrinoError(Exception):
        """Placeholder for the unavailable on-prem Trino client exception."""

    class TrinoExternalError(TrinoError):
        """Placeholder for the unavailable on-prem Trino client exception."""

    class TrinoQueryError(TrinoError):
        """Placeholder for the unavailable on-prem Trino client exception."""

    class TrinoUserError(TrinoError):
        """Placeholder for the unavailable on-prem Trino client exception."""

else:
    from trino.exceptions import Error as TrinoError
    from trino.exceptions import TrinoExternalError
    from trino.exceptions import TrinoQueryError
    from trino.exceptions import TrinoUserError
