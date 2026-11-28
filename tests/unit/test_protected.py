import pytest

from filesorter.scanner.bundles import Entry
from filesorter.scanner.protected import protected_reason


def L(*names):
    return [Entry(n, False) for n in names]


@pytest.mark.parametrize(
    "name",
    [".git", ".svn", ".hg", "node_modules", ".venv", "venv", "env", "__pycache__", "site-packages",
     ".idea", ".vscode", "$Recycle.Bin", "System Volume Information", "AppData", "Program Files",
     "Program Files (x86)", "ProgramData", "Windows"],
)
def test_protected_names(name):
    assert protected_reason(("docs", name.upper()), []) is not None
    assert protected_reason((name,), []) is not None
    assert protected_reason((name, "sub", "deeper"), []) is not None


def test_normal_dirs_not_protected():
    assert protected_reason(("Documents", "Taxes"), L("a.pdf", "b.txt")) is None
    assert protected_reason((), []) is None


@pytest.mark.parametrize(
    "marker",
    ["package.json", "pyproject.toml", "setup.py", "App.sln", "x.CSPROJ", "Cargo.toml", "go.mod",
     "pom.xml", "build.gradle", "CMakeLists.txt", "Makefile", ".git"],
)
def test_project_markers(marker):
    assert protected_reason(("proj",), L(marker, "a.txt")) is not None


def test_pyvenv_cfg():
    assert "virtualenv" in protected_reason(("x",), L("pyvenv.cfg"))


def test_app_folder_is_protected():
    assert protected_reason(("App",), L("a.exe", "b.dll")) is not None
    assert protected_reason(("App",), L("a.exe")) is None


def _downloads_like():
    names = [f"doc{i}.pdf" for i in range(150)] + [f"sheet{i}.xlsx" for i in range(100)]
    names += [f"p{i}.png" for i in range(50)] + [f"t{i}_setup.exe" for i in range(40)]
    return names + ["gcapi.dll", "desktop.ini"]


def test_downloads_like_root_not_protected_but_real_app_below_is():
    assert protected_reason((), _downloads_like()) is None
    assert protected_reason(("Dl",), _downloads_like()) is None
    r = protected_reason(("Dl", "App"), L("App.exe", "App.dll", "x.pdf"))
    assert r.startswith("application folder (contains .exe and .dll")
    sub = protected_reason(
        ("App", "sub"), L("a.txt"), ancestor_entries=[L("App.exe", "App.dll")]
    )
    assert sub.startswith("inside application folder")


def test_own_reason_is_memoised():
    from filesorter.scanner import protected

    names = tuple(_downloads_like()) + ("x.txt",)
    protected_reason((), list(names))
    before = protected._own_reason_cached.cache_info().hits
    protected_reason((), list(names))
    assert protected._own_reason_cached.cache_info().hits > before


def test_descendants_of_project_are_protected():
    ancestors = [L("a.txt"), L("pyproject.toml")]
    r = protected_reason(("proj", "src", "pkg"), L("mod.py"), ancestor_entries=ancestors)
    assert r is not None and "project root" in r
    assert protected_reason(("a", "b"), L("mod.py"), ancestor_entries=[L("a.txt")]) is None


def test_extra_names():
    assert protected_reason(("Stuff",), [], extra_names=["stuff"]) is not None
    assert protected_reason(("Stuff",), []) is None


def test_marker_must_be_exact_not_substring():
    assert protected_reason(("d",), L("mymakefile.txt", "package.json.bak")) is None
