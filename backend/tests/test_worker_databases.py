"""Each checkout and pytest-xdist worker gets its own `<name>_<tag>[_<worker>]_test` database
(tests/conftest.py)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from tests.conftest import (
    CHECKOUT_TAG,
    SAFE_DB_NAME,
    checkout_tag,
    drop_statements,
    run_stamp,
    stale_worker_databases,
    worker_database_url,
)

BASE = "postgresql+psycopg://journal:s3cret@127.0.0.1:5432/trading_journal_test"


TAG = "c1a2b3c"


def test_no_worker_gets_its_own_checkout_database() -> None:
    """Q-01: even a plain `pytest` (no xdist) never runs in the shared base DB."""
    assert make_url(worker_database_url(BASE, None, TAG)).database == "trading_journal_c1a2b3c_test"
    assert worker_database_url(BASE, "", TAG) == worker_database_url(BASE, None, TAG)


def test_worker_database_keeps_the_test_suffix_and_password() -> None:
    url = make_url(worker_database_url(BASE, "gw3", TAG))
    assert url.database == "trading_journal_c1a2b3c_gw3_test"
    assert url.password == make_url(BASE).password
    assert (url.host, url.port, url.username) == ("127.0.0.1", 5432, "journal")


def test_base_without_test_suffix_still_ends_in_test() -> None:
    base = BASE.replace("trading_journal_test", "trading_journal")
    assert make_url(worker_database_url(base, "gw0", TAG)).database == (
        "trading_journal_c1a2b3c_gw0_test"
    )


def test_two_checkouts_never_share_a_database() -> None:
    main = checkout_tag(Path("D:/Trading Scripts/WEB_application/backend"))
    worktree = checkout_tag(Path("D:/Trading Scripts/WEB_application-batch/backend"))
    assert main != worktree
    assert re.fullmatch(r"c[0-9a-f]{6}", main)
    assert checkout_tag(Path("D:/X/backend")) == checkout_tag(Path("d:/x/BACKEND"))  # Windows
    assert worker_database_url(BASE, "gw0", main) != worker_database_url(BASE, "gw0", worktree)


def test_default_tag_is_this_checkout() -> None:
    assert checkout_tag(Path(__file__).resolve().parent.parent) == CHECKOUT_TAG
    assert f"_{CHECKOUT_TAG}_" in (make_url(worker_database_url(BASE, "gw1")).database or "")


@pytest.mark.parametrize(
    ("name", "safe"),
    [("trading_journal_gw0_test", True), ('bad"name', False), ("a;drop", False), ("", False)],
)
def test_safe_database_name(name: str, safe: bool) -> None:
    assert (SAFE_DB_NAME.fullmatch(name) is not None) is safe


NOW = datetime(2026, 11, 19, 22, 0, tzinfo=UTC)
OWN = "trading_journal_test"


def test_run_stamp_of_one_off_and_fixed_names() -> None:
    assert run_stamp("tj_m705_20261115194506_33f314_gw3_test") == datetime(
        2026, 11, 15, 19, 45, 6, tzinfo=UTC
    )
    assert run_stamp("trading_journal_gw3_test") is None
    assert run_stamp("tj_x_20261399999999_ab_gw0_test") is None  # not a real time


def test_stale_worker_databases_only_old_one_off_worker_copies() -> None:
    names = [
        "tj_m705_20261115194506_33f314_gw3_test",  # 4 days old worker copy -> stale
        "tj_m705_20261119210000_aaaaaa_gw0_test",  # 1 h old, maybe a running QA run -> kept
        "tj_m705_20261115194506_33f314_test",  # the one-off base itself -> kept
        "trading_journal_gw3_test",  # fixed gate name -> kept
        "trading_journal_test",
        "trading_journal",
        "trading_journal_qa_m3",
        "tj_backup_restore_20261114203923_test",  # not a worker copy -> kept
        "trading_journal_c1a2b3c_gw0_test",  # per-checkout fixed name -> kept
        "trading_journal_c1a2b3c_test",  # per-checkout fixed no-xdist name -> kept
        "tj_m705_20261115194506_33f314_c9f8e7d_gw1_test",  # old per-checkout copy -> stale
        "tj_m705_20261115194506_33f314_c9f8e7d_test",  # old per-checkout no-xdist copy -> stale
    ]
    assert stale_worker_databases(names, NOW, OWN) == [
        "tj_m705_20261115194506_33f314_c9f8e7d_gw1_test",
        "tj_m705_20261115194506_33f314_c9f8e7d_test",
        "tj_m705_20261115194506_33f314_gw3_test",
    ]


def test_stale_after_is_24_hours() -> None:
    just_under = "tj_q_20261118220100_ab_gw1_test"
    just_over = "tj_q_20261118215900_ab_gw1_test"
    assert stale_worker_databases([just_under, just_over], NOW, OWN) == [just_over]


def test_stale_sweep_never_drops_copies_of_its_own_base() -> None:
    own = "tj_backup_restore_20261114203923_test"  # an old stamped base being re-run
    names = [
        "tj_backup_restore_20261114203923_gw1_test",
        "tj_backup_restore_20261114203923_c9f8e7d_gw1_test",
        "tj_backup_restore_20261114203923_c9f8e7d_test",
        "tj_m705_20261115194506_33f314_gw1_test",
    ]
    assert stale_worker_databases(names, NOW, own) == ["tj_m705_20261115194506_33f314_gw1_test"]


def test_stamped_name_that_is_not_a_worker_copy_is_not_stale() -> None:
    assert stale_worker_databases(["tj_x_20261101000000_ab_test"], NOW, OWN) == []


def test_drop_statements_only_for_worker_copies() -> None:
    names = [
        "trading_journal_test",
        "trading_journal",
        'x"; DROP',
        "tj_q_20261101000000_ab_gw2_test",
        "tj_q_20261101000000_ab_c1a2b3c_test",
        "tj_local_cXYZ123_test",  # not a checkout tag
    ]
    assert drop_statements(names) == [
        'DROP DATABASE IF EXISTS "tj_q_20261101000000_ab_gw2_test" WITH (FORCE)',
        'DROP DATABASE IF EXISTS "tj_q_20261101000000_ab_c1a2b3c_test" WITH (FORCE)',
    ]
