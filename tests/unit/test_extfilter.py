import pytest

from filesorter.extfilter import ext_of, normalize_ext, parse_allow_list


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("A.PDF", ".pdf"),
        ("x.tar.gz", ".gz"),
        ("x.7z.001", ".001"),
        (".bashrc", ""),
        ("noext", ""),
        ("trail.", ""),
        ("ÄBC.ÄBC", ".äbc"),
    ],
)
def test_ext_of(name, expected):
    assert ext_of(name) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PDF", ".pdf"),
        (".PDF", ".pdf"),
        (" .Jpg ", ".jpg"),
        ("(none)", ""),
        ("", ""),
        ("  ", ""),
        (".ÄBC", ".äbc"),
    ],
)
def test_normalize_ok(raw, expected):
    assert normalize_ext(raw) == expected


def test_unicode_fold_equal():
    assert normalize_ext(".ÄBC") == normalize_ext(".äbc")
    # NFD input folds to the same NFC result
    assert normalize_ext(".ÄBC") == ".äbc"


@pytest.mark.parametrize(
    "bad",
    [
        "*",
        ".*",
        "?",
        ".p/df",
        ".p\\df",
        "..",
        ".",
        ".a.b",
        "a.b",
        ".a b",
        ".a\tb",
        ".a\x00b",
        "x" * 33,
        "." + "x" * 32,
        ".a\nb",
    ],
)
def test_normalize_rejects(bad):
    with pytest.raises(ValueError):
        normalize_ext(bad)


def test_max_length_boundary():
    assert normalize_ext("x" * 31) == "." + "x" * 31
    with pytest.raises(ValueError):
        normalize_ext("x" * 32)


def test_parse_allow_list():
    assert parse_allow_list(["PDF", ".pdf", "(none)", ""]) == frozenset({".pdf", ""})
    assert parse_allow_list([]) == frozenset()
    with pytest.raises(ValueError):
        parse_allow_list([f"e{i}" for i in range(201)])
    assert len(parse_allow_list([f"e{i}" for i in range(200)])) == 200
    with pytest.raises(ValueError):
        parse_allow_list(["ok", "*"])
