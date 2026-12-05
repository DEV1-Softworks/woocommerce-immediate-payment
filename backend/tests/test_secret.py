"""A Secret gives its value to ``reveal()`` and to nothing else."""

import copy
import json
import logging
import pickle

import pytest
from aws_lambda_powertools import Logger

from cobro_inmediato.secret import Secret

VALUE = "pey-key-that-must-not-appear-anywhere"


def test_reveal_returns_the_value() -> None:
    assert Secret(VALUE).reveal() == VALUE


def test_every_way_of_printing_shows_a_mask() -> None:
    secret = Secret(VALUE)

    rendered = [
        str(secret),
        repr(secret),
        f"{secret}",
        f"{secret!r}",
        f"{secret:>60}",
        "%s %r" % (secret, secret),  # noqa: UP031 - the old formatting is the point
        "{}".format(secret),  # noqa: UP032
        repr([secret]),
        repr({"api_key": secret}),
        json.dumps({"api_key": secret}, default=str),
    ]

    for text in rendered:
        assert VALUE not in text
        assert "********" in text


def test_the_object_exposes_nothing_to_introspection() -> None:
    secret = Secret(VALUE)

    assert not hasattr(secret, "__dict__")
    with pytest.raises(TypeError):
        vars(secret)
    with pytest.raises(TypeError):
        json.dumps(secret)


@pytest.mark.parametrize("duplicate", [pickle.dumps, copy.copy, copy.deepcopy])
def test_a_secret_cannot_be_pickled_or_copied(duplicate: object) -> None:
    with pytest.raises(TypeError, match="cannot be pickled or copied"):
        duplicate(Secret(VALUE))  # type: ignore[operator]


def test_secrets_compare_by_value_and_have_no_hash() -> None:
    assert Secret(VALUE) == Secret(VALUE)
    assert Secret(VALUE) != Secret(VALUE + "x")
    assert Secret(VALUE) != VALUE
    with pytest.raises(TypeError):
        hash(Secret(VALUE))


@pytest.mark.parametrize("value", [None, b"bytes", 123, Secret("nested")])
def test_only_text_can_be_a_secret(value: object) -> None:
    with pytest.raises(TypeError):
        Secret(value)  # type: ignore[arg-type]


def test_an_empty_secret_is_refused() -> None:
    with pytest.raises(ValueError, match="cannot be empty"):
        Secret("")


def test_logging_a_secret_logs_the_mask(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = Secret(VALUE)
    caplog.set_level(logging.DEBUG)

    logging.getLogger("test").info("connecting with %s", secret)
    logging.getLogger("test").info("connecting", extra={"api_key": secret})
    # The Powertools logger writes JSON to stdout and serializes whatever it is given.
    powertools = Logger(service="secret-test")
    powertools.info("connecting", api_key=secret, nested={"credentials": [secret]})
    powertools.info(f"connecting with {secret}")

    printed = capsys.readouterr()
    logged = caplog.text + "".join(repr(vars(record)) for record in caplog.records)
    assert "api_key" in printed.out, "the Powertools logger must have written something"
    for text in (logged, printed.out, printed.err):
        assert VALUE not in text
    assert "Secret(********)" in printed.out
