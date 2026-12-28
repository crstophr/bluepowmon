"""The files of the page: small, complete without the internet, and without any
knowledge of a device."""
import hashlib
import re
from pathlib import Path

import pytest

from bluepowmon import web

STATIC = Path(__file__).parent.parent / "src" / "bluepowmon" / "web_static"
VENDOR = STATIC / "vendor"
FILES = sorted(p for p in STATIC.rglob("*") if p.is_file())
SCRIPTS = sorted((STATIC / "js").rglob("*"))
URL = re.compile(r"https?://\S*")
IMPORT = re.compile(r"""^(?:import|export)\b[^;]*?\bfrom\s+["']([^"']+)["']""", re.M)


def text(path):
    return path.read_text(encoding="utf-8")


def name(path):
    return path.relative_to(STATIC).as_posix()


def test_the_whole_page_is_small():
    assert sum(p.stat().st_size for p in FILES) < 240_000


@pytest.mark.parametrize("path", [
    p for p in FILES if VENDOR not in p.parents and p.suffix != ".png"], ids=name)
def test_no_file_of_ours_has_a_url(path):
    assert not URL.findall(text(path))


@pytest.mark.parametrize("path", [
    p for p in FILES if p.parent == VENDOR and p.suffix in (".js", ".css")], ids=name)
def test_libraries_name_urls_in_comments_only(path):
    code = re.sub(r"/\*.*?\*/", "", text(path), flags=re.S)
    code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("//"))
    code = re.sub(r"\s//.*", "", code)
    assert not [u for u in URL.findall(code) if not u.startswith("http://www.w3.org/")]


def test_the_libraries_are_the_ones_in_the_readme():
    said = dict(re.findall(r"^  (\S+) = .+\n    ([0-9a-f]{64})$", text(VENDOR / "README"), re.M))
    assert said == {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in VENDOR.iterdir() if p.name != "README"}


def test_index_refers_to_files_beside_it():
    page = text(STATIC / "index.html")
    references = re.findall(r"""(?:src|href)\s*=\s*["']?([^"'\s>]+)""", page)
    assert {"app.css", "js/app.js"} <= set(references)
    for reference in references:
        assert not reference.startswith(("/", "data:")) and ":" not in reference
        assert (STATIC / reference).is_file()
    # sets the global uPlot, so it runs before the modules
    assert references.index("vendor/uPlot.iife.min.js") < references.index("js/app.js")
    # the Content-Security-Policy would block these
    assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+\s*=", page)


@pytest.mark.parametrize("path", SCRIPTS, ids=name)
def test_scripts_import_files_that_exist(path):
    for target in IMPORT.findall(text(path)):
        assert target.startswith("."), target
        assert (path.parent / target).resolve() in FILES, target


@pytest.mark.parametrize("path", SCRIPTS, ids=name)
def test_scripts_know_no_device(path):
    assert not re.findall(r"wattcycle|renogy|\bsoc\b|pv_|cell_", text(path), re.I)


def test_every_file_has_a_known_type():
    assert {p.suffix for p in FILES if p.name != "README"} <= set(web._TYPES)
