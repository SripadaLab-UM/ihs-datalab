"""The knowledge base's catalog, with what the database has that it doesn't yet."""

from __future__ import annotations

import dataclasses
import time
from datetime import UTC, datetime
from pathlib import Path

import oracledb
import pytest
from oracledb import errors as oracledb_errors

from datalab.app import _LazyOracle
from datalab.data import catalog_gaps
from datalab.data.catalog import Catalog, Column, TableInfo, fill_gaps
from datalab.data.catalog_gaps import DAY_SECONDS, RETRY_SECONDS, CatalogGapFill
from datalab.data.catalog_source import CatalogSource
from tests.test_catalog_source import (  # noqa: F401 (lab is a fixture)
    Remote,
    check,
    fitbit,
    kb_files,
    lab,
    real,
    schema_file,
    sign_in,
    started,
    synced_clone,
)

GH_SQL = "SELECT SLEEPSTART, DURATION FROM IHS_2026.GH_SLEEP WHERE PARTICIPANTIDENTIFIER = :pid"


def gh_sleep(*columns: str) -> TableInfo:
    names = columns or ("PARTICIPANTIDENTIFIER", "SLEEPSTART", "DURATION")
    return TableInfo(
        "IHS_2026",
        "GH_SLEEP",
        "TABLE",
        "",
        [Column(n, "NUMBER") for n in names],
        ["PARTICIPANTIDENTIFIER"],
    )


def database() -> Catalog:
    """The database's own catalog: the knowledge base's table, with a column
    it doesn't have yet and other comments, and a table it doesn't have."""
    known = fitbit("IHS_2025", "PARTICIPANTIDENTIFIER", "RECORD_DATE", "TRACKERSTEPS", "SPO2")
    known.comment = "from the database"
    return Catalog([known, gh_sleep()])


# The merge ---------------------------------------------------------------------


def test_the_database_fills_tables_and_columns_the_knowledge_base_lacks() -> None:
    merged, gaps = fill_gaps(Catalog([fitbit()]), database())
    assert gaps.tables == ["IHS_2026.GH_SLEEP"] and gaps.columns == 1
    assert merged.names("IHS_2026") == ["GH_SLEEP"]
    fitbit_columns = merged.column_index()["IHS_2025"]["VFITBITDAILYDATA"]
    assert list(fitbit_columns) == ["PARTICIPANTIDENTIFIER", "RECORD_DATE", "TRACKERSTEPS", "SPO2"]
    # Where both have something, the knowledge base's wins.
    got = merged.get("IHS_2025.VFITBITDAILYDATA")
    assert got is not None and got.comment == "Fitbit daily summary"


def test_nothing_to_fill_leaves_it_as_it_is() -> None:
    merged, gaps = fill_gaps(Catalog([fitbit()]), Catalog([fitbit()]))
    assert gaps.tables == [] and gaps.columns == 0 and len(merged) == 1


def test_names_a_catalog_file_couldnt_hold_are_left_out() -> None:
    odd = TableInfo("IHS_2026", "GH SLEEP", "TABLE", "", [Column("A", "NUMBER")])
    builtin = gh_sleep("PARTICIPANTIDENTIFIER", "SYSDATE", 'BAD"NAME')
    merged, gaps = fill_gaps(Catalog([]), Catalog([odd, builtin]))
    assert gaps.tables == ["IHS_2026.GH_SLEEP"]
    assert list(merged.column_index()["IHS_2026"]["GH_SLEEP"]) == ["PARTICIPANTIDENTIFIER"]


# The catalog source --------------------------------------------------------------


def test_the_gaps_stay_filled_after_the_knowledge_base_is_read_again(tmp_path: Path) -> None:
    settings = real(tmp_path)
    remote = Remote(tmp_path, kb_files())
    clone = synced_clone(settings, remote)
    catalog = Catalog([])
    source = CatalogSource(settings, catalog)
    source.load()
    assert source.fills_from_database
    gaps = source.fill_from_database(database(), "2026-12-11T12:00:00+00:00")
    assert gaps.tables == ["IHS_2026.GH_SLEEP"] and catalog.names("IHS_2026") == ["GH_SLEEP"]

    # Once the knowledge base has it, it's no longer a gap.
    remote.write({"generated/schema/IHS_2026/GH_SLEEP.yml": schema_file(gh_sleep())}, "Add GH")
    clone.sync()
    assert source.refresh() is True
    assert catalog.names("IHS_2026") == ["GH_SLEEP"]
    assert source.gaps.tables == [] and source.gaps.columns == 1


def test_the_database_alone_lets_queries_be_checked_before_a_sync(tmp_path: Path) -> None:
    catalog = Catalog([])
    source = CatalogSource(real(tmp_path), catalog)
    assert source.load() is False
    source.fill_from_database(database(), "2026-12-11T12:00:00+00:00")
    assert len(catalog) == 2 and catalog.missing is None


def test_practice_and_a_maintainers_folder_dont_fill_from_the_database(tmp_path: Path) -> None:
    practice = dataclasses.replace(real(tmp_path), profile="practice")
    folder = real(tmp_path, catalog_dir=tmp_path / "mine")
    for settings in (practice, folder):
        catalog = Catalog([])
        source = CatalogSource(settings, catalog)
        assert not source.fills_from_database
        assert source.fill_from_database(database(), "x").tables == []
        assert len(catalog) == 0


# Once a day ----------------------------------------------------------------------


def test_it_reads_again_in_a_day_and_after_a_failure_sooner(tmp_path: Path) -> None:
    catalog = Catalog([])
    source = CatalogSource(real(tmp_path), catalog)
    when = datetime(2026, 12, 11, 12, tzinfo=UTC)
    reads: list[Exception | Catalog] = [OSError("no route to host"), database()]

    def read() -> Catalog:
        got = reads.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    fill = CatalogGapFill(source, read, now=lambda: when)
    assert fill.once() == RETRY_SECONDS and fill.problem == "OSError: no route to host"
    assert fill.once() == DAY_SECONDS and fill.problem is None
    assert source.database_read_at == "2026-12-11T12:00:00+00:00"
    assert catalog.names("IHS_2026") == ["GH_SLEEP"]


def test_a_wrong_password_stops_the_tries(tmp_path: Path) -> None:
    source = CatalogSource(real(tmp_path), Catalog([]))

    def read() -> Catalog:
        raise oracledb.DatabaseError(oracledb_errors._Error("ORA-01017: logon denied"))

    fill = CatalogGapFill(source, read)
    assert fill.once() is None and "ORA-01017" in (fill.problem or "")


# In the app ----------------------------------------------------------------------


@pytest.mark.usefixtures("lab")
def test_the_real_datalab_finds_new_tables_in_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_gaps, "FIRST_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(_LazyOracle, "build_catalog", lambda _: database())
    settings = real(tmp_path)
    assert settings.oracle is not None
    cohorts = settings.oracle.allowed_schemas | {"IHS_2026"}
    oracle = dataclasses.replace(settings.oracle, allowed_schemas=cohorts)
    with started(dataclasses.replace(settings, oracle=oracle)) as client:
        sign_in()
        client.post("/api/knowledge/sync")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = client.get("/api/catalog/status").json()
            if status["from_database"]["read_at"]:
                break
            time.sleep(0.05)
        assert status["from_database"]["tables"] == ["IHS_2026.GH_SLEEP"]
        assert status["from_database"]["columns"] == 1
        result = check(client, GH_SQL)
        assert result["ok"] is True, result
