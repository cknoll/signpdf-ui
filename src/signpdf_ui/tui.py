"""
Textual TUI for signpdf-ui.

The app is a small wizard: pick file(s) -> pick mode -> pick field/rect
-> pick certificate -> confirm (with "show command" toggle) -> per-file run
with password prompt. Two menu entries open the config files in $EDITOR.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from fnmatch import fnmatch
from pathlib import Path
from typing import List, Optional

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    RichLog,
    Static,
    TextArea,
)

from . import core, feedback, paths
from .release import __version__ as _version


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _open_in_editor(file_path: Path, editor_override: Optional[str] = None) -> None:
    """Suspend the TUI long enough to run $EDITOR (or fallback) on file_path."""

    editor = (
        editor_override
        or os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or "xdg-open"
    )
    subprocess.run([*shlex.split(editor), str(file_path)])


def _load_config_or_none():
    try:
        return core.load_ui_config()
    except FileNotFoundError:
        return None


def _is_demo_file(path: Path) -> bool:
    """True when path looks like a file copied by --demo (auto-fill password)."""
    return fnmatch(str(path), "/tmp/pdfsign-ui-demo-*/demo*.pdf")


# Lateral focus navigation reused by every screen/modal with side-by-side buttons.
# Added per-screen (not only on App) so it also works inside ModalScreen instances.
_LR = (
    Binding("left", "app.focus_previous", show=False),
    Binding("right", "app.focus_next", show=False),
)

# Back navigation for screens that have a Back action.
# alt+left mirrors browser back-navigation behaviour.
_BACK_LR = (
    Binding("escape", "app.pop_screen", "Back", show=False),
    Binding("alt+left", "app.pop_screen", "Back", show=False),
    Binding("left", "app.focus_previous", show=False),
    Binding("right", "app.focus_next", show=False),
)


# ---------------------------------------------------------------------------
# Main menu
# ---------------------------------------------------------------------------


class MainMenu(Screen):
    BINDINGS = [*_LR]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Vertical(
            Static("Sign PDFs with a digital certificate (using pyhanko as backend)\n", id="title"),
            Button("Sign PDF(s)", id="sign", variant="primary"),
            Button("Edit config for user interface", id="edit_ui"),
            Button("Edit config for backend (pyhanko)", id="edit_pyhanko"),
            Button("Send feedback", id="feedback"),
            Button("Quit (Ctrl+q)", id="quit"),
            id="menu",
        )
        yield Footer()

    @on(Button.Pressed, "#sign")
    def _go_sign(self) -> None:
        self.app.push_screen(SelectFilesScreen())

    @on(Button.Pressed, "#edit_ui")
    def _edit_ui(self) -> None:
        self._edit(paths.ui_config_path())

    @on(Button.Pressed, "#edit_pyhanko")
    def _edit_pyhanko(self) -> None:
        self._edit(paths.pyhanko_config_path())

    def _edit(self, path: Path) -> None:
        if not path.exists():
            self.app.push_screen(
                MessageScreen(
                    title="Config missing",
                    text=(
                        f"{path} does not exist yet.\n"
                        "Run `signpdf-ui --init` once to create the default config files."
                    ),
                )
            )
            return
        cfg = _load_config_or_none()
        editor_override = cfg.editor if cfg else None
        with self.app.suspend():
            _open_in_editor(path, editor_override=editor_override)

    @on(Button.Pressed, "#feedback")
    def _feedback(self) -> None:
        self.app.push_screen(FeedbackModal())

    @on(Button.Pressed, "#quit")
    def _quit(self) -> None:
        self.app.exit()


# ---------------------------------------------------------------------------
# Generic message / confirm screen
# ---------------------------------------------------------------------------


class MessageScreen(Screen):
    BINDINGS = [*_BACK_LR]

    def __init__(self, *, title: str, text: str) -> None:
        super().__init__()
        self._title = title
        self._text = text

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static(f"[b]{self._title}[/b]\n"),
            Static(self._text),
            Button("Back (Alt+←)", id="back"),
        )
        yield Footer()

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()


# ---------------------------------------------------------------------------
# Signing wizard — shared state on the App
# ---------------------------------------------------------------------------


class WizardState:
    def __init__(self) -> None:
        self.files: List[Path] = []
        self.mode: str = ""  # "field" or "geometry"
        self.field: str = ""  # final --field argument
        self.cert: Optional[Path] = None
        # original path -> temporary decrypted copy (only for encrypted inputs)
        self.decrypted: dict = {}
        # geometry mode: rect annotation to delete before signing (None = keep it)
        self.remove_rect: Optional[core.RectAnnotation] = None
        # original path -> temporary copy without remove_rect
        self.stripped: dict = {}
        # files in which remove_rect was not found (signed unchanged)
        self.rect_missing: List[Path] = []

    def unlocked(self, file: Path) -> Path:
        """The readable version of `file`: the decrypted copy if there is one."""
        return self.decrypted.get(file, file)

    def source_for(self, file: Path) -> Path:
        """The file pyhanko should actually sign (rect removed, decrypted)."""
        return self.stripped.get(file) or self.unlocked(file)

    def prepare_rect_removal(self) -> None:
        """(Re)create the copies without `remove_rect` that pyhanko will sign."""
        self.cleanup_stripped()
        self.rect_missing = []
        if self.mode != "geometry" or self.remove_rect is None:
            return
        for f in self.files:
            try:
                copy = core.make_stripped_copy(self.unlocked(f), self.remove_rect)
            except Exception:  # noqa: BLE001 - unreadable PDF; signing reports the real error
                copy = None
            if copy is None:
                self.rect_missing.append(f)
            else:
                self.stripped[f] = copy

    def cleanup_decrypted(self) -> None:
        """Delete all temporary decrypted copies."""
        for copy in self.decrypted.values():
            core.cleanup_temp_copy(copy)
        self.decrypted = {}

    def cleanup_stripped(self) -> None:
        """Delete all temporary copies without the removed rect."""
        for copy in self.stripped.values():
            core.cleanup_temp_copy(copy)
        self.stripped = {}

    def cleanup(self) -> None:
        """Delete all temporary copies."""
        self.cleanup_stripped()
        self.cleanup_decrypted()


class SelectFilesScreen(Screen):
    BINDINGS = [*_BACK_LR]

    def __init__(self, initial_pattern: str = "") -> None:
        super().__init__()
        self._initial_pattern = initial_pattern or "*.pdf"
        self._suppress_list_refresh: bool = False
        self._found_files: List[Path] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("[b]Step 1/4 — Select PDF(s)[/b]\n"),
            Static(f"Working directory: {Path.cwd()}\n"),
            Static("", id="found_label"),
            ListView(id="file_list"),
            Label("File name or pattern (e.g. report.pdf or *.pdf):"),
            Static("Hint: Use * as a wildcard to select multiple files at once.\n"),
            Input(value=self._initial_pattern, placeholder="*.pdf", id="pattern"),
            Horizontal(
                Button("Next  [↵ Enter]", id="next", variant="primary"),
                Button("Back (Alt+←)", id="back"),
            ),
            Static("", id="status"),
        )
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_file_list(set_focus=True)

    def on_screen_resume(self) -> None:
        # Restore cursor and focus without re-scanning.  When all wizard screens
        # are pushed synchronously in App.on_mount, lv.index can be left at None
        # because ListView.extend() sets index=0 only if len(self)==1 at the
        # moment mount() is called — but that check races with the pending
        # AwaitRemove from a prior lv.clear().
        lv: ListView = self.query_one("#file_list", ListView)
        if self._found_files:
            if lv.index is None:
                lv.index = 0
            lv.focus()
        else:
            self.query_one("#pattern", Input).focus()

    def _refresh_file_list(self, set_focus: bool = False) -> None:
        pattern = self.query_one("#pattern", Input).value.strip() or "*.pdf"
        self._found_files = core.expand_pdf_patterns([pattern])
        n = len(self._found_files)
        word = "file" if n == 1 else "files"
        self.query_one("#found_label", Static).update(f"Found {n} PDF {word}:")
        lv: ListView = self.query_one("#file_list", ListView)
        lv.clear()
        for f in self._found_files:
            lv.append(ListItem(Label(str(f))))
        if set_focus:
            if self._found_files:
                lv.focus()
            else:
                self.query_one("#pattern", Input).focus()

    @on(Input.Changed, "#pattern")
    def _on_pattern_changed(self, _: Input.Changed) -> None:
        if self._suppress_list_refresh:
            self._suppress_list_refresh = False
            return
        self._refresh_file_list()

    @on(ListView.Highlighted, "#file_list")
    def _on_file_highlighted(self, event: ListView.Highlighted) -> None:
        if event.item is None:
            return
        lv: ListView = self.query_one("#file_list", ListView)
        idx = lv.index
        if idx is not None and 0 <= idx < len(self._found_files):
            self._suppress_list_refresh = True
            self.query_one("#pattern", Input).value = str(self._found_files[idx])

    @on(ListView.Selected, "#file_list")
    def _on_file_selected(self, _: ListView.Selected) -> None:
        self._next()

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(Input.Submitted, "#pattern")
    @on(Button.Pressed, "#next")
    def _next(self) -> None:
        pattern = self.query_one("#pattern", Input).value.strip()
        status: Static = self.query_one("#status", Static)
        if not pattern:
            status.update("Please enter a path or pattern.")
            return
        files = core.expand_pdf_patterns([pattern])
        if not files:
            status.update(f"No PDF files match: {pattern}")
            return
        self.app.wizard.files = files  # type: ignore[attr-defined]
        status.update("")

        def _continue(ok: bool) -> None:
            if ok:
                self.app.push_screen(SelectModeScreen())
            else:
                status.update("Signing cancelled — the selected PDF is password-protected.")

        # Encrypted PDFs are unlocked here so every later step (field listing,
        # rect extraction, signing) works on a readable file.
        self.app.unlock_encrypted_files(files, _continue)  # type: ignore[attr-defined]


class SelectModeScreen(Screen):
    BINDINGS = [*_BACK_LR]

    def compose(self) -> ComposeResult:
        files: List[Path] = self.app.wizard.files  # type: ignore[attr-defined]
        preview_N = 5
        preview = "\n".join(f"  • {f}" for f in files[:preview_N])
        if len(files) > preview_N:
            preview += f"\n  … and {len(files) - preview_N} more"
        yield Header()
        yield Vertical(
            Static("[b]Step 2/4 — Choose signing mode[/b]\n"),
            Static(f"Files selected ({len(files)}):\n{preview}\n"),
            Button("Use a signature field built into the PDF", id="mode_field", variant="primary"),
            Button("Place the signature in a custom area", id="mode_geom"),

            Button("Back (Alt+←)", id="back"),
        )
        yield Footer()

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(Button.Pressed, "#mode_field")
    def _field(self) -> None:
        self.app.wizard.mode = "field"  # type: ignore[attr-defined]
        self.app.push_screen(PickFieldScreen())

    @on(Button.Pressed, "#mode_geom")
    def _geom(self) -> None:
        self.app.wizard.mode = "geometry"  # type: ignore[attr-defined]
        self.app.push_screen(PickGeometryScreen())


class PickFieldScreen(Screen):
    """Lists fields detected in the *first* selected file and lets the user pick one."""

    BINDINGS = [*_BACK_LR]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("[b]Step 3/4 — Pick a signature field[/b]\n"),
            Static("", id="hint"),
            ListView(id="fields"),
            Horizontal(
                Button("Sign at the selected field", id="use", variant="primary"),
                Button("Back (Alt+←)", id="back"),
            ),
        )
        yield Footer()

    def on_mount(self) -> None:
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        first = wiz.files[0]
        hint: Static = self.query_one("#hint", Static)
        hint.update(f"Fields detected in: {first}")
        lv: ListView = self.query_one("#fields", ListView)
        try:
            for name in core.list_fields(wiz.unlocked(first)):
                lv.append(ListItem(Label(name)))
            if lv.children:
                lv.index = 0
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr or ""
            if core.is_encryption_error(stderr):
                hint.update(
                    f"{first} is password-protected — go back to step 1 and select it "
                    "again to unlock it."
                )
            else:
                hint.update(f"Could not list fields in {first}: {stderr.strip() or exc}")
        except Exception as exc:  # noqa: BLE001
            hint.update(f"Could not list fields in {first}: {exc}")

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(ListView.Selected, "#fields")
    @on(Button.Pressed, "#use")
    def _use(self) -> None:
        lv: ListView = self.query_one("#fields", ListView)
        item = lv.highlighted_child
        if item is None:
            return
        label = item.query_one(Label)
        self.app.wizard.field = str(label.renderable)  # type: ignore[attr-defined]
        self.app.push_screen(PickCertScreen())


class PickGeometryScreen(Screen):
    """Geometry mode: pick a page, pick or enter a bbox, give the field a name."""

    BINDINGS = [*_BACK_LR]

    DEFAULT_FIELD_SPEC = "1/320,750,470,825/MY_CUSTOM_FIELD"  # 150x75pt

    def __init__(self) -> None:
        super().__init__()
        self._okular_temp: Optional[Path] = None
        # rect annotations of the (first) input file, in list order
        self._rects: List[core.RectAnnotation] = []
        self._rect_labels: List[Label] = []
        # snapshot taken before Okular opens, to detect the newly drawn rect
        self._original_rects: List[core.RectAnnotation] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("[b]Step 3/4 — Signature placement[/b]\n"),
            Static(f"Format: PAGE/X1,Y1,X2,Y2/NAME — e.g. `{self.DEFAULT_FIELD_SPEC}`.\n"),
            Label("Manually specify field (or just use the default):"),
            Input(value=self.DEFAULT_FIELD_SPEC, id="field"),
            Button("Open copy in Okular to draw rect", id="okular_open"),
            Static("", id="rect_hint"),
            ListView(id="rects"),
            Checkbox("Delete this rect before signing", value=True, id="delete_rect"),
            Horizontal(
                Button("Use this area  [↵ Enter]", id="use", variant="primary"),
                Button("Back (Alt+←)", id="back"),
            ),
            Static("", id="status"),
        )
        yield Footer()

    def on_mount(self) -> None:
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        files: List[Path] = wiz.files
        try:
            rects = core.find_rect_annotations(wiz.unlocked(files[0]))
        except Exception as exc:  # noqa: BLE001
            rects = []
            self.query_one("#status", Static).update(f"Error reading rects: {exc}")
        self._rects = rects
        # Kept here because the list items are not mounted (queryable) yet.
        self._rect_labels = [Label(rect.label()) for rect in rects]
        lv: ListView = self.query_one("#rects", ListView)
        for label in self._rect_labels:
            lv.append(ListItem(label))
        if rects:
            # Newer textual versions do not set the index on append; without this
            # the first "down" would only highlight the first rect.
            lv.index = 0
        self.query_one("#delete_rect", Checkbox).display = bool(rects)

        # mention file name
        basename = files[0].name
        if rects:
            self.query_one("#rect_hint", Static).update(
                f"{len(rects)} rect(s) found in {basename} — pick one:"
            )
            self.query_one("#field", Input).value = rects[0].field_spec()
        else:
            self.query_one("#rect_hint", Static).update(
                f"No rects found in {basename} — open Okular to draw one."
            )
        self._refresh_selection()

    def _selected_index(self) -> Optional[int]:
        """Index of the listed rect whose page and box are currently in the field spec."""
        spec_rect = core.rect_from_field_spec(self.query_one("#field", Input).value)
        return next((i for i, r in enumerate(self._rects) if r == spec_rect), None)

    def _refresh_selection(self) -> None:
        """Mark the rect taken over into the field spec with "(selected)"."""
        selected = self._selected_index()
        for i, (rect, label) in enumerate(zip(self._rects, self._rect_labels)):
            suffix = " (selected)" if i == selected else ""
            label.update(rect.label() + suffix)
        self.query_one("#delete_rect", Checkbox).disabled = selected is None

    @on(Input.Changed, "#field")
    def _field_changed(self) -> None:
        self._refresh_selection()

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(Button.Pressed, "#okular_open")
    def _okular_open(self) -> None:
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        source = wiz.unlocked(wiz.files[0])
        try:
            self._original_rects = core.find_rect_annotations(source)
        except Exception:
            self._original_rects = []
        fd, tmp_str = tempfile.mkstemp(suffix=".pdf", prefix="signpdf-rect-")
        os.close(fd)
        self._okular_temp = Path(tmp_str)
        shutil.copy2(source, self._okular_temp)
        self.query_one("#status", Static).update(
            "Okular opened. Draw ONE rectangle annotation\n"
            "(1. Activate annotation toolbar from *Tools* menu or press (F6);\n"
            "2. Select Rectangle (hidden inside the Arrow-dropdown) or press Alt + 0)\n"
            "save (Ctrl+S), then close Okular — the rect will be imported automatically."
        )
        self._run_okular()

    @work(thread=True)
    def _run_okular(self) -> None:
        try:
            subprocess.run(
                ["okular", str(self._okular_temp)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            copy_rects = core.find_rect_annotations(self._okular_temp)
            new_rects = [r for r in copy_rects if r not in self._original_rects]
        except Exception as exc:  # noqa: BLE001
            self.app.call_from_thread(self._set_status, f"Error: {exc}")
            return
        self.app.call_from_thread(self._handle_okular_result, new_rects)

    def _set_status(self, msg: str) -> None:
        self.query_one("#status", Static).update(msg)

    def _handle_okular_result(self, new_rects: List[core.RectAnnotation]) -> None:
        status: Static = self.query_one("#status", Static)
        if not new_rects:
            status.update(
                "No new rect found. Make sure you drew a rectangle annotation\n"
                "and saved (Ctrl+S) before closing Okular. Try again."
            )
            return
        if len(new_rects) > 1:
            status.update(
                f"{len(new_rects)} new rects found — please keep exactly one and try again."
            )
            return
        rect = new_rects[0]
        self.query_one("#field", Input).value = rect.field_spec()
        status.update(f"Imported: {rect.label()}  (edit field name above if needed)")
        self.query_one("#use", Button).focus()

    @on(ListView.Selected, "#rects")
    def _rect_selected(self, event: ListView.Selected) -> None:
        index = event.list_view.index
        if index is None or index >= len(self._rects):
            return
        self.query_one("#field", Input).value = self._rects[index].field_spec()
        self.query_one("#use", Button).focus()

    @on(Input.Submitted, "#field")
    @on(Button.Pressed, "#use")
    def _use(self) -> None:
        spec = self.query_one("#field", Input).value.strip()
        if spec.count("/") != 2:
            self.query_one("#status", Static).update(
                "Spec must be PAGE/X1,Y1,X2,Y2/NAME (two slashes)."
            )
            return
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        wiz.field = spec
        selected = self._selected_index()
        delete = self.query_one("#delete_rect", Checkbox).value
        wiz.remove_rect = self._rects[selected] if selected is not None and delete else None
        self.app.push_screen(PickCertScreen())


class PickCertScreen(Screen):
    BINDINGS = [*_BACK_LR]

    def compose(self) -> ComposeResult:
        cfg = _load_config_or_none()
        default = str(cfg.default_cert) if cfg and cfg.default_cert else ""
        yield Header()
        yield Vertical(
            Static("[b]Step 4/4 — Certificate[/b]\n"),
            Label("Certificate file (.p12):"),
            Input(value=default, placeholder="/path/to/cert.p12", id="cert"),
            Horizontal(
                Button("Next  [↵ Enter]", id="next", variant="primary"),
                Button("Back (Alt+←)", id="back"),
            ),
            Static("", id="status"),
        )
        yield Footer()

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(Input.Submitted, "#cert")
    def _cert_submitted(self, _: Input.Submitted) -> None:
        self._next()

    @on(Button.Pressed, "#next")
    def _next(self) -> None:
        value = self.query_one("#cert", Input).value.strip()
        if not value:
            self.query_one("#status", Static).update("Certificate path required.")
            return
        path = Path(value).expanduser()
        if not path.is_file():
            self.query_one("#status", Static).update(f"Not a file: {path}")
            return
        self.app.wizard.cert = path  # type: ignore[attr-defined]
        self.app.push_screen(ConfirmScreen())




class FeedbackModal(ModalScreen):
    """Modal for sending feedback to the developer."""

    BINDINGS = [
        *_LR,
        Binding("escape", "app.pop_screen", show=False),
        Binding("alt+left", "app.pop_screen", show=False),
        Binding("ctrl+q", "request_quit", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Vertical(
            Static("[b]Send feedback[/b]\n"),
            Static(
                "No personal data is sent unless you include it below.\n",
                classes="feedback-hint",
            ),
            TextArea(id="message"),
            Label("Your email (optional):"),
            Input(placeholder="you@example.com", id="email"),
            Checkbox(f"Include version info (signpdf-ui v{_version})", value=True, id="include_version"),
            Static(
                "Submitted data is stored on third-party servers and used only to improve this app.",
                classes="feedback-hint",
            ),
            Checkbox("I agree to storage and processing of the above data.", value=False, id="consent"),
            Horizontal(
                Button("Send", id="send", variant="primary", disabled=True),
                Button("Back (Alt+←)", id="back"),
            ),
            Static("", id="status"),
            id="modal_inner",
        )

    def on_mount(self) -> None:
        self._confirm_quit = False
        self.query_one("#message", TextArea).focus()

    def action_request_quit(self) -> None:
        message = self.query_one("#message", TextArea).text.strip()
        if message and not self._confirm_quit:
            self._confirm_quit = True
            self.query_one("#status", Static).update(
                "Message not sent. Press Ctrl+q again to quit."
            )
            return
        self.app.exit()

    @on(Checkbox.Changed, "#consent")
    def _consent_changed(self, event: Checkbox.Changed) -> None:
        self.query_one("#send", Button).disabled = not event.value

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#send")
    def _send(self) -> None:
        message = self.query_one("#message", TextArea).text.strip()
        if not message:
            self.query_one("#status", Static).update("Please enter a message.")
            return
        email = self.query_one("#email", Input).value.strip()
        version = _version if self.query_one("#include_version", Checkbox).value else ""
        self.query_one("#send", Button).disabled = True
        self.query_one("#back", Button).disabled = True
        self.query_one("#status", Static).update("Sending…")
        self._post(message, email, version)

    @work(thread=True)
    def _post(self, message: str, email: str, version: str) -> None:
        try:
            success = feedback.send_feedback(message, email=email, version=version)
            if success:
                self.app.call_from_thread(self._on_success)
            else:
                self.app.call_from_thread(self._on_error, message, email, version)
        except Exception:
            self.app.call_from_thread(self._on_error, message, email, version)

    def _on_success(self) -> None:
        send = self.query_one("#send", Button)
        send.label = "✓ Sent"
        send.variant = "success"
        self.query_one("#status", Static).update("Sending… done.")
        self.query_one("#back", Button).disabled = False

    def _on_error(self, message: str, email: str, version: str) -> None:
        send = self.query_one("#send", Button)
        try:
            saved = feedback.save_feedback_locally(message, email=email, version=version)
            send.label = "✓ Saved locally"
            send.variant = "warning"
            self.query_one("#status", Static).update(f"Sending… failed. Saved to: {saved}")
        except OSError:
            send.label = "✗ Send failed"
            send.variant = "error"
            send.disabled = False
            self.query_one("#status", Static).update("Sending… failed.")
        self.query_one("#back", Button).disabled = False


class WrongPasswordModal(ModalScreen):
    """Shown when pyhanko rejects the PKCS#12 password."""

    BINDINGS = [*_LR]

    def compose(self) -> ComposeResult:
        yield Vertical(
            Static("[b]Wrong password![/b]\n", classes="warning-title"),
            Static("The certificate password was rejected.\nPlease check your password and try again."),
            Horizontal(
                Button("Try again", id="retry", variant="primary"),
                Button("Back", id="back"),
            ),
            id="modal_inner",
        )

    def on_mount(self) -> None:
        self.query_one("#retry", Button).focus()

    @on(Button.Pressed, "#retry")
    def _retry(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.dismiss(False)


class PasswordModal(ModalScreen):
    """Modal that prompts for the PKCS#12 password without suspending the UI."""

    BINDINGS = [*_LR]

    def __init__(self, is_demo: bool = False) -> None:
        super().__init__()
        self._is_demo = is_demo

    def compose(self) -> ComposeResult:
        title = (
            "[b]Certificate password[/b]\n(demo file detected — password auto-filled)\n"
            if self._is_demo
            else "[b]Certificate password[/b]\n"
        )
        yield Vertical(
            Static(title),
            Input(password=True, placeholder="password", id="pw"),
            Horizontal(
                Button("Sign  [↵ Enter]", id="submit", variant="primary"),
                Button("Cancel", id="cancel"),
            ),
            Static("", id="status"),
            id="modal_inner",
        )

    def on_mount(self) -> None:
        pw = self.query_one("#pw", Input)
        if self._is_demo:
            pw.value = paths.FIXTURE_P12_PASSWORD
        pw.focus()

    @on(Input.Submitted, "#pw")
    def _enter(self, _event: Input.Submitted) -> None:
        self._submit()

    @on(Button.Pressed, "#submit")
    def _on_submit(self) -> None:
        self._submit()

    def _submit(self) -> None:
        pw = self.query_one("#pw", Input).value
        if not pw:
            self.query_one("#status", Static).update("Password must not be empty.")
            return
        self.dismiss(pw)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class EncryptedPdfModal(ModalScreen):
    """Asks for the password of an encrypted (password-protected) PDF.

    Dismisses with the accepted password (possibly ""), or None if the user
    cancels. The password is verified inside the modal, so a wrong entry can
    be corrected without leaving the dialog.
    """

    BINDINGS = [
        *_LR,
        Binding("escape", "cancel", show=False),
    ]

    def __init__(self, pdf_file: Path, empty_password_works: bool) -> None:
        super().__init__()
        self._pdf_file = pdf_file
        self._empty_ok = empty_password_works

    def compose(self) -> ComposeResult:
        if self._empty_ok:
            explanation = (
                "It uses an [b]empty password[/b], which is already filled in below —\n"
                "just press [b]Unlock[/b] to continue."
            )
        else:
            explanation = "Please enter the password needed to open it."
        yield Vertical(
            Static("[b]This PDF is password-protected[/b]\n", classes="warning-title"),
            Static(f"{self._pdf_file.name}\n"),
            Static(f"{explanation}\n"),
            Label("Password:"),
            Input(password=True, placeholder="(empty)", id="pdf_pw"),
            Static(
                "A temporary decrypted copy is created for signing and deleted afterwards.\n"
                "Note: the signed output file will [b]not[/b] be password-protected.",
                classes="feedback-hint",
            ),
            Horizontal(
                Button("Unlock  [↵ Enter]", id="unlock", variant="primary"),
                Button("Cancel signing", id="cancel"),
            ),
            Static("", id="status"),
            id="modal_inner",
        )

    def on_mount(self) -> None:
        self.query_one("#pdf_pw", Input).focus()

    @on(Input.Submitted, "#pdf_pw")
    @on(Button.Pressed, "#unlock")
    def _unlock(self) -> None:
        pw_input = self.query_one("#pdf_pw", Input)
        password = pw_input.value
        if core.check_pdf_password(self._pdf_file, password):
            self.dismiss(password)
            return
        pw_input.value = ""
        pw_input.focus()
        self.query_one("#status", Static).update("Wrong password — please try again.")

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmScreen(Screen):
    """Shows a summary, the pyhanko command(s) inline, and triggers signing."""

    BINDINGS = [*_BACK_LR]

    def __init__(self) -> None:
        super().__init__()
        self._cmds: List[List[str]] = []

    def compose(self) -> ComposeResult:
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        # Done here (not in on_mount) so the summary below can report the result.
        wiz.prepare_rect_removal()
        cert_name = wiz.cert.name if wiz.cert else "(none)"
        if wiz.mode == "field":
            signing_method = "Signature field in PDF"
            location = wiz.field
        else:
            parts = wiz.field.split("/", 2)
            signing_method = "Custom placement"
            location = (
                f"page {parts[0]}, area {parts[1]} (label: {parts[2]})"
                if len(parts) == 3 else wiz.field
            )
        if wiz.remove_rect is not None:
            location += f"\nDelete rect:    {wiz.remove_rect.label()}"
            if wiz.rect_missing:
                missing = ", ".join(f.name for f in wiz.rect_missing)
                location += f"\n                (not found in {missing} — signed unchanged)"
        files_preview = "\n".join(f"  • {f.name} → {core.output_path_for(f).name}" for f in wiz.files[:10])
        if len(wiz.files) > 10:
            files_preview += f"\n  … and {len(wiz.files) - 10} more"
        n = len(wiz.files)
        cmd_hint = (
            "FYI: this command will be executed:"
            if n == 1
            else f"FYI: these {n} commands will be executed:"
        )
        n_decrypted = len(wiz.decrypted)
        if n_decrypted:
            word = "file was" if n_decrypted == 1 else "files were"
            decrypt_note = [
                Static(
                    f"[b]Note:[/b] {n_decrypted} password-protected {word} unlocked for signing.\n"
                    "The signed output will not be password-protected.\n",
                    classes="warning-title",
                )
            ]
        else:
            decrypt_note = []
        yield Header()
        yield Vertical(
            Static("[b]Confirm[/b]\n"),
            Static(
                f"Signing method: {signing_method}\n"
                f"Location:       {location}\n"
                f"Certificate:    {cert_name}\n"
                f"Files ({n}):\n{files_preview}\n"
            ),
            *decrypt_note,
            Horizontal(
                Button("Sign", id="sign", variant="primary"),
                Button("Back (Alt+←)", id="back"),
            ),
            Static(cmd_hint, id="cmd_hint"),
            RichLog(id="cmd_box", highlight=False, markup=False),
            Button("Copy to clipboard", id="copy"),
            Static("", id="status"),
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#sign", Button).focus()
        cfg = _load_config_or_none()
        log: RichLog = self.query_one("#cmd_box", RichLog)
        if cfg is None:
            log.write("Config not found. Run `signpdf-ui --init` first.")
            self.query_one("#sign", Button).disabled = True
            self.query_one("#copy", Button).disabled = True
            log.styles.height = 3
            return
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        for f in wiz.files:
            cmd = core.build_sign_command(
                input_file=wiz.source_for(f),
                output_file=core.output_path_for(f),
                field=wiz.field,
                cert_path=wiz.cert,
                pyhanko_config=cfg.pyhanko_config,
                style_name=cfg.style_name,
            )
            self._cmds.append(cmd)
            log.write(shlex.join(cmd))
        log.styles.height = min(len(self._cmds), 5) + 3  # borders(2) + horizontal scrollbar(1)

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.app.pop_screen()

    @on(Button.Pressed, "#copy")
    def _copy(self) -> None:
        if not self._cmds:
            return
        text = "\n".join(shlex.join(cmd) for cmd in self._cmds)
        for args in (
            ["wl-copy"],                           # Wayland
            ["xclip", "-selection", "clipboard"],  # X11
            ["xsel", "--clipboard", "--input"],    # X11 alternative
        ):
            try:
                subprocess.run(args, input=text, text=True, check=True,
                               capture_output=True, timeout=2)
                self.query_one("#status", Static).update("Copied to clipboard.")
                return
            except (FileNotFoundError, subprocess.CalledProcessError,
                    subprocess.TimeoutExpired):
                continue
        self.app.copy_to_clipboard(text)  # OSC 52 fallback
        self.query_one("#status", Static).update("Copied to clipboard.")

    @on(Button.Pressed, "#sign")
    def _sign(self) -> None:
        if not self._cmds:
            self.query_one("#status", Static).update("Config not found. Run `signpdf-ui --init` first.")
            return
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        is_demo = bool(wiz.files) and _is_demo_file(wiz.files[0])
        self.app.push_screen(PasswordModal(is_demo=is_demo), callback=self._on_password)

    def _on_password(self, password: Optional[str], _encryption_retry: bool = False) -> None:
        if password is None:
            return
        cfg = _load_config_or_none()
        if cfg is None:
            return
        wiz: WizardState = self.app.wizard  # type: ignore[attr-defined]
        results = []
        for f in wiz.files:
            out = core.output_path_for(f)
            cmd = core.build_sign_command(
                input_file=wiz.source_for(f),
                output_file=out,
                field=wiz.field,
                cert_path=wiz.cert,
                pyhanko_config=cfg.pyhanko_config,
                style_name=cfg.style_name,
            )
            proc = core.run_sign_command(
                cmd,
                pyhanko_config=cfg.pyhanko_config,
                stdin=f"{password}\n",
                capture_output=True,
                start_new_session=True,  # detaches /dev/tty so getpass reads stdin
            )
            results.append((f, out, proc.returncode, proc.stderr or ""))
        all_failed = all(rc != 0 for _, _, rc, _ in results)
        if all_failed and any(core.is_wrong_password_error(stderr) for _, _, _, stderr in results):
            self.app.push_screen(WrongPasswordModal(), callback=self._on_wrong_password)
            return
        if (
            all_failed
            and not _encryption_retry
            and any(core.is_encryption_error(stderr) for _, _, _, stderr in results)
        ):
            # Safety net: the input turned out to be encrypted although the
            # up-front check in unlock_encrypted_files did not flag it.
            def _after_unlock(ok: bool) -> None:
                if ok:
                    wiz.prepare_rect_removal()  # now from the decrypted copies
                    self._on_password(password, _encryption_retry=True)
                else:
                    self.app.push_screen(SignResultScreen(results=results))

            self.app.unlock_encrypted_files(wiz.files, _after_unlock)
            return
        self.app.push_screen(SignResultScreen(results=results, decrypted=bool(wiz.decrypted)))

    def _on_wrong_password(self, retry: bool) -> None:
        if retry:
            self.app.push_screen(PasswordModal(), callback=self._on_password)


class SignResultScreen(Screen):
    """Shows per-file signing results with optional Okular open buttons."""

    BINDINGS = [
        Binding("escape", "action_done", "Done", show=False),
        Binding("alt+left", "action_done", "Done", show=False),
        *_LR,
    ]

    def __init__(self, results: List, decrypted: bool = False) -> None:
        super().__init__()
        self._results = results  # List of (in_path, out_path, returncode, stderr)
        self._decrypted = decrypted
        self._success_outputs: List[Path] = [
            out for _, out, rc, _ in results if rc == 0 and out.is_file()
        ]

    def compose(self) -> ComposeResult:
        rect_missing = self.app.wizard.rect_missing  # type: ignore[attr-defined]
        lines = []
        for in_f, out_f, rc, stderr in self._results:
            icon = "✓" if rc == 0 else "✗"
            lines.append(f"  {icon} {in_f.name} → {out_f.name}")
            if in_f in rect_missing:
                lines.append("      (rect to delete not found — left unchanged)")
            if rc != 0:
                for line in core.clean_sign_stderr(stderr or "").splitlines()[:4]:
                    lines.append(f"      {line}")
        decrypt_note = (
            [
                Static(
                    "Reminder: the input was password-protected — the signed output is not.\n",
                    classes="warning-title",
                )
            ]
            if self._decrypted and self._success_outputs
            else []
        )
        yield Header()
        yield Vertical(
            Static("[b]Signing results[/b]\n"),
            Static("\n".join(lines) + "\n"),
            *decrypt_note,
            *[
                Button(f"Open {out_f.name} in Okular", id=f"okular_{i}")
                for i, out_f in enumerate(self._success_outputs)
            ],
            Button("Done (back to menu)", id="done", variant="primary"),
        )
        yield Footer()

    @on(Button.Pressed, "#done")
    def action_done(self) -> None:
        # Leaving the wizard: drop the temporary (plaintext) copies.
        self.app.wizard.cleanup()  # type: ignore[attr-defined]
        # screen_stack[0] is Textual's blank base Screen; [1] is MainMenu.
        while len(self.app.screen_stack) > 2:
            self.app.pop_screen()

    @on(Button.Pressed)
    def _any_button(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("okular_"):
            idx = int(bid.split("_", 1)[1])
            subprocess.Popen(
                ["okular", str(self._success_outputs[idx])],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


# ---------------------------------------------------------------------------
# Help screen
# ---------------------------------------------------------------------------


class HelpScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "Close", show=False),
        Binding("f1", "app.pop_screen", "Close", show=False),
        Binding("alt+left", "app.pop_screen", "Close", show=False),
        *_LR,
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("[b]Keyboard shortcuts[/b]\n"),
            Static(
                "  Tab / Shift+Tab        — move between fields\n"
                "  Up / Down              — same as Tab / Shift+Tab\n"
                "  Left / Right           — switch between side-by-side buttons\n"
                "  Enter / Space          — activate focused button\n"
                "  Escape / Alt+←          — go back\n"
                "  F1                     — show this help\n"
                "  Ctrl+q                 — quit (from any screen)\n"
            ),
            Button("Close", id="close"),
        )
        yield Footer()

    @on(Button.Pressed, "#close")
    def _close(self) -> None:
        self.app.pop_screen()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


class SignPdfUiApp(App):
    TITLE = f"signpdf-ui v{_version}"
    COMMANDS = frozenset()
    ENABLE_COMMAND_PALETTE = False  # removes "^p palette" from the footer

    CSS = """
    Screen {
        align: center middle;
    }
    Vertical {
        width: 80%;
        max-width: 100;
        padding: 1 2;
    }
    Button {
        margin: 0 1;
    }
    Vertical > Button {
        width: 100%;
    }
    Input {
        margin-bottom: 1;
    }
    ListView {
        height: 10;
        border: solid $primary;
    }
    SelectFilesScreen #file_list {
        height: 5;
    }
    /* shrink to the few rects usually found, leaving room for the buttons below */
    PickGeometryScreen #rects {
        height: auto;
        max-height: 10;
    }
    RichLog {
        height: 12;
        border: solid $accent;
    }
    ModalScreen {
        align: center middle;
    }
    #modal_inner {
        width: 80%;
        max-width: 100;
        padding: 1 2;
        background: $surface;
        border: solid $primary;
    }
    .warning-title {
        color: $error;
    }
    MainMenu #edit_ui {
        margin: 1 1 0 1;
    }
    MainMenu #feedback {
        margin: 1 1 0 1;
    }
    MainMenu #quit {
        margin: 1 1 0 1;
    }
    ConfirmScreen #cmd_hint {
        margin-top: 1;
    }
    WrongPasswordModal #modal_inner {
        border: solid $error;
    }
    /* height: auto keeps the dialog compact so the status line stays right
       below the buttons instead of being pushed to the screen bottom. */
    EncryptedPdfModal #modal_inner {
        border: solid $warning;
        height: auto;
    }
    EncryptedPdfModal Horizontal {
        height: auto;
        margin-top: 1;
    }
    WrongPasswordModal Horizontal {
        margin-top: 1;
    }
    FeedbackModal TextArea {
        height: 8;
        margin-bottom: 1;
    }
    FeedbackModal Checkbox {
        margin-bottom: 1;
    }
    .feedback-hint {
        color: $text-muted;
    }
    """

    BINDINGS = [
        Binding("ctrl+c", "app.quit", "Quit", show=False),
        Binding("ctrl+q", "quit", "Quit", key_display="Ctrl+q"),
        Binding("tab", "focus_next", "Next field", key_display="Tab", priority=True),
        Binding("shift+tab", "focus_previous", "Prev field", key_display="Shift+Tab", priority=True),
        Binding("up", "focus_previous", show=False),
        Binding("down", "focus_next", show=False),
        Binding("left", "focus_previous", show=False),
        Binding("right", "focus_next", show=False),
        Binding("f1", "show_help", "Help", key_display="F1"),
    ]

    def __init__(self, initial_files: Optional[List[Path]] = None) -> None:
        super().__init__()
        self.wizard = WizardState()
        self._initial_files = initial_files or []

    def on_mount(self) -> None:
        self.push_screen(MainMenu())
        if self._initial_files:
            self.wizard.files = self._initial_files
            self.push_screen(SelectFilesScreen(initial_pattern=str(self._initial_files[0])))
            self.unlock_encrypted_files(
                self._initial_files,
                lambda ok: self.push_screen(SelectModeScreen()) if ok else None,
            )

    def on_unmount(self) -> None:
        # Safety net: never leave (plaintext) copies behind, even on Ctrl+q.
        self.wizard.cleanup()

    def unlock_encrypted_files(self, files: List[Path], on_done) -> None:
        """Make sure every file in `files` is readable by pyhanko, then call on_done(ok).

        Encrypted files are unlocked interactively (see EncryptedPdfModal) and
        replaced by temporary decrypted copies in ``wizard.decrypted``.
        ``on_done(False)`` means the user cancelled.

        If nothing is encrypted, on_done is called synchronously so the common
        case behaves exactly as before.
        """

        self.wizard.cleanup_decrypted()
        try:
            encrypted = [f for f in files if core.is_encrypted_pdf(f)]
        except Exception:  # noqa: BLE001 - fall back to the regular error paths
            encrypted = []
        if not encrypted:
            on_done(True)
            return
        self._unlock_next(encrypted, 0, on_done, known_passwords=[])

    def _unlock_next(self, encrypted: List[Path], idx: int, on_done, known_passwords: List[str]) -> None:
        if idx >= len(encrypted):
            on_done(True)
            return
        pdf = encrypted[idx]

        # Try the empty password and any password that already worked before,
        # so a batch of files from the same source needs at most one prompt.
        auto = next((pw for pw in known_passwords if core.check_pdf_password(pdf, pw)), None)
        if auto is not None:
            self._apply_password(pdf, auto, encrypted, idx, on_done, known_passwords)
            return

        empty_ok = core.check_pdf_password(pdf, "")

        def _got_password(password: Optional[str]) -> None:
            if password is None:
                self.wizard.cleanup_decrypted()
                on_done(False)
                return
            self._apply_password(pdf, password, encrypted, idx, on_done, known_passwords)

        self.push_screen(EncryptedPdfModal(pdf, empty_password_works=empty_ok), callback=_got_password)

    def _apply_password(
        self, pdf: Path, password: str, encrypted: List[Path], idx: int, on_done, known_passwords: List[str]
    ) -> None:
        try:
            self.wizard.decrypted[pdf] = core.make_decrypted_copy(pdf, password)
        except Exception as exc:  # noqa: BLE001
            self.wizard.cleanup_decrypted()
            self.push_screen(
                MessageScreen(
                    title="Could not decrypt PDF",
                    text=f"{pdf}\n\n{exc}",
                )
            )
            on_done(False)
            return
        if password not in known_passwords:
            known_passwords.append(password)
        self._unlock_next(encrypted, idx + 1, on_done, known_passwords)

    def action_show_help(self) -> None:
        self.push_screen(HelpScreen())


def run_tui(initial_files: Optional[List[Path]] = None) -> int:
    SignPdfUiApp(initial_files=initial_files).run()
    print()  # ensure terminal cursor is on a fresh line after TUI exits
    return 0
