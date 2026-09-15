"""
Pure logic for signpdf-ui: command building, parsers, config loading, --init.

No TUI imports here, so this module is fully unit-testable.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

import yaml

from . import paths
from .release import __version__


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class UiConfig:
    """In-memory representation of signpdf-ui.yml."""

    default_cert: Optional[Path]
    pyhanko_config: Path
    style_name: str
    editor: Optional[str]
    source_path: Path


def load_ui_config(config_path: Optional[Path] = None) -> UiConfig:
    """Load the UI config file. If config_path is None, the user config dir is used."""

    if config_path is None:
        config_path = paths.ui_config_path()

    if not config_path.exists():
        raise FileNotFoundError(
            f"UI config not found at {config_path}. Run `signpdf-ui --init` first."
        )

    with config_path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    pyhanko_cfg_raw = raw.get("pyhanko_config", "pyhanko.yml")
    pyhanko_cfg = Path(os.path.expandvars(os.path.expanduser(pyhanko_cfg_raw)))
    if not pyhanko_cfg.is_absolute():
        pyhanko_cfg = (config_path.parent / pyhanko_cfg).resolve()

    default_cert_raw = raw.get("default_cert")
    default_cert: Optional[Path] = None
    if default_cert_raw:
        default_cert = Path(os.path.expandvars(os.path.expanduser(default_cert_raw)))

    return UiConfig(
        default_cert=default_cert,
        pyhanko_config=pyhanko_cfg,
        style_name=raw.get("style_name", "my-signature"),
        editor=raw.get("editor"),
        source_path=config_path,
    )


# ---------------------------------------------------------------------------
# --init
# ---------------------------------------------------------------------------


@dataclass
class InitResult:
    written: List[Path]
    skipped: List[Path]
    target_dir: Path


def init_config(force: bool = False, target_dir: Optional[Path] = None) -> InitResult:
    """Install bundled template files into the user config dir.

    Existing files are kept unless ``force`` is True.
    """

    if target_dir is None:
        target_dir = paths.user_config_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    written: List[Path] = []
    skipped: List[Path] = []
    for filename in paths.TEMPLATE_FILENAMES:
        src = paths.template_path(filename)
        dst = target_dir / filename
        if dst.exists() and not force:
            skipped.append(dst)
            continue
        shutil.copy2(src, dst)
        written.append(dst)

    # Substitute the demo p12 sentinel in the written config file.
    config_dst = target_dir / paths.UI_CONFIG_FILENAME
    if config_dst in written:
        p12_path = paths.fixture_path(paths.FIXTURE_P12_FILENAME)
        text = config_dst.read_text(encoding="utf-8")
        config_dst.write_text(text.replace("__DEMO_P12_PATH__", str(p12_path)), encoding="utf-8")

    return InitResult(written=written, skipped=skipped, target_dir=target_dir)


# ---------------------------------------------------------------------------
# Signature command construction
# ---------------------------------------------------------------------------


@dataclass
class SignJob:
    """A single signing invocation."""

    input_file: Path
    output_file: Path
    field: str  # either an existing field name or "PAGE/X1,Y1,X2,Y2/NAME"
    cert_path: Path
    pyhanko_config: Path
    style_name: str

    def command(self) -> List[str]:
        return build_sign_command(
            input_file=self.input_file,
            output_file=self.output_file,
            field=self.field,
            cert_path=self.cert_path,
            pyhanko_config=self.pyhanko_config,
            style_name=self.style_name,
        )


def build_sign_command(
    *,
    input_file: Path,
    output_file: Path,
    field: str,
    cert_path: Path,
    pyhanko_config: Path,
    style_name: str,
) -> List[str]:
    """Build the pyhanko CLI invocation, mirroring the legacy bash script.

    Returns a list of strings suitable for subprocess.run without shell=True.
    """

    # Resolve all paths to absolute so pyhanko finds them regardless of cwd
    # (run_sign_command changes cwd to the config directory).
    return [
        "pyhanko",
        "--config",
        str(pyhanko_config.resolve()),
        "sign",
        "addsig",
        "--no-strict-syntax",
        "--style-name",
        style_name,
        "--field",
        field,
        "pkcs12",
        str(input_file.resolve()),
        str(output_file.resolve()),
        str(cert_path.resolve()),
    ]


def run_sign_command(
    cmd: List[str],
    pyhanko_config: Path,
    *,
    stdin: Optional[str] = None,
    capture_output: bool = False,
    start_new_session: bool = False,
) -> subprocess.CompletedProcess:
    """Run a build_sign_command() result with the correct working directory.

    pyhanko resolves relative paths inside the YAML (e.g. ``background:
    watermark.png``) against its current working directory, so we always run
    from the directory containing the pyhanko config.

    Pass start_new_session=True when supplying a password via stdin: it calls
    setsid() before exec so the child has no controlling terminal, which
    causes Python's getpass to fall back from /dev/tty to stdin.
    """

    return subprocess.run(
        cmd,
        cwd=str(pyhanko_config.parent),
        input=stdin,
        text=stdin is not None,
        capture_output=capture_output,
        start_new_session=start_new_session,
    )


def output_path_for(input_file: Path) -> Path:
    """Translate INPUT.pdf -> INPUT_signed.pdf in the same directory."""

    stem = input_file.stem
    return input_file.with_name(f"{stem}_signed.pdf")


def is_already_signed_output(path: Path) -> bool:
    return path.name.endswith("_signed.pdf")


# ---------------------------------------------------------------------------
# pyhanko field listing
# ---------------------------------------------------------------------------


def list_fields(pdf_file: Path) -> List[str]:
    """Return signature field names from `pyhanko sign list FILE`.

    Each non-empty line of pyhanko's output is treated as a field name. If the
    output format changes in a future pyhanko release, this is the seam to fix.
    """

    proc = subprocess.run(
        ["pyhanko", "sign", "list", str(pdf_file)],
        check=True,
        capture_output=True,
        text=True,
    )
    return parse_field_list(proc.stdout)


def parse_field_list(output: str) -> List[str]:
    """Parse the stdout of `pyhanko sign list`.

    pyhanko prints one line per field, formatted as ``NAME:STATUS`` (e.g.
    ``Person1:EMPTY``). We keep only the name part. Empty / comment lines are
    dropped so we are robust against future output decorations.

    Field names may themselves contain colons (German gender-neutral forms like
    ``Unterschrift Antragsteller:in``), so only a known status after the *last*
    colon is stripped.
    """

    fields: List[str] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, status = line.rpartition(":")
        if not (sep and status in _FIELD_STATUSES):
            name = line
        name = name.strip()
        if name:
            fields.append(name)
    return fields


# Status values printed by `pyhanko sign list` (pyhanko/cli/commands/fields.py).
_FIELD_STATUSES = ("EMPTY", "FILLED")


# ---------------------------------------------------------------------------
# Rect extraction
# ---------------------------------------------------------------------------


# Matches `/Rect [x1 y1 x2 y2]` inside a PDF. Tokens may be ints or floats.
_RECT_RE = re.compile(
    rb"/Rect\s*\[\s*"
    rb"(-?\d+(?:\.\d+)?)\s+"
    rb"(-?\d+(?:\.\d+)?)\s+"
    rb"(-?\d+(?:\.\d+)?)\s+"
    rb"(-?\d+(?:\.\d+)?)\s*\]"
)


def extract_rects(pdf_file: Path) -> List[str]:
    """Extract rectangle bounding boxes from a PDF as `x1,y1,x2,y2` strings.

    Mirrors the behavior of the legacy `grep -a /Rect ... | awk ...` pipeline:
    coordinates are rounded to the nearest integer.
    """

    data = pdf_file.read_bytes()
    return parse_rects(data)


def parse_rects(data: bytes) -> List[str]:
    results: List[str] = []
    for match in _RECT_RE.finditer(data):
        rounded = [str(round(float(c))) for c in match.groups()]
        results.append(",".join(rounded))
    return results


@dataclass(frozen=True)
class RectAnnotation:
    """A rectangle annotation (e.g. drawn in Okular) usable as signature box."""

    page: int  # 1-based, as in pyhanko's PAGE/X1,Y1,X2,Y2/NAME field spec
    box: str  # "x1,y1,x2,y2", rounded to integers

    def field_spec(self, name: str = "X1") -> str:
        return f"{self.page}/{self.box}/{name}"

    def label(self) -> str:
        return f"{self.box} (p. {self.page})"


def _round_box(coords: Iterable) -> str:
    return ",".join(str(round(float(c))) for c in coords)


def _page_count(reader) -> int:
    return int(reader.root["/Pages"]["/Count"])


def _square_annotations(reader, page_ix: int):
    """Yield (index in /Annots, annotation dict, box) for each /Square on a page."""

    page_ref, _ = reader.find_page_for_modification(page_ix)
    page = page_ref.get_object()
    if "/Annots" not in page:
        return
    for i, ref in enumerate(page["/Annots"]):
        annot = ref.get_object()
        if annot.get("/Subtype") == "/Square" and "/Rect" in annot:
            yield i, annot, _round_box(annot["/Rect"])


def find_rect_annotations(pdf_file: Path) -> List[RectAnnotation]:
    """Return all rectangle (/Square) annotations of a PDF, in page order.

    Other annotations with a /Rect (form fields, links, signature widgets) are
    ignored: only rectangles drawn by the user are meant as signature boxes.
    """

    from pyhanko.pdf_utils.reader import PdfFileReader

    with pdf_file.open("rb") as fh:
        reader = PdfFileReader(fh, strict=False)
        return [
            RectAnnotation(page=ix + 1, box=box)
            for ix in range(_page_count(reader))
            for _, _, box in _square_annotations(reader, ix)
        ]


def rect_from_field_spec(spec: str) -> Optional[RectAnnotation]:
    """Parse the PAGE/X1,Y1,X2,Y2 part of a geometry field spec (name is ignored).

    Returns None if the spec is malformed.
    """

    parts = spec.strip().split("/")
    if len(parts) != 3:
        return None
    coords = parts[1].split(",")
    try:
        page = int(parts[0])
        box = _round_box(coords)
    except ValueError:
        return None
    if len(coords) != 4:
        return None
    return RectAnnotation(page=page, box=box)


def remove_rect_annotation(pdf_file: Path, rect: RectAnnotation, target: Path) -> bool:
    """Write `pdf_file` without the first /Square matching `rect` to `target`.

    The removal is an incremental update, so everything else (form fields,
    existing signatures) stays byte-identical. Returns False, writing nothing,
    if no matching annotation exists.
    """

    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter

    with pdf_file.open("rb") as fh:
        writer = IncrementalPdfFileWriter(fh, strict=False)
        if not 1 <= rect.page <= _page_count(writer):
            return False
        page_ix = rect.page - 1
        match = next(
            ((i, annot) for i, annot, box in _square_annotations(writer, page_ix) if box == rect.box),
            None,
        )
        if match is None:
            return False
        index, annot = match
        page_ref, _ = writer.find_page_for_modification(page_ix)
        page = page_ref.get_object()
        annots = page["/Annots"]
        # An attached popup note would be orphaned, so it goes as well.
        popup = annot.raw_get("/Popup") if "/Popup" in annot else None
        kept = [
            ref for i, ref in enumerate(annots)
            if i != index and not (popup is not None and ref == popup)
        ]
        annots.clear()
        annots.extend(kept)
        raw = page.raw_get("/Annots")
        writer.mark_update(raw if isinstance(raw, generic.IndirectObject) else page_ref)
        # Owner-only permissions: the source may be a decrypted (plaintext) copy.
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            writer.write(out)
    return True


def make_stripped_copy(pdf_file: Path, rect: RectAnnotation) -> Optional[Path]:
    """Create a temporary copy of `pdf_file` without `rect`, or None if it has no such rect.

    Like make_decrypted_copy, the copy keeps the file name and lives in a fresh
    0700 directory; remove it with `cleanup_temp_copy`.
    """

    target_dir = Path(tempfile.mkdtemp(prefix="signpdf-stripped-"))
    target = target_dir / pdf_file.name
    try:
        removed = remove_rect_annotation(pdf_file, rect, target)
    except BaseException:
        cleanup_temp_copy(target)
        raise
    if not removed:
        cleanup_temp_copy(target)
        return None
    return target


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------


def expand_pdf_patterns(patterns: Iterable[str]) -> List[Path]:
    """Expand glob patterns and filter to existing .pdf files, skipping _signed outputs."""

    results: List[Path] = []
    seen: set = set()
    for pat in patterns:
        if any(ch in pat for ch in "*?["):
            candidates = sorted(Path().glob(pat))
        else:
            candidates = [Path(pat)]
        for c in candidates:
            if not c.is_file():
                continue
            if c.suffix.lower() != ".pdf":
                continue
            if is_already_signed_output(c):
                continue
            key = c.resolve()
            if key in seen:
                continue
            seen.add(key)
            results.append(c)
    return results


def is_wrong_password_error(stderr: str) -> bool:
    return "Could not load key material from PKCS#12 file" in stderr


# Noise on stderr caused by feeding the passphrase via stdin without a tty:
# Python's getpass warns that it cannot hide the input, and the prompt itself
# ends up on stderr too. None of it is relevant to the user.
_GETPASS_NOISE = (
    "GetPassWarning: Can not control echo on the terminal.",
    "passwd = fallback_getpass(prompt, stream)",
    "Warning: Password input may be echoed.",
)
_PASSPHRASE_PROMPT = "PKCS#12 passphrase:"


def clean_sign_stderr(stderr: str) -> str:
    """Strip getpass warnings and the passphrase prompt from pyhanko's stderr."""

    lines: List[str] = []
    for line in stderr.splitlines():
        if any(noise in line for noise in _GETPASS_NOISE):
            continue
        if line.startswith(_PASSPHRASE_PROMPT):
            # The prompt has no trailing newline, so an error may follow on the same line.
            line = line[len(_PASSPHRASE_PROMPT):].strip()
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Encrypted (password-protected) PDFs
# ---------------------------------------------------------------------------


# pyhanko refuses to touch an encrypted PDF and reports this on stderr. Seen
# both when listing signature fields and when signing.
_ENCRYPTION_ERROR_MARKERS = (
    "No key available to decrypt",
    "please authenticate first",
    "Failed to read PDF file: file is encrypted",
)


def is_encryption_error(stderr: str) -> bool:
    """True if a pyhanko failure was caused by an encrypted input PDF."""

    return any(marker in stderr for marker in _ENCRYPTION_ERROR_MARKERS)


def is_encrypted_pdf(pdf_file: Path) -> bool:
    """True if the PDF carries an /Encrypt dictionary.

    Many PDFs produced by public administration software are encrypted with an
    *empty* user password: readable in every viewer, but pyhanko still refuses
    them. Unparseable files return False so the regular error path stays in
    charge of reporting the real problem.
    """

    # Imported lazily: pulling in pyhanko costs ~0.3 s of TUI start-up time.
    from pyhanko.pdf_utils.reader import PdfFileReader

    try:
        with pdf_file.open("rb") as fh:
            return bool(PdfFileReader(fh, strict=False).encrypted)
    except Exception:  # noqa: BLE001 - not a readable PDF; let callers fail later
        return False


def check_pdf_password(pdf_file: Path, password: str) -> bool:
    """True if `password` (possibly the empty string) unlocks the PDF."""

    from pyhanko.pdf_utils.crypt import AuthStatus
    from pyhanko.pdf_utils.reader import PdfFileReader

    try:
        with pdf_file.open("rb") as fh:
            reader = PdfFileReader(fh, strict=False)
            if not reader.encrypted:
                return True
            return reader.decrypt(password).status != AuthStatus.FAILED
    except Exception:  # noqa: BLE001
        return False


def decrypt_pdf(pdf_file: Path, password: str, target: Path) -> Path:
    """Write a decrypted copy of `pdf_file` to `target` and return it.

    Raises ValueError if the password is rejected.
    """

    from pyhanko.pdf_utils.crypt import AuthStatus
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.pdf_utils.writer import copy_into_new_writer

    with pdf_file.open("rb") as fh:
        reader = PdfFileReader(fh, strict=False)
        if reader.encrypted and reader.decrypt(password).status == AuthStatus.FAILED:
            raise ValueError(f"Wrong password for {pdf_file}")
        writer = copy_into_new_writer(reader)
        # Create with owner-only permissions: the plaintext copy is a secret.
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            writer.write(out)
    return target


def make_decrypted_copy(pdf_file: Path, password: str, target_dir: Optional[Path] = None) -> Path:
    """Create a temporary decrypted copy of `pdf_file`.

    The copy keeps the original file name (so commands shown to the user stay
    recognizable) inside a fresh 0700 directory. Callers are responsible for
    removing that directory again, see `cleanup_temp_copy`.
    """

    if target_dir is None:
        target_dir = Path(tempfile.mkdtemp(prefix="signpdf-decrypted-"))
    return decrypt_pdf(pdf_file, password, target_dir / pdf_file.name)


# Directory prefixes of make_decrypted_copy / make_stripped_copy.
_TEMP_DIR_PREFIXES = ("signpdf-decrypted-", "signpdf-stripped-")


def cleanup_temp_copy(copy: Path) -> None:
    """Remove a copy created by make_decrypted_copy / make_stripped_copy (and its directory)."""

    parent = copy.parent
    copy.unlink(missing_ok=True)
    if parent.name.startswith(_TEMP_DIR_PREFIXES):
        shutil.rmtree(parent, ignore_errors=True)


def cmd_demo() -> Path:
    """Copy bundled demo PDFs to a fresh /tmp/pdfsign-ui-demo-<timestamp>/ directory."""
    demo_dir = Path(f"/tmp/pdfsign-ui-demo-{int(time.time())}")
    demo_dir.mkdir()
    for filename in paths.FIXTURE_PDF_FILENAMES:
        shutil.copy2(paths.fixture_path(filename), demo_dir / filename)
    return demo_dir


def version() -> str:
    return __version__
