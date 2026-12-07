import pytest

from core.db.url import check_direct_url, mask_db_url, neon_endpoint_id, normalize_db_url
from core.db.url import main as url_main


def test_local_url_unchanged() -> None:
    url = "postgresql+asyncpg://bv:bv@localhost:5432/bv"
    assert normalize_db_url(url) == url


def test_neon_url_converted() -> None:
    url = (
        "postgresql+asyncpg://user:pw@ep-cool-123.eu-central-1.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require"
    )
    assert normalize_db_url(url) == (
        "postgresql+asyncpg://user:pw@ep-cool-123.eu-central-1.aws.neon.tech/neondb?ssl=require"
    )


def test_other_params_preserved() -> None:
    url = "postgresql+asyncpg://u:p@h/db?sslmode=require&application_name=bv"
    assert normalize_db_url(url) == "postgresql+asyncpg://u:p@h/db?ssl=require&application_name=bv"


def test_ssl_param_already_asyncpg_style_unchanged() -> None:
    url = "postgresql+asyncpg://u:p@h/db?ssl=require"
    assert normalize_db_url(url) == url


# --- scripts/neon-url.sh support (the masked shape and the checks) ---

NEON = "postgresql+asyncpg://neondb_owner:{pw}@ep-cool-123.eu-central-1.aws.neon.tech/neondb"


@pytest.mark.parametrize("pw", ["s3cret", "a@b:c", "pa%40ss", "p:w@x@y"])
def test_mask_hides_user_and_password(pw: str) -> None:
    url = NEON.format(pw=pw) + "?ssl=require"
    masked = mask_db_url(url)
    assert masked == (
        "postgresql+asyncpg://***:***@ep-cool-123.eu-central-1.aws.neon.tech/neondb?ssl=require"
    )
    assert pw not in masked
    assert "neondb_owner" not in masked


def test_a_direct_neon_url_passes() -> None:
    url = normalize_db_url(NEON.format(pw="x") + "?sslmode=require&channel_binding=require")
    assert check_direct_url(url) == []
    assert neon_endpoint_id(url) == "ep-cool-123"


def test_a_pooler_host_is_refused() -> None:
    url = (
        "postgresql+asyncpg://u:p@ep-cool-123-pooler.eu-central-1.aws.neon.tech/neondb?ssl=require"
    )
    assert any("-pooler" in p for p in check_direct_url(url))


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("postgresql://u:p@ep-a.x.neon.tech/db?ssl=require", "scheme"),
        ("postgresql+asyncpg://u:p@ep-a.x.neon.tech/db?sslmode=require", "sslmode"),
        ("postgresql+asyncpg://u:p@ep-a.x.neon.tech/db", "ssl=require"),
        ("postgresql+asyncpg://u@ep-a.x.neon.tech/db?ssl=require", "password"),
        ("postgresql+asyncpg://u:p@localhost/db?ssl=require", "neon.tech"),
        ("postgresql+asyncpg://u:p@db.x.neon.tech/db?ssl=require", "endpoint id"),
    ],
)
def test_problems_are_named(url: str, fragment: str) -> None:
    assert any(fragment in p for p in check_direct_url(url))


def test_main_prints_only_the_shape_and_the_endpoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", NEON.format(pw="topsecret") + "?sslmode=require")
    assert url_main() == 0
    out, err = capsys.readouterr()
    assert out.strip() == "ep-cool-123"
    assert "topsecret" not in out + err
    assert "neondb_owner" not in out + err
    assert "***:***@ep-cool-123" in err


def test_main_stops_on_a_problem_without_quoting_the_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ALEMBIC_DATABASE_URL", "postgresql+asyncpg://u:topsecret@h:port/db")
    assert url_main() == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "topsecret" not in err
    assert "STOP" in err
