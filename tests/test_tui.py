"""
Unit tests for TUI-specific behaviour.

TestPickGeometryWorker: static checks, no running app needed.
TestConfirmScreenLayout: headless Textual pilot tests for visual layout.
"""

import inspect
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.app import App
from textual.screen import Screen
from textual.widgets import Button, Checkbox, Input, Label, ListView, RichLog, Static, TextArea

from signpdf_ui import core, paths
from signpdf_ui.tui import (
    ConfirmScreen,
    EncryptedPdfModal,
    FeedbackModal,
    PickCertScreen,
    PickFieldScreen,
    PickGeometryScreen,
    SelectFilesScreen,
    SelectModeScreen,
    SignPdfUiApp,
)

from .helpers import add_page_with_rect, make_encrypted_pdf


class TestPickGeometryWorker(unittest.TestCase):
    def test_screen_has_no_call_from_thread(self):
        """Baseline: call_from_thread is on App, not Screen."""
        self.assertTrue(hasattr(App, "call_from_thread"))
        self.assertFalse(hasattr(Screen, "call_from_thread"))

    def test_run_okular_uses_app_call_from_thread(self):
        """_run_okular must delegate to self.app.call_from_thread.

        Screen has no call_from_thread attribute; using self.call_from_thread
        inside a @work(thread=True) method raises AttributeError at runtime.
        """
        source = inspect.getsource(PickGeometryScreen._run_okular)
        self.assertNotIn(
            "self.call_from_thread",
            source,
            "Replace self.call_from_thread with self.app.call_from_thread "
            "(Screen inherits from Widget, not App).",
        )
        self.assertIn("self.app.call_from_thread", source)


def _make_app(cfg, n_files: int) -> SignPdfUiApp:
    """Return a SignPdfUiApp with wizard state pre-filled for n_files."""
    app = SignPdfUiApp()
    app.wizard.files = [paths.fixture_path("demo-form-with-sign-fields.pdf")] * n_files
    app.wizard.cert = paths.fixture_path("test_identity.p12")
    app.wizard.field = "Person1"
    app.wizard.mode = "field"
    return app


class TestSelectFilesScreen(unittest.IsolatedAsyncioTestCase):
    """Tests for the step-1 file picker."""

    async def test_file_list_highlight_updates_input(self):
        """Navigating the file list with ↓/↑ fills the pattern Input."""
        fake_files = [Path("/tmp/alpha.pdf"), Path("/tmp/beta.pdf"), Path("/tmp/gamma.pdf")]

        with patch("signpdf_ui.core.expand_pdf_patterns", return_value=fake_files):
            app = SignPdfUiApp()
            async with app.run_test(size=(120, 40)) as pilot:
                await app.push_screen(SelectFilesScreen())
                await pilot.pause()
                await pilot.pause()

                lv = app.query_one("#file_list", ListView)
                inp = app.query_one("#pattern", Input)

                self.assertEqual(len(list(lv.children)), 3, "List should show all fake files")

                # Focus the list and navigate down — each move should update the Input
                lv.focus()
                await pilot.pause()
                before = inp.value

                await pilot.press("down")
                await pilot.pause()
                after = inp.value

                self.assertIn(
                    after,
                    [str(f) for f in fake_files],
                    "Input must contain a path from the file list after pressing ↓",
                )
                self.assertNotEqual(before, after, "Input should change when list highlight moves")


class TestSelectFilesScreenResume(unittest.IsolatedAsyncioTestCase):
    """Tests for SelectFilesScreen behaviour after returning from a deeper screen."""

    async def test_enter_after_back_from_step2_advances(self):
        """Going back from step 2 to step 1 and pressing Enter must advance to step 2 again.

        Bug: when the app starts with initial_files, all wizard screens are pushed
        synchronously in App.on_mount, so SelectFilesScreen was never the active
        screen.  lv.index could be None and focus could be wrong, causing Enter to
        silently do nothing or show an error instead of advancing.
        """
        fixture = paths.fixture_path("demo-form-with-sign-fields.pdf")
        app = SignPdfUiApp(initial_files=[fixture])
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.pause()
            # App opens directly on step 2
            self.assertIsInstance(app.screen, SelectModeScreen)

            # Navigate back to step 1
            await pilot.press("alt+left")
            await pilot.pause()
            await pilot.pause()
            self.assertIsInstance(app.screen, SelectFilesScreen)

            # Press Enter — must advance back to step 2
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            self.assertIsInstance(
                app.screen,
                SelectModeScreen,
                "Enter on SelectFilesScreen after returning from step 2 must push SelectModeScreen",
            )


class TestPickFieldScreenEnter(unittest.IsolatedAsyncioTestCase):
    """Enter on a list item in PickFieldScreen must advance to PickCertScreen."""

    async def test_enter_on_field_item_advances(self):
        fixture = paths.fixture_path("demo-form-with-sign-fields.pdf")
        app = SignPdfUiApp()
        app.wizard.files = [fixture]
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(PickFieldScreen())
            await pilot.pause()
            await pilot.pause()

            lv = app.query_one("#fields", ListView)
            self.assertGreater(
                len(list(lv.children)), 0, "Field list must be populated from the fixture PDF"
            )

            lv.focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()

            self.assertIsInstance(
                app.screen,
                PickCertScreen,
                "Enter on a field list item must push PickCertScreen",
            )


class TestPickGeometryScreen(unittest.IsolatedAsyncioTestCase):
    """Rect list: page numbers, preselection, "(selected)" marker, delete-before-signing."""

    RECTS_PDF = paths.fixture_path("demo-form-raw-with-rects.pdf")
    RAW_PDF = paths.fixture_path("demo-form-raw.pdf")

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        core.init_config(target_dir=self._tmp / "config")
        self._cfg = core.load_ui_config(self._tmp / "config" / "signpdf-ui.yml")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _app(self, *files: Path) -> SignPdfUiApp:
        app = SignPdfUiApp()
        app.wizard.files = list(files)
        app.wizard.mode = "geometry"
        app.wizard.cert = paths.fixture_path("test_identity.p12")
        return app

    async def _open(self, app, pilot):
        await app.push_screen(PickGeometryScreen())
        for _ in range(3):
            await pilot.pause()

    @staticmethod
    def _labels(app):
        return [str(item.query_one(Label).renderable) for item in app.query_one("#rects", ListView).children]

    async def test_010_first_rect_is_preselected(self):
        app = self._app(self.RECTS_PDF)
        async with app.run_test(size=(120, 40)) as pilot:
            await self._open(app, pilot)
            self.assertEqual(app.query_one("#field", Input).value, "1/57,697,130,727/X1")
            self.assertEqual(
                self._labels(app),
                [
                    "57,697,130,727 (p. 1) (selected)",
                    "221,697,312,726 (p. 1)",
                    "392,698,476,724 (p. 1)",
                ],
            )
            checkbox = app.query_one("#delete_rect", Checkbox)
            self.assertTrue(checkbox.display)
            self.assertTrue(checkbox.value, "deleting the rect must be the default")
            self.assertFalse(checkbox.disabled)

    async def test_020_picking_a_rect_moves_the_marker(self):
        app = self._app(self.RECTS_PDF)
        async with app.run_test(size=(120, 40)) as pilot:
            await self._open(app, pilot)
            app.query_one("#rects", ListView).focus()
            await pilot.press("down", "enter")
            await pilot.pause()
            self.assertEqual(app.query_one("#field", Input).value, "1/221,697,312,726/X1")
            labels = self._labels(app)
            self.assertEqual(labels[0], "57,697,130,727 (p. 1)")
            self.assertEqual(labels[1], "221,697,312,726 (p. 1) (selected)")

    async def test_030_editing_the_box_clears_the_selection(self):
        app = self._app(self.RECTS_PDF)
        async with app.run_test(size=(120, 40)) as pilot:
            await self._open(app, pilot)
            inp = app.query_one("#field", Input)

            # Renaming the field keeps the rect selected ...
            inp.value = "1/57,697,130,727/Signature"
            await pilot.pause()
            self.assertTrue(self._labels(app)[0].endswith("(selected)"))

            # ... changing its geometry does not.
            inp.value = "1/10,20,30,40/Signature"
            await pilot.pause()
            self.assertFalse(any("(selected)" in label for label in self._labels(app)))
            self.assertTrue(app.query_one("#delete_rect", Checkbox).disabled)

            await pilot.click("#use")
            await pilot.pause()
            self.assertIsInstance(app.screen, PickCertScreen)
            self.assertIsNone(app.wizard.remove_rect, "an unselected rect must never be deleted")

    async def test_040_page_number_is_taken_over(self):
        pdf = add_page_with_rect(self.RAW_PDF, self._tmp / "rect-on-page-2.pdf")
        app = self._app(pdf)
        async with app.run_test(size=(120, 40)) as pilot:
            await self._open(app, pilot)
            self.assertEqual(app.query_one("#field", Input).value, "2/100,200,250,275/X1")
            self.assertEqual(self._labels(app), ["100,200,250,275 (p. 2) (selected)"])

    async def test_050_no_rects_keeps_the_default(self):
        app = self._app(self.RAW_PDF)
        async with app.run_test(size=(120, 40)) as pilot:
            await self._open(app, pilot)
            self.assertEqual(app.query_one("#field", Input).value, PickGeometryScreen.DEFAULT_FIELD_SPEC)
            self.assertFalse(app.query_one("#delete_rect", Checkbox).display)

    async def test_060_selected_rect_is_deleted_before_signing(self):
        # The second file has no such rect: it must be signed unchanged (and say so).
        app = self._app(self.RECTS_PDF, self.RAW_PDF)
        with patch("signpdf_ui.tui._load_config_or_none", return_value=self._cfg):
            async with app.run_test(size=(120, 40)) as pilot:
                await self._open(app, pilot)
                await pilot.click("#use")
                await pilot.pause()
                expected = core.RectAnnotation(page=1, box="57,697,130,727")
                self.assertEqual(app.wizard.remove_rect, expected)

                await app.push_screen(ConfirmScreen())
                for _ in range(2):
                    await pilot.pause()
                copy = app.wizard.source_for(self.RECTS_PDF)
                self.assertNotEqual(copy, self.RECTS_PDF)
                self.assertNotIn(expected, core.find_rect_annotations(copy))
                self.assertEqual(len(core.find_rect_annotations(copy)), 2)
                self.assertEqual(app.screen._cmds[0][-3], str(copy.resolve()))
                self.assertEqual(app.wizard.source_for(self.RAW_PDF), self.RAW_PDF)
                self.assertEqual(app.wizard.rect_missing, [self.RAW_PDF])
                text = " ".join(str(s.renderable) for s in app.screen.query(Static))
                self.assertIn("Delete rect:    57,697,130,727 (p. 1)", text)
                self.assertIn("not found in demo-form-raw.pdf", text)
            # app.run_test() exits -> on_unmount cleans up
            self.assertFalse(copy.parent.exists(), "temporary copy without the rect leaked")

    async def test_070_unchecked_box_keeps_the_rect(self):
        app = self._app(self.RECTS_PDF)
        with patch("signpdf_ui.tui._load_config_or_none", return_value=self._cfg):
            async with app.run_test(size=(120, 40)) as pilot:
                await self._open(app, pilot)
                app.query_one("#delete_rect", Checkbox).value = False
                await pilot.click("#use")
                await pilot.pause()
                self.assertIsNone(app.wizard.remove_rect)
                await app.push_screen(ConfirmScreen())
                await pilot.pause()
                self.assertEqual(app.wizard.source_for(self.RECTS_PDF), self.RECTS_PDF)


class TestMainMenuLayout(unittest.IsolatedAsyncioTestCase):
    """Headless pilot tests for the main menu layout."""

    async def test_all_buttons_same_width(self):
        """All buttons in the main menu must have the same width."""
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            buttons = list(app.query("#menu Button").results(Button))
            self.assertGreater(len(buttons), 1, "Expected multiple buttons in #menu")
            widths = [b.size.width for b in buttons]
            self.assertEqual(
                len(set(widths)),
                1,
                f"Main menu buttons have different widths: "
                f"{[(b.id, w) for b, w in zip(buttons, widths)]}",
            )


class TestConfirmScreenLayout(unittest.IsolatedAsyncioTestCase):
    """Headless pilot tests that catch visual layout regressions."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        core.init_config(target_dir=tmp)
        self._cfg = core.load_ui_config(tmp / "signpdf-ui.yml")

    async def test_cmd_box_visible_for_single_file(self):
        """RichLog must have at least 1 visible content row for n=1.

        With a horizontal scrollbar present, the widget needs height >= 4:
          1 (top border) + 1 (content) + 1 (h-scrollbar) + 1 (bottom border).
        The bug was min(1,5)+2 = 3, leaving scrollable_content_region.height=0.
        """
        app = _make_app(self._cfg, n_files=1)
        with patch("signpdf_ui.tui._load_config_or_none", return_value=self._cfg):
            async with app.run_test(size=(120, 40)) as pilot:
                await app.push_screen(ConfirmScreen())
                await pilot.pause()
                await pilot.pause()
                log = app.query_one("#cmd_box", RichLog)
                visible_rows = log.scrollable_content_region.height
                self.assertGreater(
                    visible_rows,
                    0,
                    f"Command not visible: scrollable_content_region.height={visible_rows}, "
                    f"outer height={log.outer_size.height}. "
                    "Horizontal scrollbar is consuming the only content row.",
                )

    async def test_cmd_box_visible_for_multiple_files(self):
        """RichLog must show content for n=3 (below the cap of 5)."""
        app = _make_app(self._cfg, n_files=3)
        with patch("signpdf_ui.tui._load_config_or_none", return_value=self._cfg):
            async with app.run_test(size=(120, 40)) as pilot:
                await app.push_screen(ConfirmScreen())
                await pilot.pause()
                await pilot.pause()
                log = app.query_one("#cmd_box", RichLog)
                self.assertGreater(
                    log.scrollable_content_region.height,
                    0,
                    f"Commands not visible for n=3: "
                    f"scrollable_content_region.height={log.scrollable_content_region.height}",
                )


class TestFeedbackModal(unittest.IsolatedAsyncioTestCase):
    """Tests for the FeedbackModal consent gate and send behaviour."""

    async def test_send_disabled_without_consent(self):
        """Send button must be disabled before the consent checkbox is checked."""
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(FeedbackModal())
            await pilot.pause()
            send_btn = app.screen.query_one("#send", Button)
            self.assertTrue(send_btn.disabled, "Send must be disabled before consent is given")

    async def test_send_enabled_after_consent(self):
        """Checking the consent checkbox must enable the Send button."""
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(FeedbackModal())
            await pilot.pause()
            await pilot.click("#consent")
            await pilot.pause()
            send_btn = app.screen.query_one("#send", Button)
            self.assertFalse(send_btn.disabled, "Send must be enabled after consent is given")

    async def test_feedback_sent_only_with_consent(self):
        """send_feedback is called when consent is given, not before."""
        app = SignPdfUiApp()
        with patch("signpdf_ui.feedback.send_feedback", return_value=True) as mock_send:
            async with app.run_test(size=(120, 40)) as pilot:
                await app.push_screen(FeedbackModal())
                await pilot.pause()

                # Set a message directly on the TextArea
                app.screen.query_one("#message", TextArea).load_text("Test feedback message")
                await pilot.pause()

                # Send is disabled — clicking must not call send_feedback
                await pilot.click("#send")
                await pilot.pause()
                mock_send.assert_not_called()

                # Give consent → Send becomes enabled → click → feedback is sent
                await pilot.click("#consent")
                await pilot.pause()
                await pilot.click("#send")
                await pilot.pause()
                await pilot.pause()  # wait for worker thread callback

                mock_send.assert_called_once()
                args, kwargs = mock_send.call_args
                self.assertEqual(args[0], "Test feedback message")


class TestEncryptedPdfFlow(unittest.IsolatedAsyncioTestCase):
    """Selecting a password-protected PDF must trigger the unlock dialog."""

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        plain = paths.fixture_path("demo-form-with-sign-fields.pdf")
        self.enc_empty = make_encrypted_pdf(plain, self._tmp / "enc_empty.pdf", user_password="")
        self.enc_pw = make_encrypted_pdf(plain, self._tmp / "enc_pw.pdf", user_password="s3cret")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    async def _select_file(self, app, pilot, pdf: Path):
        """Run step 1 of the wizard with `pdf` as the only match."""
        with patch("signpdf_ui.core.expand_pdf_patterns", return_value=[pdf]):
            await app.push_screen(SelectFilesScreen())
            await pilot.pause()
            await pilot.click("#next")
            for _ in range(4):
                await pilot.pause()

    async def test_010_empty_password_is_offered(self):
        """A PDF with an empty user password: dialog says so and Enter unlocks it."""
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await self._select_file(app, pilot, self.enc_empty)

            self.assertIsInstance(
                app.screen, EncryptedPdfModal, "encrypted PDF must open the unlock dialog"
            )
            texts = " ".join(str(s.renderable) for s in app.screen.query(Static))
            self.assertIn("empty password", texts)
            self.assertIn("not", texts.lower())  # warning about the unprotected output

            # The pre-filled empty password is accepted straight away.
            await pilot.press("enter")
            for _ in range(4):
                await pilot.pause()

            self.assertIsInstance(app.screen, SelectModeScreen, "unlocking must continue the wizard")
            self.assertIn(self.enc_empty, app.wizard.decrypted)
            copy = app.wizard.decrypted[self.enc_empty]
            self.assertTrue(copy.is_file())
            self.assertFalse(core.is_encrypted_pdf(copy))
            # The wizard signs the copy but names the output after the original.
            self.assertEqual(app.wizard.source_for(self.enc_empty), copy)
            self.assertEqual(
                core.output_path_for(self.enc_empty).name, "enc_empty_signed.pdf"
            )

    async def test_020_wrong_password_keeps_dialog_open(self):
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await self._select_file(app, pilot, self.enc_pw)
            self.assertIsInstance(app.screen, EncryptedPdfModal)

            app.screen.query_one("#pdf_pw", Input).value = "nope"
            await pilot.click("#unlock")
            for _ in range(3):
                await pilot.pause()

            self.assertIsInstance(app.screen, EncryptedPdfModal, "wrong password must not proceed")
            status = str(app.screen.query_one("#status", Static).renderable)
            self.assertIn("Wrong password", status)
            self.assertEqual(app.screen.query_one("#pdf_pw", Input).value, "")

            # Retrying with the correct password works.
            app.screen.query_one("#pdf_pw", Input).value = "s3cret"
            await pilot.click("#unlock")
            for _ in range(4):
                await pilot.pause()
            self.assertIsInstance(app.screen, SelectModeScreen)
            self.assertIn(self.enc_pw, app.wizard.decrypted)

    async def test_030_cancel_aborts_signing(self):
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await self._select_file(app, pilot, self.enc_pw)
            self.assertIsInstance(app.screen, EncryptedPdfModal)

            await pilot.click("#cancel")
            for _ in range(4):
                await pilot.pause()

            self.assertIsInstance(app.screen, SelectFilesScreen, "cancel must stay in step 1")
            self.assertEqual(app.wizard.decrypted, {})
            status = str(app.screen.query_one("#status", Static).renderable)
            self.assertIn("password-protected", status)

    async def test_040_plain_pdf_skips_dialog(self):
        """Unencrypted files must go straight to step 2 (no extra prompt)."""
        app = SignPdfUiApp()
        plain = paths.fixture_path("demo-form-with-sign-fields.pdf")
        async with app.run_test(size=(120, 40)) as pilot:
            await self._select_file(app, pilot, plain)
            self.assertIsInstance(app.screen, SelectModeScreen)
            self.assertEqual(app.wizard.decrypted, {})

    async def test_050_temporary_copy_is_deleted(self):
        """Leaving the wizard must remove the decrypted plaintext copy."""
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await self._select_file(app, pilot, self.enc_empty)
            await pilot.press("enter")
            for _ in range(4):
                await pilot.pause()
            copy = app.wizard.decrypted[self.enc_empty]
            self.assertTrue(copy.is_file())
        # app.run_test() exits -> on_unmount cleans up
        self.assertFalse(copy.exists(), "temporary decrypted copy leaked")
        self.assertFalse(copy.parent.exists(), "temporary directory leaked")

    async def test_070_cli_start_with_encrypted_file(self):
        """`signpdf-ui enc.pdf` skips step 1 — the unlock dialog must still appear."""
        app = SignPdfUiApp(initial_files=[self.enc_empty])
        async with app.run_test(size=(120, 40)) as pilot:
            for _ in range(4):
                await pilot.pause()

            self.assertIsInstance(
                app.screen,
                EncryptedPdfModal,
                "starting with an encrypted file on the command line must ask for the password",
            )

            await pilot.press("enter")
            for _ in range(4):
                await pilot.pause()

            self.assertIsInstance(app.screen, SelectModeScreen)
            self.assertIn(self.enc_empty, app.wizard.decrypted)
            # Going back must land on step 1, not on a half-initialized screen.
            await pilot.press("alt+left")
            for _ in range(3):
                await pilot.pause()
            self.assertIsInstance(app.screen, SelectFilesScreen)

    async def test_080_cli_start_cancel_stays_in_step_1(self):
        """Cancelling the unlock dialog must not push step 2."""
        app = SignPdfUiApp(initial_files=[self.enc_pw])
        async with app.run_test(size=(120, 40)) as pilot:
            for _ in range(4):
                await pilot.pause()
            self.assertIsInstance(app.screen, EncryptedPdfModal)

            await pilot.click("#cancel")
            for _ in range(4):
                await pilot.pause()

            self.assertIsInstance(app.screen, SelectFilesScreen)
            self.assertEqual(app.wizard.decrypted, {})

    async def test_060_field_list_uses_decrypted_copy(self):
        """PickFieldScreen must list the fields of the unlocked copy, not fail."""
        app = SignPdfUiApp()
        async with app.run_test(size=(120, 40)) as pilot:
            await self._select_file(app, pilot, self.enc_empty)
            await pilot.press("enter")
            for _ in range(4):
                await pilot.pause()

            await app.push_screen(PickFieldScreen())
            for _ in range(3):
                await pilot.pause()
            names = [
                str(item.query_one(Label).renderable)
                for item in app.query_one("#fields", ListView).children
            ]
            self.assertIn("Person3", names, f"expected fields from the unlocked copy, got {names}")


if __name__ == "__main__":
    unittest.main()
