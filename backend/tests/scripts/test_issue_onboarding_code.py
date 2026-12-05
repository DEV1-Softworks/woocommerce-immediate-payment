"""The operator's command for issuing onboarding codes."""

import re

import pytest
from scripts.issue_onboarding_code import main

from cobro_inmediato.secret import Secret
from tests.support import TABLE_NAME, Backend


def test_it_prints_a_code_that_connects_a_new_store(
    backend: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--table", TABLE_NAME]) == 0

    printed = capsys.readouterr().out
    code = re.search(r"Onboarding code:\s+(\S+)", printed)
    store_id = re.search(r"Store id:\s+(st_[0-9a-f]{24})", printed)
    assert code is not None
    assert store_id is not None
    assert code.group(1).startswith(store_id.group(1) + ".")
    assert "for one connect" in printed
    assert "shown once" in printed
    assert backend.connect(Secret(code.group(1))).status == 201


def test_the_table_can_come_from_the_environment(
    backend: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([]) == 0
    assert "Onboarding code:" in capsys.readouterr().out


def test_it_issues_a_reconnect_code_for_an_existing_store(
    backend: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    store = backend.connected_store()

    assert main(["--table", TABLE_NAME, "--store-id", store.store_id, "--hours", "1"]) == 0

    printed = capsys.readouterr().out
    assert "(reconnecting)" in printed
    code = re.search(r"Onboarding code:\s+(\S+)", printed)
    assert code is not None
    assert backend.directory.check_onboarding_code(Secret(code.group(1))).reconnect is True


def test_an_unknown_store_is_an_error(backend: Backend, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--table", TABLE_NAME, "--store-id", "st_000000000000000000000000"]) == 1

    captured = capsys.readouterr()
    assert "Onboarding code" not in captured.out
    assert "No store has the id" in captured.err


@pytest.mark.parametrize("arguments", [["--hours", "0"], ["--hours", "73"], ["--hours", "soon"]])
def test_the_lifetime_is_bounded(backend: Backend, arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--table", TABLE_NAME, *arguments])

    assert stopped.value.code == 2


def test_without_a_table_it_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TABLE_NAME", raising=False)

    with pytest.raises(SystemExit) as stopped:
        main([])

    assert stopped.value.code == 2
