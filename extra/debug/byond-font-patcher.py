#!/usr/bin/env python3
"""
byond-font-patch.py - merge missing Unicode glyphs into the four core fonts that
WebView2/BYOND actually use inside a Wine prefix (arial, times, tahoma, micross),
so Chromium's font fallback never has to run for them.

Why: WebView2 under Wine ignores Linux fontconfig and (in practice) ignores fonts
merely installed into C:\\windows\\Fonts. Merging the outlines directly into the
fonts Chromium already resolves is what works (verified approach).

Important constraints learned the hard way (keep them):
  * Do NOT use Noto Sans Math outlines - they make Wine/DirectWrite spin at 100%
    CPU and BYOND never opens its window. Use Symbola (preferred) or another
    TrueType math font as the math source.
  * Preserve hinting tables (gasp, cvt, fpgm, prep) and never touch existing
    glyphs, so normal text keeps its appearance and ASCII advance widths.
  * Never modify an existing Wine prefix. Target fonts are installed in a
    disposable prefix, and only patched copies are written to the output folder.

This debug tool installs the target fonts into a temporary Wine prefix, patches
copies, verifies them, and writes the results to generated-fonts/ next to this
script. The temporary prefix and downloaded source fonts are removed afterward.

Usage:
  byond-font-patch.py
  byond-font-patch.py --chars "𓊈😀ᛣ𝓰"
  byond-font-patch.py --output-dir /tmp/patched-fonts --no-emoji
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import import_module
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

BASE_FONTS = ["arial", "times", "tahoma", "micross"]
WINETRICKS_FONTS = ["corefonts", "tahoma", "micross"]
SOURCE_DOWNLOADS = {
    "egypt": (
        "https://raw.githubusercontent.com/google/fonts/main/ofl/"
        "notosansegyptianhieroglyphs/NotoSansEgyptianHieroglyphs-Regular.ttf",
        "NotoSansEgyptianHieroglyphs-Regular.ttf",
    ),
    "runic": (
        "https://raw.githubusercontent.com/google/fonts/main/ofl/"
        "notosansrunic/NotoSansRunic-Regular.ttf",
        "NotoSansRunic-Regular.ttf",
    ),
    "emoji": (
        "https://raw.githubusercontent.com/google/fonts/main/ofl/"
        "notoemoji/NotoEmoji%5Bwght%5D.ttf",
        "NotoEmoji-Regular.ttf",
    ),
    "math": (
        "https://fontlibrary.org/api/catalogue/symbola/download",
        "symbola.zip",
    ),
}

# Codepoint ranges copied from each source font (only cps actually present).
RANGES = {
    "egypt": [(0x13000, 0x1342F), (0x13460, 0x143FF)],
    "runic": [(0x16A0, 0x16FF)],
    "emoji": [(0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x1F000, 0x1FAFF), (0x1F1E6, 0x1F1FF)],
    "math": [(0x1D400, 0x1D7FF)],
}

SEARCH = {
    "egypt": [
        os.environ.get("BYOND_EGYPT_FONT", ""),
        "/usr/share/fonts/noto/NotoSansEgyptianHieroglyphs-Regular.ttf",
        "/usr/share/fonts/TTF/NotoSansEgyptianHieroglyphs-Regular.ttf",
    ],
    "runic": [
        os.environ.get("BYOND_RUNIC_FONT", ""),
        "/usr/share/fonts/noto/NotoSansRunic-Regular.ttf",
        "/usr/share/fonts/TTF/NotoSansRunic-Regular.ttf",
    ],
    "emoji": [
        os.environ.get("BYOND_EMOJI_FONT", ""),
        "/usr/share/fonts/noto/NotoEmoji-Regular.ttf",
        "/usr/share/fonts/noto/NotoEmoji-VariableFont_wght.ttf",
    ],
    # Symbola first (proven), then other TrueType math fonts. Noto Sans Math is
    # intentionally NOT in the default list (causes the hang).
    "math": [
        os.environ.get("BYOND_MATH_FONT", ""),
        "/usr/share/fonts/TTF/Symbola.ttf",
        "/usr/share/fonts/truetype/symbola/Symbola.ttf",
        "/usr/share/fonts/TTF/DejaVuMathTeXGyre.ttf",
        "/usr/share/fonts/dejavu/DejaVuMathTeXGyre.ttf",
    ],
}

HINT_TABLES = ["gasp", "cvt ", "fpgm", "prep"]


@dataclass(frozen=True)
class FontToolsAPI:
    TTFont: Any
    TTGlyphPen: Any
    TransformPen: Any
    DecomposingRecordingPen: Any
    Transform: Any
    CmapSubtable: Any
    instantiate_variable_font: Any


@dataclass
class PatchOptions(argparse.Namespace):
    output_dir: str = ""
    fonts_csv: str = ",".join(BASE_FONTS)
    fonts: list[str] = field(default_factory=lambda: BASE_FONTS.copy())
    egypt: str | None = None
    runic: str | None = None
    emoji: str | None = None
    math: str | None = None
    no_egypt: bool = False
    no_runic: bool = False
    no_emoji: bool = False
    no_math: bool = False
    chars: str = ""


_fonttools_api: FontToolsAPI | None = None
GlyphFailure = tuple[str, int | None, str]
MergeResult = tuple[Any, dict[int, str], dict[str, int], set[int], list[GlyphFailure]]


def require_fonttools() -> FontToolsAPI:
    global _fonttools_api
    if _fonttools_api is None:
        try:
            ttlib = import_module("fontTools.ttLib")
            tt_glyph_pen = import_module("fontTools.pens.ttGlyphPen")
            transform_pen = import_module("fontTools.pens.transformPen")
            recording_pen = import_module("fontTools.pens.recordingPen")
            transform = import_module("fontTools.misc.transform")
            cmap = import_module("fontTools.ttLib.tables._c_m_a_p")
            instancer = import_module("fontTools.varLib.instancer")
        except ImportError:
            sys.exit("fontTools is required (python-fonttools / pip install fonttools)")
        _fonttools_api = FontToolsAPI(
            TTFont=getattr(ttlib, "TTFont"),
            TTGlyphPen=getattr(tt_glyph_pen, "TTGlyphPen"),
            TransformPen=getattr(transform_pen, "TransformPen"),
            DecomposingRecordingPen=getattr(recording_pen, "DecomposingRecordingPen"),
            Transform=getattr(transform, "Transform"),
            CmapSubtable=getattr(cmap, "CmapSubtable"),
            instantiate_variable_font=getattr(instancer, "instantiateVariableFont"),
        )
    return _fonttools_api


def first_existing(paths: Iterable[str]) -> str | None:
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return None


def ensure_cmap12(base: Any) -> Any:
    """Return a Unicode format-12 subtable, creating a complete one if the font
    only ships BMP (format 4) coverage. Without this, codepoints above U+FFFF
    (hieroglyphs, emoji, math alphanumerics) are merged but never mapped."""
    for t in base["cmap"].tables:
        if t.format in (12, 13) and t.isUnicode():
            return t
    full: dict[int, str] = {}
    for t in base["cmap"].tables:
        if t.isUnicode():
            full.update(t.cmap)
    sub = require_fonttools().CmapSubtable.newSubtable(12)
    sub.platformID = 3
    sub.platEncID = 10
    sub.language = 0
    sub.format = 12
    sub.cmap = dict(full)
    base["cmap"].tables.append(sub)
    return sub


def cp_in_ranges(cp: int, ranges: Sequence[tuple[int, int]]) -> bool:
    return any(lo <= cp <= hi for lo, hi in ranges)


def collect_cps(cmap: Mapping[int, str], ranges: Sequence[tuple[int, int]]) -> list[int]:
    return sorted(cp for cp in cmap if cp_in_ranges(cp, ranges))


def load_source(path: str, label: str) -> Any:
    fonttools = require_fonttools()
    font: Any = fonttools.TTFont(path, lazy=False, fontNumber=0)
    if "fvar" in font:
        try:
            fonttools.instantiate_variable_font(font, {"wght": 400}, inplace=True)
            print(f"  {label}: instantiated variable font at wght=400")
        except Exception as exc:  # keep default instance on failure
            print(f"  {label}: variable instancing skipped ({exc})")
    return font


def glyph_add(name: str, source_glyph_set: Any, scale: float, source_hmtx: Any) -> tuple[Any, tuple[int, int]]:
    fonttools = require_fonttools()
    pen: Any = fonttools.TTGlyphPen(None)
    target: Any = fonttools.TransformPen(
        pen, fonttools.Transform(scale, 0, 0, scale, 0, 0)
    ) if scale != 1.0 else pen
    # Decompose composite glyphs first: TTGlyphPen(None) cannot resolve component
    # glyphs, so drawing a composite directly raises and the glyph would be
    # silently dropped (this lost ~68 math and ~10 emoji glyphs before).
    drp: Any = fonttools.DecomposingRecordingPen(source_glyph_set)
    source_glyph_set[name].draw(drp)
    drp.replay(target)
    glyph: Any = pen.glyph()
    advance: int
    lsb: int
    advance, lsb = source_hmtx[name]
    return glyph, (round(advance * scale), round(lsb * scale))


def finalize_glyph_tables(base: Any, order: Sequence[str], hmtx: Any, added: Mapping[int, str]) -> None:
    """Sync glyph order / metrics bookkeeping after appending glyphs.

    hhea.numberOfHMetrics MUST equal len(hmtx.metrics) or trailing glyphs reuse
    the previous advance width; post (format 2) must carry the new order too."""
    base.setGlyphOrder(order)
    base["maxp"].numGlyphs = len(order)
    if "hhea" in base:
        base["hhea"].numberOfHMetrics = len(hmtx.metrics)
    if "post" in base and getattr(base["post"], "formatType", 3.0) == 2.0:
        base["post"].glyphOrder = order
    if "OS/2" in base and added:
        os2 = base["OS/2"]
        os2.usFirstCharIndex = min([os2.usFirstCharIndex] + [min(added)])
        os2.usLastCharIndex = max([os2.usLastCharIndex] + [min(0xFFFF, max(added))])
    glyf = base["glyf"]
    for gname in order:
        g = glyf.glyphs.get(gname)
        if g is not None and hasattr(g, "recalcBounds"):
            g.recalcBounds(glyf)


def merged_font(base_path: str, sources: Mapping[str, str], extra_chars: str) -> MergeResult:
    """Return the merged font, added glyphs, attempted codepoints, and failures."""
    fonttools = require_fonttools()
    base: Any = fonttools.TTFont(base_path, lazy=False, fontNumber=0)
    base_upem: int = base["head"].unitsPerEm
    glyf: Any = base["glyf"]
    hmtx: Any = base["hmtx"]

    order: list[str] = list(base.getGlyphOrder())
    cmap12 = ensure_cmap12(base)
    cmaps: list[Any] = [t for t in base["cmap"].tables if t.isUnicode()]
    added: dict[int, str] = {}
    per_source: dict[str, int] = {}
    expected: set[int] = set()
    failures: list[GlyphFailure] = []

    for label, path in sources.items():
        try:
            src: Any = load_source(path, label)
        except Exception as exc:
            failures.append((label, None, str(exc) or type(exc).__name__))
            per_source[label] = 0
            continue
        try:
            s_upem: int = src["head"].unitsPerEm
            scale: float = base_upem / s_upem
            s_cmap: dict[int, str] = src.getBestCmap()
            s_gs: Any = src.getGlyphSet()
            s_hmtx: Any = src["hmtx"]

            if label == "extra":
                wanted = [ord(c) for c in extra_chars]
            else:
                wanted = collect_cps(s_cmap, RANGES[label])

            count = 0
            for cp in wanted:
                if cp not in s_cmap or any(t.cmap.get(cp) for t in cmaps):
                    continue
                expected.add(cp)
                new_name = f"byond{cp:06X}"
                if new_name in glyf.glyphs:
                    failures.append((label, cp, f"target glyph name already exists: {new_name}"))
                    continue
                try:
                    glyph, metrics = glyph_add(s_cmap[cp], s_gs, scale, s_hmtx)
                except Exception as exc:
                    failures.append((label, cp, str(exc) or type(exc).__name__))
                    continue
                glyf.glyphs[new_name] = glyph
                hmtx.metrics[new_name] = metrics
                order.append(new_name)
                for t in cmaps:
                    if t.format == 4 and cp > 0xFFFF:
                        continue
                    t.cmap[cp] = new_name
                cmap12.cmap[cp] = new_name
                added[cp] = new_name
                count += 1
            per_source[label] = count
        finally:
            src.close()

    finalize_glyph_tables(base, order, hmtx, added)
    return base, added, per_source, expected, failures


def drop_problem_tables(base: Any, err: Exception) -> bool:
    """fontTools refuses/mangles a few optional tables when glyphs are appended.
    They are rasteriser hints, not glyph programs; drop one and retry."""
    msg = str(err)
    for table, tag in (("hdmx", "hdmx"), ("LTSH", "LTSH"), ("VDMX", "VDMX"), ("PCLT", "PCLT")):
        if table in msg and tag in base:
            del base[tag]
            print(f"    dropped optional table {tag} (incompatible with appended glyphs)")
            return True
    for tag in ("hdmx", "LTSH"):
        if tag in base:
            del base[tag]
            print(f"    dropped optional table {tag} (save guard)")
            return True
    return False


def save_with_retries(font: Any, out_path: str) -> None:
    for _ in range(4):
        try:
            font.save(out_path)
            return
        except (KeyError, IndexError, AssertionError, ValueError, struct.error) as err:
            if not drop_problem_tables(font, err):
                raise
    font.save(out_path)


def font_dir(prefix: str) -> Path:
    return Path(prefix) / "drive_c" / "windows" / "Fonts"


def discover(overrides: Mapping[str, str | bool | None]) -> dict[str, str]:
    found: dict[str, str] = {}
    for label, paths in SEARCH.items():
        override = overrides.get(label)
        if override is False:
            continue
        chosen = override if isinstance(override, str) else None
        if chosen and not os.path.isfile(chosen):
            chosen = None            # explicit path missing -> fall back to defaults
        if not chosen:
            chosen = first_existing(paths)
        if chosen:
            found[label] = chosen
    return found


def download_source(label: str, directory: Path) -> str:
    url, filename = SOURCE_DOWNLOADS[label]
    archive_path = directory / filename
    try:
        with urlopen(url, timeout=60) as response, archive_path.open("wb") as stream:
            shutil.copyfileobj(response, stream)
    except (OSError, URLError) as exc:
        raise RuntimeError(f"could not download {label} source font: {exc}") from exc

    if label != "math":
        return str(archive_path)

    font_path = directory / "Symbola_hint.ttf"
    try:
        with ZipFile(archive_path) as archive:
            member = next(
                name for name in archive.namelist()
                if Path(name).name == "Symbola_hint.ttf"
            )
            with archive.open(member) as source, font_path.open("wb") as target:
                shutil.copyfileobj(source, target)
    except (BadZipFile, OSError, StopIteration) as exc:
        raise RuntimeError(f"could not extract Symbola_hint.ttf: {exc}") from exc
    return str(font_path)


def patch_sources(args: PatchOptions, directory: Path) -> dict[str, str]:
    overrides: dict[str, str | bool | None] = {
        "egypt": False if args.no_egypt else args.egypt,
        "runic": False if args.no_runic else args.runic,
        "emoji": False if args.no_emoji else args.emoji,
        "math": False if args.no_math else args.math,
    }
    sources = discover(overrides)
    directory.mkdir(parents=True, exist_ok=True)
    # Keep downloaded inputs inside the disposable work directory.
    for label in SOURCE_DOWNLOADS:
        if overrides[label] is not False and label not in sources:
            sources[label] = download_source(label, directory)
    if not sources and not args.chars:
        sys.exit("no source fonts available; pass source paths or enable a source download")
    return sources


def wine_tools(prefix: Path) -> tuple[dict[str, str], str, str]:
    winetricks = shutil.which("winetricks")
    wineserver = shutil.which("wineserver")
    if not winetricks or not wineserver:
        sys.exit("winetricks and wineserver must be available on PATH")

    # Scope Wine's prefix and architecture to these child processes only.
    env = os.environ.copy()
    env["WINEPREFIX"] = str(prefix)
    env["WINEARCH"] = "win64"
    return env, winetricks, wineserver


def stop_temp_wineserver(wineserver: str, env: Mapping[str, str]) -> None:
    # wineserver -k can return 1 without output if the server already exited.
    stopped = subprocess.run(
        [wineserver, "-k"],
        env=env,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        waited = subprocess.run(
            [wineserver, "-w"],
            env=env,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        print(f"warning: wineserver did not stop within 30 seconds: {exc}", file=sys.stderr)
        return

    details = stopped.stderr.strip() or stopped.stdout.strip()
    if waited.returncode:
        wait_details = waited.stderr.strip() or waited.stdout.strip()
        print(
            f"warning: waiting for wineserver failed with exit status "
            f"{waited.returncode}: {wait_details or 'no diagnostic output'}",
            file=sys.stderr,
        )
    elif stopped.returncode and details:
        print(
            f"warning: stopping wineserver returned exit status "
            f"{stopped.returncode}: {details}",
            file=sys.stderr,
        )


def cmd_patch(args: PatchOptions) -> None:
    require_fonttools()
    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="byond-font-patch-") as workdir:
    # The temporary prefix and any downloaded source fonts are removed on exit.
        work = Path(workdir)
        prefix = work / "prefix"
        env, winetricks, wineserver = wine_tools(prefix)
        try:
            subprocess.run(
                [winetricks, "-q", *WINETRICKS_FONTS],
                env=env,
                check=True,
            )
            sources = patch_sources(args, work / "sources")

            print("source fonts:")
            for label, path in sources.items():
                print(f"  {label:6} {path}")

            handle_extra = bool(args.chars)
            patched: dict[str, tuple[str, str, dict[int, str], set[int]]] = {}
            failures: list[tuple[str, str, int | None, str]] = []
            fdir = font_dir(str(prefix))
            for name in args.fonts:
                base_path = fdir / f"{name}.ttf"
                if not base_path.is_file():
                    sys.exit(f"Winetricks did not install required target font: {base_path.name}")

                srcs: dict[str, str | None] = dict(sources)
                if handle_extra:
                    srcs["extra"] = None
                merged, added, per_source, expected, font_failures = merged_font_with_extra(
                    str(base_path), srcs, args.chars if handle_extra else "")
                failures.extend((name, *failure) for failure in font_failures)

                output_path = output_dir / f"{name}.ttf"
                # Write a separate output copy; never replace the prefix's source font.
                out = tempfile.NamedTemporaryFile(
                    dir=output_dir, prefix=f".{name}.", suffix=".tmp", delete=False)
                out.close()
                try:
                    save_with_retries(merged, out.name)
                    os.replace(out.name, output_path)
                    os.chmod(output_path, 0o644)
                finally:
                    merged.close()
                    if os.path.exists(out.name):
                        os.unlink(out.name)

                patched[name] = (
                    str(output_path), str(base_path), added, expected)
                total = ", ".join(f"{key}={value}" for key, value in per_source.items() if value)
                print(f"  patched {name}: +{len(added)} glyphs -> {output_path} ({total})")

            if not patched:
                sys.exit("nothing patched")

            verified = verify(patched)
            for name, label, cp, message in failures:
                codepoint = f" U+{cp:04X}" if cp is not None else ""
                print(f"error: {name}: {label}{codepoint}: {message}", file=sys.stderr)
            if failures:
                sys.exit(f"font patch failed ({len(failures)} glyph/source error(s))")
            if not verified:
                sys.exit("font patch verification failed")
        finally:
            stop_temp_wineserver(wineserver, env)


def merged_font_with_extra(
    base_path: str,
    sources: Mapping[str, str | None],
    extra_chars: str,
) -> MergeResult:
    """Merge per-source ranges, then optionally resolve arbitrary characters from
    whichever source provides them."""
    real_sources: dict[str, str] = {
        label: path for label, path in sources.items()
        if label != "extra" and path is not None
    }
    if "extra" not in sources:
        return merged_font(base_path, real_sources, "")

    ordered = list(real_sources)
    base, added, per_source, expected, failures = merged_font(base_path, real_sources, "")

    # Extra characters: try every source in turn.
    extra_fonts: list[tuple[str, Any]] = []
    for label in ordered:
        try:
            extra_fonts.append((label, load_source(real_sources[label], label)))
        except Exception as exc:
            failures.append((label, None, str(exc) or type(exc).__name__))

    base_upem: int = base["head"].unitsPerEm
    glyf: Any = base["glyf"]
    hmtx: Any = base["hmtx"]
    cmap12 = ensure_cmap12(base)
    cmaps: list[Any] = [t for t in base["cmap"].tables if t.isUnicode()]
    order: list[str] = list(base.getGlyphOrder())
    extra_added: int = 0
    for ch in extra_chars:
        cp = ord(ch)
        if any(t.cmap.get(cp) for t in cmaps):
            continue
        expected.add(cp)
        found_source = False
        for label, src in extra_fonts:
            s_cmap: dict[int, str] | None = src.getBestCmap()
            if s_cmap is None or cp not in s_cmap:
                continue
            found_source = True
            try:
                glyph, metrics = glyph_add(
                    s_cmap[cp], src.getGlyphSet(),
                    base_upem / src["head"].unitsPerEm, src["hmtx"])
            except Exception as exc:
                failures.append((label, cp, str(exc) or type(exc).__name__))
                continue
            new_name = f"byond{cp:06X}"
            if new_name in glyf.glyphs:
                failures.append((label, cp, f"target glyph name already exists: {new_name}"))
                continue
            glyf.glyphs[new_name] = glyph
            hmtx.metrics[new_name] = metrics
            order.append(new_name)
            for t in cmaps:
                if t.format == 4 and cp > 0xFFFF:
                    continue
                t.cmap[cp] = new_name
            cmap12.cmap[cp] = new_name
            added[cp] = new_name
            extra_added += 1
            break
        else:
            if not found_source:
                failures.append(("extra", cp, "no source font contains this character"))
    for _, src in extra_fonts:
        src.close()
    per_source["extra"] = extra_added
    finalize_glyph_tables(base, order, hmtx, added)
    return base, added, per_source, expected, failures


def ascii_widths(font: Any) -> dict[int, int]:
    cmap: dict[int, str] | None = font.getBestCmap()
    if cmap is None:
        raise ValueError("font has no Unicode character map")
    hmtx: Any = font["hmtx"]
    return {
        cp: hmtx[cmap[cp]][0]
        for cp in range(0x20, 0x7F)
        if cp in cmap
    }


def verify(
    patched: Mapping[str, tuple[str, str, dict[int, str], set[int]]],
) -> bool:
    # Confirm added mappings while preserving existing text metrics and hinting.
    fonttools = require_fonttools()
    ok = True

    print("verify:")
    for name, (path, original, added, expected) in patched.items():
        is_link = os.path.islink(path)
        f: Any = fonttools.TTFont(path, lazy=False, fontNumber=0)
        b: Any = fonttools.TTFont(original, lazy=False, fontNumber=0)
        try:
            cmap: dict[int, str] | None = f.getBestCmap()
            if cmap is None:
                raise ValueError(f"{path} has no Unicode character map")
            missing = [f"U+{cp:04X}" for cp in sorted(expected) if cp not in cmap]
            wrong_glyphs = [
                f"U+{cp:04X}" for cp, glyph_name in added.items()
                if cmap.get(cp) != glyph_name
            ]
            ascii_same = ascii_widths(f) == ascii_widths(b)
            hint_ok = all(
                (tag in b) == (tag in f)
                and (tag not in b or b.getTableData(tag) == f.getTableData(tag))
                for tag in HINT_TABLES
            )
            status = (
                "ok" if not missing and not wrong_glyphs and ascii_same
                and hint_ok and not is_link else "FAIL"
            )
            if status == "FAIL":
                ok = False
            print(
                f"  {name:8} {status}  regular_file={not is_link} "
                f"ascii_widths_same={ascii_same} hinting_tables_same={hint_ok} "
                f"missing={missing or 'none'} wrong_glyphs={wrong_glyphs or 'none'} "
                f"glyphs={f['maxp'].numGlyphs}"
            )
        finally:
            f.close()
            b.close()
    return ok


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent / "generated-fonts"),
        help="directory for generated fonts (default: generated-fonts/ next to script)",
    )
    ap.add_argument("--fonts", dest="fonts_csv", default=",".join(BASE_FONTS),
                    help="comma separated base fonts (default: arial,times,tahoma,micross)")
    ap.add_argument("--egypt", help="Egyptian hieroglyph source font")
    ap.add_argument("--runic", help="Runic source font")
    ap.add_argument("--emoji", help="monochrome emoji source font (TTF outlines)")
    ap.add_argument("--math", help="math alphanumerics source (Symbola recommended)")
    ap.add_argument("--no-egypt", action="store_true")
    ap.add_argument("--no-runic", action="store_true")
    ap.add_argument("--no-emoji", action="store_true")
    ap.add_argument("--no-math", action="store_true")
    ap.add_argument("--chars", default="", help="additional characters to merge, e.g. '𓊈😀'")
    args = ap.parse_args(namespace=PatchOptions())
    args.output_dir = os.path.expanduser(args.output_dir)
    args.fonts = [font.strip() for font in args.fonts_csv.split(",") if font.strip()]

    try:
        cmd_patch(args)
    except RuntimeError as exc:
        sys.exit(str(exc))
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Winetricks failed with exit status {exc.returncode}")


if __name__ == "__main__":
    main()
