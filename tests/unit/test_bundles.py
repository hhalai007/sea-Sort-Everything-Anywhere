# ruff: noqa: E501
import pytest

from filesorter.models import BundleKind as K
from filesorter.scanner.bundles import Entry, detect_bundles, is_app_folder


def L(*names, dirs=()):
    return [Entry(n, False) for n in names] + [Entry(d, True) for d in dirs]


CASES = [
    ("html_files", L("Page.html", "other.txt", dirs=("Page_files",)), K.HTML_ASSETS, ("Page.html", "Page_files")),
    ("html_dotfiles", L("a.htm", dirs=("A.files",)), K.HTML_ASSETS, ("A.files", "a.htm")),
    ("sidecar_xmp", L("IMG_1.JPG", "IMG_1.xmp", "IMG_2.jpg"), K.SIDECAR, ("IMG_1.JPG", "IMG_1.xmp")),
    ("sidecar_srt", L("movie.mkv", "movie.srt", "movie.idx", "movie.sub"), K.SIDECAR,
     ("movie.idx", "movie.mkv", "movie.srt", "movie.sub")),
    ("sidecar_fullname", L("a.jpg", "a.jpg.xmp"), K.SIDECAR, ("a.jpg", "a.jpg.xmp")),
    ("split_7z", L("x.7z.001", "x.7z.002", "x.7z.003", "y.7z.001"), K.SPLIT_ARCHIVE,
     ("x.7z.001", "x.7z.002", "x.7z.003")),
    ("split_zip", L("a.zip", "a.z01", "a.z02"), K.SPLIT_ARCHIVE, ("a.z01", "a.z02", "a.zip")),
    ("split_partrar", L("b.part1.rar", "b.part2.rar"), K.SPLIT_ARCHIVE, ("b.part1.rar", "b.part2.rar")),
    ("split_r00", L("c.rar", "c.r00", "c.r01"), K.SPLIT_ARCHIVE, ("c.r00", "c.r01", "c.rar")),
    ("cue_bin", L("Disc.cue", "disc.BIN"), K.CUE_BIN, ("Disc.cue", "disc.BIN")),
    ("shapefile", L("m.shp", "m.shx", "m.dbf", "m.prj", "m.cpg"), K.SHAPEFILE,
     ("m.cpg", "m.dbf", "m.prj", "m.shp", "m.shx")),
    ("app_folder", L("app.exe", "lib.dll", "readme.txt"), K.APP_FOLDER, ("app.exe", "lib.dll")),
]


@pytest.mark.parametrize("name,listing,kind,members", CASES, ids=[c[0] for c in CASES])
def test_positive(name, listing, kind, members):
    assert detect_bundles(listing) == [(kind, members)]


NEGATIVE = [
    ("html_alone", L("Page.html")),
    ("html_no_match", L("Page.html", dirs=("Other_files",))),
    ("html_file_not_dir", L("Page.html", "Page_files")),
    ("sidecar_no_media", L("IMG_1.xmp", "notes.txt")),
    ("sidecar_other_stem", L("a.jpg", "b.xmp")),
    ("single_split", L("x.7z.001")),
    ("zip_only", L("a.zip")),
    ("cue_only", L("a.cue")),
    ("cue_other_stem", L("a.cue", "b.bin")),
    ("shp_alone", L("m.shp")),
    ("dbf_without_shp", L("m.dbf", "m.prj")),
    ("exe_only", L("a.exe")),
    ("empty", []),
]


@pytest.mark.parametrize("name,listing", NEGATIVE, ids=[c[0] for c in NEGATIVE])
def test_negative(name, listing):
    assert detect_bundles(listing) == []


def test_unrelated_same_stem_in_different_dirs_not_bundled():
    # detection is per directory: each listing alone has no partner
    assert detect_bundles(L("IMG_1.jpg")) == []
    assert detect_bundles(L("IMG_1.xmp")) == []


def test_tuple_input_and_no_double_claim():
    out = detect_bundles([("a.zip", False), ("a.z01", False), ("a.jpg", False), ("a.xmp", False)])
    kinds = {k for k, _ in out}
    assert kinds == {K.SPLIT_ARCHIVE, K.SIDECAR}
    seen = [m for _, ms in out for m in ms]
    assert len(seen) == len(set(seen))


def test_is_app_folder():
    assert is_app_folder(L("a.EXE", "b.DLL"))
    assert not is_app_folder(L("a.exe"))
    # Names only (plan 06): is_dir is ignored so scanner and guard listings agree. A directory
    # literally named x.dll counts as a .dll (fail-safe direction), so this small folder is
    # an app folder.
    assert is_app_folder([Entry("x.dll", True), Entry("y.exe", False)])
    assert not is_app_folder([Entry("x.dll", True), Entry("y.txt", False)])


def test_app_folder_bundle_not_formed_for_downloads_like():
    listing = [Entry(f"doc{i}.pdf") for i in range(30)]
    listing += [Entry(f"tool{i}_setup.exe") for i in range(12)] + [Entry("gcapi.dll")]
    assert all(kind is not K.APP_FOLDER for kind, _ in detect_bundles(listing))
