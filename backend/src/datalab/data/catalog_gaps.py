"""Fill the knowledge base's catalog's gaps from the database, once a day.

The catalog in the lab knowledge base (`generated/schema`) is an export,
refreshed by hand, so a table added to the database since isn't in it, and
no query can name it. The real DataLab reads the database's own catalog
views for the allowed schemas (tables, columns, comments, primary keys:
metadata only, never a row, the same read as `datalab catalog
--from-database`) when it starts and then once a day, and the catalog source
adds what's missing (catalog_source.py `fill_from_database`).

A read that fails (no VPN, no password saved yet) is tried again in
RETRY_SECONDS. A wrong password, or a locked or expired account, stops the
tries until DataLab starts again: trying again would only lock the account.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from datalab.data.autocatalog import _stops
from datalab.data.catalog import Catalog
from datalab.data.catalog_source import CatalogSource

log = logging.getLogger(__name__)

DAY_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 15 * 60
# After startup, so DataLab is up before it asks the database anything.
FIRST_DELAY_SECONDS = 5.0


class CatalogGapFill:
    def __init__(
        self,
        source: CatalogSource,
        read: Callable[[], Catalog],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._source = source
        self._read = read
        self._now = now
        self._stop = threading.Event()
        # Why the last read failed, for Settings; None after one worked.
        self.problem: str | None = None

    def once(self) -> float | None:
        """Read the database's catalog and fill the gaps. The seconds until
        the next read, or None to stop trying."""
        try:
            database = self._read()
        except Exception as error:
            stop = _stops(error)
            self.problem = f"{type(error).__name__}: {error}".splitlines()[0][:300]
            log.warning(
                "Couldn't read the database's catalog to fill the knowledge base's gaps%s: %s",
                " (not trying again until DataLab restarts)" if stop else "",
                self.problem,
            )
            return None if stop else RETRY_SECONDS
        self.problem = None
        self._source.fill_from_database(database, self._now().isoformat(timespec="seconds"))
        return DAY_SECONDS

    def start(self) -> None:
        threading.Thread(target=self._run, name="catalog-gap-fill", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        wait: float | None = FIRST_DELAY_SECONDS
        while wait is not None and not self._stop.wait(wait):
            try:
                wait = self.once()
            except Exception:  # a bug here: DataLab keeps running, the catalog as it is
                log.exception("Filling the catalog's gaps from the database failed")
                wait = RETRY_SECONDS
