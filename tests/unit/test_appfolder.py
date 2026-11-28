import random
import time

import pytest

from filesorter.models import BundleKind
from filesorter.scanner import appfolder
from filesorter.scanner.appfolder import app_folder_reason
from filesorter.scanner.bundles import Entry, detect_bundles
from filesorter.scanner.protected import protected_reason

PREFIX = "application folder (contains .exe and .dll"


def downloads_like(extra=()):
    names = [f"report{i}.pdf" for i in range(80)] + [f"sheet{i}.xlsx" for i in range(60)]
    names += [f"photo{i}.jpeg" for i in range(50)] + [f"pic{i}.png" for i in range(40)]
    names += [f"letter{i}.docx" for i in range(40)] + [f"pack{i}.zip" for i in range(30)]
    names += [f"vendor{i}_setup.exe" for i in range(89)]
    names += ["gcapi.dll", "desktop.ini"] + [f"dir{i}" for i in range(10)]
    return names + list(extra)


def pad(names, n_other):
    return list(names) + [f"note{i}.txt" for i in range(n_other)]


def test_downloads_like_is_not_app_folder():
    ls = downloads_like()
    assert app_folder_reason(ls) is None
    assert protected_reason((), ls) is None
    bundles = detect_bundles([Entry(n, n.startswith("dir")) for n in ls])
    assert all(k is not BundleKind.APP_FOLDER for k, _ in bundles)
    for _, members in bundles:
        assert not any(m.endswith(".exe") or m == "gcapi.dll" for m in members)


@pytest.mark.parametrize(
    "extra",
    [["vcruntime140.dll"], ["mod.pak"], ["symbols.pdb"], ["uninstall_tool_setup.exe"]],
)
def test_stray_download_cases_are_not_app_folders(extra):
    assert app_folder_reason(downloads_like(extra)) is None


LAYOUTS = {
    "electron": ["App.exe", "ffmpeg.dll", "resources.pak", "icudtl.dat", "locales", "resources"]
    + [f"readme{i}.txt" for i in range(20)],
    "dotnet": ["Tool.exe", "Tool.dll", "Tool.deps.json", "Tool.runtimeconfig.json"]
    + [f"a{i}.txt" for i in range(30)],
    "inno": ["app.exe", "x.dll", "unins000.exe", "unins000.dat"] + [f"d{i}.pdf" for i in range(30)],
    "qt": ["viewer.exe", "Qt5Core.dll", "Qt5Gui.dll", "qt.conf", "platforms"]
    + [f"d{i}.pdf" for i in range(30)],
    "unity": ["Game.exe", "UnityPlayer.dll", "Game_Data"] + [f"d{i}.pdf" for i in range(30)],
    "same_stem": ["Tool.exe", "tool.ini", "other.dll"] + [f"d{i}.pdf" for i in range(30)],
    "majority": ["a.exe", "b.exe", "c.exe"] + [f"l{i}.dll" for i in range(9)]
    + ["x.dat", "y.dat"] + [f"t{i}.txt" for i in range(4)],
    "small": ["a.exe", "b.dll", "c.pdf"],
    "portable": [f"lib{i}.dll" for i in range(40)] + ["run.exe", "cfg.exe"]
    + [f"doc{i}.pdf" for i in range(30)],
}


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_real_layouts_are_protected(name):
    r = app_folder_reason(LAYOUTS[name])
    assert r is not None and r.startswith(PREFIX)
    assert protected_reason(("x",), LAYOUTS[name]).startswith(PREFIX)


def test_reason_texts():
    assert app_folder_reason(["Tool.exe", "Tool.dll"] + pad([], 20)).endswith(
        "Tool.exe with Tool.dll)"
    )
    assert "uninstaller unins000.exe" in app_folder_reason(
        pad(["a.exe", "b.dll", "unins000.exe"], 20)
    )
    assert "app metadata Z.deps.json" in app_folder_reason(
        pad(["a.exe", "b.dll", "Z.deps.json"], 20)
    )
    assert "Chromium/Electron runtime resources.pak" in app_folder_reason(
        pad(["a.exe", "b.dll", "resources.pak"], 20)
    )
    assert "Qt configuration qt.conf" in app_folder_reason(
        pad(["a.exe", "b.dll", "qt.conf"], 20)
    )
    assert app_folder_reason(["a.exe", "b.dll", "c.pdf", "d.pdf", "e.pdf"]).endswith(
        "small folder with 5 files)"
    )


def test_majority_reason_text():
    ls = ["a.exe", "b.exe", "c.exe", "l1.dll", "l2.dll", "l3.dll"] + [f"o{i}.txt" for i in range(6)]
    assert app_folder_reason(ls).endswith("6 of 12 files are program files)")


def boundary(E, S, other):
    return (
        [f"inst{i}.exe" for i in range(E)]
        + [f"lib{i}.dll" for i in range(1)]
        + [f"sup{i}.dat" for i in range(S - 1)]
        + [f"doc{i}.pdf" for i in range(other)]
    )


@pytest.mark.parametrize(
    "E,S,other,expected",
    [
        (3, 3, 6, True),  # F=12, 2*6 >= 12
        (3, 3, 7, False),  # F=13
        (10, 5, 0, True),  # F=15, 2*5 >= 10
        (10, 4, 0, False),  # F=14, 2*4 < 10
    ],
)
def test_threshold_boundaries(E, S, other, expected):
    ls = boundary(E, S, other)
    if (E, S, other) == (10, 5, 0):
        assert len([n for n in ls if "." in n]) == 15
    assert (app_folder_reason(ls) is not None) is expected


def test_small_folder_boundary():
    eight = ["a.exe", "b.dll"] + [f"d{i}.pdf" for i in range(6)]
    nine = ["a.exe", "b.exe", "c.dll"] + [f"d{i}.pdf" for i in range(6)]
    assert app_folder_reason(eight).endswith("small folder with 8 files)")
    assert app_folder_reason(nine) is None


def test_installers_only_and_ignored_names():
    assert app_folder_reason([f"s{i}_setup.exe" for i in range(89)]) is None
    assert app_folder_reason([f"s{i}.dll" for i in range(5)]) is None
    base = [f"d{i}.pdf" for i in range(8)]
    # desktop.ini / thumbs.db are not counted: F stays 9 -> not small, else would be 11
    ls = ["a.exe", "b.dll"] + base[:6] + ["desktop.ini", "Thumbs.db"]
    assert app_folder_reason(ls).endswith("small folder with 8 files)")
    ls2 = ["a.exe", "b.dll"] + base + ["desktop.ini", "thumbs.db"]
    assert app_folder_reason(ls2) is None


def test_order_independence():
    for name, ls in list(LAYOUTS.items()) + [("dl", downloads_like(["vcruntime140.dll"]))]:
        expected = app_folder_reason(ls)
        for seed in range(10):
            sh = list(ls)
            random.Random(seed).shuffle(sh)
            assert app_folder_reason(sh) == expected, name


def test_ambiguous_evidence_is_deterministic():
    ls = pad(["b.exe", "a.exe", "a.dll", "b.dll", "unins001.exe", "unins000.exe"], 20)
    r = {app_folder_reason(random.Random(s).sample(ls, len(ls))) for s in range(10)}
    assert len(r) == 1


def test_case_and_unicode():
    r = app_folder_reason(pad(["APP.EXE", "app.dll"], 20))
    assert r is not None and "APP.EXE with app.dll" in r
    nfd = "café.exe".replace("é", "é")
    r = app_folder_reason(pad([nfd, "café.dll"], 20))
    assert r is not None and "with" in r


def test_input_types_equivalent_and_is_dir_ignored():
    names = LAYOUTS["unity"]
    a = app_folder_reason(names)
    b = app_folder_reason([(n, False) for n in names])
    c = app_folder_reason([Entry(n, False) for n in names])
    d = app_folder_reason([Entry(n, n == "Game_Data") for n in names])
    assert a == b == c == d
    assert app_folder_reason([("x.dll", True), ("y.exe", False)]) is not None


def test_performance_and_cache():
    names = tuple(f"file{i}.pdf" for i in range(19_900)) + tuple(
        f"s{i}_setup.exe" for i in range(99)
    ) + ("gcapi.dll",)
    assert len(names) == 20_000
    t = time.perf_counter()
    assert app_folder_reason(names) is None
    assert time.perf_counter() - t < 0.2
    hits = appfolder._evaluate.cache_info().hits
    app_folder_reason(names)
    assert appfolder._evaluate.cache_info().hits == hits + 1
