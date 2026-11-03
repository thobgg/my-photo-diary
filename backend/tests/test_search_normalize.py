"""Tests for the search umlaut-normalisation helper."""
from routers.search import _normalize


def test_umlauts_lowercase():
    assert _normalize("München") == "muenchen"
    assert _normalize("Ärger") == "aerger"
    assert _normalize("Öl") == "oel"


def test_ss_replacement():
    assert _normalize("Straße") == "strasse"


def test_ascii_passthrough():
    assert _normalize("Berlin") == "berlin"
    assert _normalize("2020") == "2020"


def test_mixed():
    assert _normalize("Größen für München") == "groessen fuer muenchen"


def test_empty():
    assert _normalize("") == ""
