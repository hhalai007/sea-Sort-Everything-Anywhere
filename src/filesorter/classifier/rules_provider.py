"""Deterministic offline provider: extension -> category. Never suggests quarantine."""

from __future__ import annotations

from collections.abc import Mapping

from filesorter.classifier.base import FileDescriptor
from filesorter.models import Action, Suggestion

DEFAULT_EXT_MAP: dict[str, str] = {}
for _cat, _exts in {
    "Documents": ".doc .docx .odt .rtf .txt .md .tex",
    "PDFs": ".pdf",
    "Spreadsheets": ".xls .xlsx .ods .csv",
    "Presentations": ".ppt .pptx .odp .key",
    "Images": ".jpg .jpeg .png .gif .bmp .tif .tiff .webp .heic .svg .raw .cr2 .nef",
    "Videos": ".mp4 .mkv .avi .mov .wmv .flv .webm .m4v",
    "Audio": ".mp3 .wav .flac .aac .ogg .m4a .wma",
    "Archives": ".zip .rar .7z .tar .gz .bz2 .xz .tgz",
    "Code": ".py .js .ts .java .c .cpp .h .cs .go .rs .rb .php .sh .ps1 .html .css .json .xml",
    "Installers": ".exe .msi .msix .dmg .pkg .deb .rpm",
    "Fonts": ".ttf .otf .woff .woff2",
    "Ebooks": ".epub .mobi .azw3 .fb2",
}.items():
    for _e in _exts.split():
        DEFAULT_EXT_MAP[_e] = _cat


class RulesProvider:
    name = "rules"
    is_local = True

    def __init__(self, ext_map: Mapping[str, str] | None = None) -> None:
        self._map = dict(DEFAULT_EXT_MAP if ext_map is None else ext_map)

    def classify(
        self, descriptors: list[FileDescriptor], taxonomy: list[str]
    ) -> list[Suggestion]:
        out: list[Suggestion] = []
        for d in descriptors:
            cat = self._map.get(d.ext.casefold())
            if cat is None or cat not in taxonomy:
                cat, conf, why = "Other", 0.3, "no extension rule"
            else:
                conf, why = 0.8, f"extension {d.ext}"
            out.append(Suggestion(d.id, cat, Action.MOVE, conf, why, "classifier:rules"))
        return out
