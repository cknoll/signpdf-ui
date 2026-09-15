"""
End-to-end tests: actually invoke `pyhanko sign` against the bundled demo
files and verify a signed output is produced.

Skipped if pyhanko is not on PATH so the test suite stays runnable in minimal
environments.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Input, Label, ListView, Static

from signpdf_ui import core, paths
from signpdf_ui.tui import (
    ConfirmScreen,
    EncryptedPdfModal,
    PasswordModal,
    PickCertScreen,
    PickFieldScreen,
    SelectModeScreen,
    SignPdfUiApp,
    SignResultScreen,
)

from .helpers import make_encrypted_pdf


FIXTURES = Path(__file__).parent / "fixtures"
TEST_CERT = FIXTURES / "test_identity.p12"
# The known password for the bundled test certificate (committed in the repo
# alongside this self-signed cert; not used anywhere else).
TEST_CERT_PASSWORD = "KXzolC-test-pw-s9Ckp7oZ"

_IN_CI = os.getenv("CI") == "true"


def _have_pyhanko() -> bool:
    return shutil.which("pyhanko") is not None


def _pyhanko_available_or_fail():
    if _have_pyhanko():
        return True
    if _IN_CI:
        raise AssertionError("pyhanko not on PATH — required in CI")
    return False


class _SignE2EMixin:
    """setUp/tearDown plus a signing helper shared by the e2e test cases."""

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        # Set up a config dir that mimics what `--init` would produce.
        self._config_dir = self._tmp / "config"
        result = core.init_config(target_dir=self._config_dir)
        # sanity check that templates were installed
        self.assertEqual(set(p.name for p in result.written), set(paths.TEMPLATE_FILENAMES))
        self._cfg = core.load_ui_config(self._config_dir / "signpdf-ui.yml")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _run_sign(self, input_pdf: Path, field: str) -> Path:
        """Copy input_pdf into the temp dir, sign it there and return the output path."""
        work_input = self._tmp / input_pdf.name
        if work_input != input_pdf:
            shutil.copy2(input_pdf, work_input)
        return self._sign_in_place(work_input, field)

    def _sign_in_place(self, work_input: Path, field: str) -> Path:
        out = core.output_path_for(work_input)
        cmd = core.build_sign_command(
            input_file=work_input.resolve(),
            output_file=out.resolve(),
            field=field,
            cert_path=TEST_CERT.resolve(),
            pyhanko_config=self._cfg.pyhanko_config,
            style_name=self._cfg.style_name,
        )
        # pyhanko reads the passphrase from stdin when not on a TTY.
        proc = core.run_sign_command(
            cmd,
            pyhanko_config=self._cfg.pyhanko_config,
            stdin=TEST_CERT_PASSWORD + "\n",
            capture_output=True,
            start_new_session=True,
        )
        if proc.returncode != 0:
            self.fail(
                f"pyhanko failed (exit {proc.returncode}).\n"
                f"cmd: {cmd}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return out


@unittest.skipUnless(_pyhanko_available_or_fail(), "pyhanko not on PATH")
class TestSignE2E(_SignE2EMixin, unittest.TestCase):
    """Drives the same code path the TUI uses, end to end."""

    def test_010_sign_existing_field(self):
        out = self._run_sign(
            FIXTURES / "demo-form-with-sign-fields.pdf",
            field="Person3",
        )
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size, 0)

    def test_020_sign_by_geometry(self):
        out = self._run_sign(
            FIXTURES / "demo-form-raw.pdf",
            field="1/189,578,356,615/X1",
        )
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size, 0)

    def test_025_sign_by_geometry_with_rect_removed(self):
        src = FIXTURES / "demo-form-raw-with-rects.pdf"
        rect = core.find_rect_annotations(src)[1]
        copy = core.make_stripped_copy(src, rect)
        try:
            out = self._sign_in_place(copy, field=rect.field_spec())
            remaining = core.find_rect_annotations(out)
            self.assertEqual(len(remaining), 2)
            self.assertNotIn(rect, remaining)
            self.assertIn("X1", core.list_fields(out))
        finally:
            core.cleanup_temp_copy(copy)

    def test_030_wrong_password_not_file_not_found(self):
        """Wrong password must yield a password error, not 'file does not exist'.

        Reproduces the bug where the TUI passed relative paths to
        build_sign_command; when run_sign_command switched cwd to the config
        directory, pyhanko could not find the PDF and reported a misleading
        'INFILE does not exist' error instead of a password error.
        """
        input_pdf = FIXTURES / "demo-form-with-sign-fields.pdf"
        work_input = self._tmp / input_pdf.name
        shutil.copy2(input_pdf, work_input)
        out = core.output_path_for(work_input)

        # Simulate the TUI: build the command with relative paths while cwd
        # is self._tmp, then run it (which switches cwd to the config dir).
        old_cwd = Path.cwd()
        try:
            os.chdir(self._tmp)
            cmd = core.build_sign_command(
                input_file=Path(work_input.name),   # relative path
                output_file=Path(out.name),          # relative path
                field="Person3",
                cert_path=TEST_CERT,
                pyhanko_config=self._cfg.pyhanko_config,
                style_name=self._cfg.style_name,
            )
        finally:
            os.chdir(old_cwd)

        proc = core.run_sign_command(
            cmd,
            pyhanko_config=self._cfg.pyhanko_config,
            stdin="wrong-password\n",
            capture_output=True,
            start_new_session=True,
        )
        self.assertNotEqual(proc.returncode, 0, "expected non-zero exit for wrong password")
        combined = proc.stdout + proc.stderr
        self.assertNotIn(
            "does not exist",
            combined,
            f"'file not found' error suggests paths are not absolute.\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}",
        )
        self.assertTrue(
            core.is_wrong_password_error(proc.stderr),
            f"expected a password error.\nstdout: {proc.stdout}\nstderr: {proc.stderr}",
        )


@unittest.skipUnless(_pyhanko_available_or_fail(), "pyhanko not on PATH")
class TestEncryptedPdfE2E(_SignE2EMixin, unittest.TestCase):
    """Password-protected inputs must be signable via a temporary decrypted copy.

    Reproduces the report: pyhanko aborts with "No key available to decrypt,
    please authenticate first" on PDFs that many viewers open without asking
    (empty user password). The manual workaround was `qpdf --password='' --decrypt`.
    """

    def test_010_pyhanko_fails_on_encrypted_input(self):
        enc = make_encrypted_pdf(
            FIXTURES / "demo-form-with-sign-fields.pdf", self._tmp / "enc.pdf", user_password=""
        )
        proc = subprocess.run(
            ["pyhanko", "sign", "list", str(enc)], capture_output=True, text=True
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(
            core.is_encryption_error(proc.stderr),
            f"encryption error not recognized in: {proc.stderr!r}",
        )

    def test_020_sign_after_decrypting_empty_password(self):
        enc = make_encrypted_pdf(
            FIXTURES / "demo-form-with-sign-fields.pdf", self._tmp / "enc.pdf", user_password=""
        )
        self.assertTrue(core.is_encrypted_pdf(enc))
        self.assertTrue(core.check_pdf_password(enc, ""))

        copy = core.make_decrypted_copy(enc, "")
        try:
            # Signature fields are readable again ...
            self.assertIn("Person3", core.list_fields(copy))
            # ... and signing the copy works.
            out = self._sign_in_place(copy, field="Person3")
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 0)
            self.assertFalse(
                core.is_encrypted_pdf(out), "signed output is no longer password-protected"
            )
        finally:
            core.cleanup_temp_copy(copy)
        self.assertFalse(copy.exists(), "the temporary decrypted copy must be deleted")

    def test_030_sign_after_decrypting_real_password(self):
        enc = make_encrypted_pdf(
            FIXTURES / "demo-form-with-sign-fields.pdf", self._tmp / "enc.pdf", user_password="s3cret"
        )
        self.assertFalse(core.check_pdf_password(enc, ""))
        self.assertTrue(core.check_pdf_password(enc, "s3cret"))
        copy = core.make_decrypted_copy(enc, "s3cret")
        try:
            out = self._sign_in_place(copy, field="Person1")
            self.assertTrue(out.is_file())
        finally:
            core.cleanup_temp_copy(copy)


@unittest.skipUnless(_pyhanko_available_or_fail(), "pyhanko not on PATH")
class TestEncryptedPdfWizardE2E(unittest.IsolatedAsyncioTestCase):
    """Drive the whole wizard in the TUI: encrypted input -> unlock -> signed file.

    The other e2e cases call core directly; this one clicks through every
    screen, so it also covers the wiring between them (source_for, output
    naming, the warning texts and the cleanup on leaving the wizard).
    """

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        self._config_dir = self._tmp / "config"
        core.init_config(target_dir=self._config_dir)
        self._cfg = core.load_ui_config(self._config_dir / "signpdf-ui.yml")
        self._enc = make_encrypted_pdf(
            FIXTURES / "demo-form-with-sign-fields.pdf",
            self._tmp / "protected.pdf",
            user_password="",
        )

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    async def _settle(self, pilot, n: int = 4):
        for _ in range(n):
            await pilot.pause()

    async def test_010_sign_encrypted_pdf_through_the_wizard(self):
        app = SignPdfUiApp(initial_files=[self._enc])
        with patch("signpdf_ui.tui._load_config_or_none", return_value=self._cfg):
            async with app.run_test(size=(120, 40)) as pilot:
                await self._settle(pilot)

                # Step 1.5 — unlock dialog (empty password is pre-filled)
                self.assertIsInstance(app.screen, EncryptedPdfModal)
                await pilot.press("enter")
                await self._settle(pilot)

                # Step 2 — signing mode
                self.assertIsInstance(app.screen, SelectModeScreen)
                await pilot.click("#mode_field")
                await self._settle(pilot)

                # Step 3 — field list, read from the decrypted copy
                self.assertIsInstance(app.screen, PickFieldScreen)
                names = [
                    str(item.query_one(Label).renderable)
                    for item in app.query_one("#fields", ListView).children
                ]
                self.assertIn("Person1", names, f"no fields listed, got {names}")
                await pilot.click("#use")
                await self._settle(pilot)

                # Step 4 — certificate
                self.assertIsInstance(app.screen, PickCertScreen)
                app.screen.query_one("#cert", Input).value = str(TEST_CERT)
                await pilot.click("#next")
                await self._settle(pilot)

                # Confirm — must warn about the lost password protection and
                # must sign the decrypted copy while naming the output after
                # the original file.
                self.assertIsInstance(app.screen, ConfirmScreen)
                confirm_text = " ".join(str(s.renderable) for s in app.screen.query(Static))
                self.assertIn("password-protected", confirm_text)
                cmd = app.screen._cmds[0]
                self.assertEqual(cmd[-3], str(app.wizard.decrypted[self._enc].resolve()))
                self.assertEqual(cmd[-2], str((self._tmp / "protected_signed.pdf").resolve()))

                await pilot.click("#sign")
                await self._settle(pilot)

                # Certificate password prompt -> actually runs pyhanko
                self.assertIsInstance(app.screen, PasswordModal)
                app.screen.query_one("#pw", Input).value = TEST_CERT_PASSWORD
                await pilot.click("#submit")
                await self._settle(pilot, 8)

                self.assertIsInstance(
                    app.screen, SignResultScreen, f"expected the result screen, got {app.screen}"
                )
                returncodes = [rc for _, _, rc, _ in app.screen._results]
                stderrs = [err for _, _, _, err in app.screen._results]
                self.assertEqual(returncodes, [0], f"signing failed: {stderrs}")

                out = self._tmp / "protected_signed.pdf"
                self.assertTrue(out.is_file(), "signed output missing")
                self.assertFalse(core.is_encrypted_pdf(out))
                result_text = " ".join(str(s.renderable) for s in app.screen.query(Static))
                self.assertIn("Reminder", result_text, "missing hint about the unprotected output")

                # The original stays untouched and encrypted.
                self.assertTrue(core.is_encrypted_pdf(self._enc))

                copy = app.wizard.decrypted[self._enc]
                await pilot.click("#done")
                await self._settle(pilot)
                self.assertEqual(app.wizard.decrypted, {})
                self.assertFalse(copy.exists(), "temporary decrypted copy leaked")


@unittest.skipUnless(_pyhanko_available_or_fail(), "pyhanko not on PATH")
class TestListFieldsE2E(unittest.TestCase):
    def test_010_lists_prepared_fields(self):
        fields = core.list_fields(FIXTURES / "demo-form-with-sign-fields.pdf")
        # The README documents these three field names.
        for expected in ("Person1", "Person2", "Person3"):
            self.assertIn(
                expected,
                fields,
                f"expected {expected!r} in field list, got {fields!r}",
            )


if __name__ == "__main__":
    unittest.main()
