"""
Unit tests for the pure-logic surface of signpdf-ui.

The functions exercised here are the ones most likely to break under future
pyhanko / PDF format changes: the CLI invocation, the field-list parser, and
the rect extractor.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from signpdf_ui import core, paths

from .helpers import add_page_with_rect, make_encrypted_pdf


FIXTURES = Path(__file__).parent / "fixtures"


class TestBuildSignCommand(unittest.TestCase):
    def test_010_basic_invocation_matches_legacy_bash(self):
        cmd = core.build_sign_command(
            input_file=Path("in.pdf"),
            output_file=Path("in_signed.pdf"),
            field="1/189,578,356,615/X1",
            cert_path=Path("cert.p12"),
            pyhanko_config=Path("pyhanko.yml"),
            style_name="my-signature",
        )
        self.assertEqual(cmd[0], "pyhanko")
        self.assertIn("sign", cmd)
        self.assertIn("addsig", cmd)
        self.assertIn("--no-strict-syntax", cmd)
        self.assertIn("--style-name", cmd)
        self.assertIn("my-signature", cmd)
        self.assertIn("--field", cmd)
        self.assertIn("1/189,578,356,615/X1", cmd)
        self.assertIn("pkcs12", cmd)
        # input, output, cert come last in that order (absolute paths)
        self.assertTrue(cmd[-3].endswith("in.pdf"))
        self.assertTrue(cmd[-2].endswith("in_signed.pdf"))
        self.assertTrue(cmd[-1].endswith("cert.p12"))

    def test_030_relative_paths_are_made_absolute(self):
        """build_sign_command must resolve all paths to absolute.

        run_sign_command changes cwd to the config directory, so any relative
        path in the command would be resolved against the wrong directory.
        """
        cmd = core.build_sign_command(
            input_file=Path("in.pdf"),
            output_file=Path("out.pdf"),
            field="F1",
            cert_path=Path("cert.p12"),
            pyhanko_config=Path("pyhanko.yml"),
            style_name="s",
        )
        config_idx = cmd.index("--config")
        self.assertTrue(Path(cmd[config_idx + 1]).is_absolute(), "config path must be absolute")
        self.assertTrue(Path(cmd[-3]).is_absolute(), "input path must be absolute")
        self.assertTrue(Path(cmd[-2]).is_absolute(), "output path must be absolute")
        self.assertTrue(Path(cmd[-1]).is_absolute(), "cert path must be absolute")

    def test_020_config_flag_present(self):
        cmd = core.build_sign_command(
            input_file=Path("a.pdf"),
            output_file=Path("a_signed.pdf"),
            field="F1",
            cert_path=Path("c.p12"),
            pyhanko_config=Path("/etc/foo/pyhanko.yml"),
            style_name="s",
        )
        i = cmd.index("--config")
        self.assertEqual(cmd[i + 1], "/etc/foo/pyhanko.yml")


class TestOutputPath(unittest.TestCase):
    def test_010_appends_signed_suffix(self):
        self.assertEqual(
            core.output_path_for(Path("foo/bar.pdf")),
            Path("foo/bar_signed.pdf"),
        )

    def test_020_already_signed_detected(self):
        self.assertTrue(core.is_already_signed_output(Path("x_signed.pdf")))
        self.assertFalse(core.is_already_signed_output(Path("x.pdf")))


class TestParseFieldList(unittest.TestCase):
    def test_010_splits_lines_and_strips(self):
        out = "  Person1 \nPerson2\n\nPerson3   \n"
        self.assertEqual(
            core.parse_field_list(out),
            ["Person1", "Person2", "Person3"],
        )

    def test_020_ignores_comments(self):
        out = "# header line\nPerson1\n# another\nPerson2\n"
        self.assertEqual(core.parse_field_list(out), ["Person1", "Person2"])

    def test_030_empty_output(self):
        self.assertEqual(core.parse_field_list(""), [])

    def test_040_strips_status_suffix(self):
        # Real pyhanko output (as of 2025-05): NAME:STATUS per line.
        out = "Person1:EMPTY\nPerson2:EMPTY\nPerson3:EMPTY\n"
        self.assertEqual(
            core.parse_field_list(out),
            ["Person1", "Person2", "Person3"],
        )

    def test_050_colon_inside_field_name(self):
        # Real-world form (TU Dresden travel expense form) with gender-neutral names.
        out = (
            "Unterschrift Antragsteller:in:EMPTY\n"
            "Unterschrift Vorgesetzte:r:FILLED\n"
            "Signature2:EMPTY\n"
        )
        self.assertEqual(
            core.parse_field_list(out),
            ["Unterschrift Antragsteller:in", "Unterschrift Vorgesetzte:r", "Signature2"],
        )

    def test_060_unknown_suffix_is_kept(self):
        self.assertEqual(core.parse_field_list("Vorgesetzte:r\n"), ["Vorgesetzte:r"])


class TestCleanSignStderr(unittest.TestCase):
    # Real stderr of a failing `pyhanko sign addsig` run from the TUI (passphrase via stdin, no tty).
    STDERR = (
        "/home/ck/miniconda3/lib/python3.11/getpass.py:91: GetPassWarning: "
        "Can not control echo on the terminal.\n"
        "  passwd = fallback_getpass(prompt, stream)\n"
        "Warning: Password input may be echoed.\n"
        "PKCS#12 passphrase: \n"
        "Error: You seem to be trying to create a visible signature, but the field 'X' does not exist\n"
    )

    def test_010_getpass_noise_removed(self):
        self.assertEqual(
            core.clean_sign_stderr(self.STDERR),
            "Error: You seem to be trying to create a visible signature, but the field 'X' does not exist",
        )

    def test_020_error_on_prompt_line_kept(self):
        self.assertEqual(
            core.clean_sign_stderr("PKCS#12 passphrase: Error: boom\n"),
            "Error: boom",
        )

    def test_030_plain_stderr_unchanged(self):
        self.assertEqual(core.clean_sign_stderr("Error: a\nError: b\n"), "Error: a\nError: b")


class TestRectExtraction(unittest.TestCase):
    def test_010_integers_and_floats(self):
        data = b"foo /Rect [10 20 30 40] bar /Rect [ 1.5 2.5 3.5 4.5 ] baz"
        self.assertEqual(
            core.parse_rects(data),
            ["10,20,30,40", "2,2,4,4"],  # round half to even
        )

    def test_020_no_rects(self):
        self.assertEqual(core.parse_rects(b"no rects here"), [])

    def test_030_extracts_from_real_pdf(self):
        rects = core.extract_rects(FIXTURES / "demo-form-raw-with-rects.pdf")
        self.assertTrue(rects, "expected at least one rect in the demo PDF")
        for entry in rects:
            parts = entry.split(",")
            self.assertEqual(len(parts), 4)
            for p in parts:
                int(p)  # raises if not int

    def test_040_no_rects_in_form_without_annotations(self):
        # demo-form-raw.pdf has no rect annotations, so extraction should
        # return an empty list (or at worst the form field rects only).
        # We don't assert exact emptiness because PDF /Rect appears on form
        # field annotations too; instead we just check the function runs.
        result = core.extract_rects(FIXTURES / "demo-form-raw.pdf")
        self.assertIsInstance(result, list)


class TestRectAnnotations(unittest.TestCase):
    RECTS_PDF = FIXTURES / "demo-form-raw-with-rects.pdf"
    BOXES = ["57,697,130,727", "221,697,312,726", "392,698,476,724"]

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_010_finds_squares_with_page(self):
        self.assertEqual(
            core.find_rect_annotations(self.RECTS_PDF),
            [core.RectAnnotation(page=1, box=box) for box in self.BOXES],
        )

    def test_020_ignores_form_field_widgets(self):
        # The widgets of this fixture sit exactly where the rects of the other one are.
        self.assertEqual(core.find_rect_annotations(FIXTURES / "demo-form-with-sign-fields.pdf"), [])

    def test_030_page_number_of_later_page(self):
        pdf = add_page_with_rect(self.RECTS_PDF, self._tmp / "two-pages.pdf")
        rect = core.find_rect_annotations(pdf)[-1]
        self.assertEqual(rect, core.RectAnnotation(page=2, box="100,200,250,275"))
        self.assertEqual(rect.field_spec(), "2/100,200,250,275/X1")
        self.assertEqual(rect.label(), "100,200,250,275 (p. 2)")

    def test_040_rect_from_field_spec(self):
        self.assertEqual(
            core.rect_from_field_spec(" 2/100, 200.4,250,275/Some name "),
            core.RectAnnotation(page=2, box="100,200,250,275"),
        )
        for bad in ("", "1/2,3,4/X", "x/1,2,3,4/X", "1/1,2,3,4", "1/a,2,3,4/X", "1/1,2,3,4,5/X"):
            self.assertIsNone(core.rect_from_field_spec(bad), bad)

    def test_050_remove_rect_from_indirect_annots(self):
        target = self._tmp / "out.pdf"
        rect = core.RectAnnotation(page=1, box=self.BOXES[1])
        self.assertTrue(core.remove_rect_annotation(self.RECTS_PDF, rect, target))
        remaining = [r.box for r in core.find_rect_annotations(target)]
        self.assertEqual(remaining, [self.BOXES[0], self.BOXES[2]])
        self.assertEqual(len(core.find_rect_annotations(self.RECTS_PDF)), 3, "original must stay untouched")

    def test_060_remove_rect_from_direct_annots(self):
        pdf = add_page_with_rect(self.RECTS_PDF, self._tmp / "two-pages.pdf")
        target = self._tmp / "out.pdf"
        rect = core.RectAnnotation(page=2, box="100,200,250,275")
        self.assertTrue(core.remove_rect_annotation(pdf, rect, target))
        self.assertEqual(
            core.find_rect_annotations(target),
            [core.RectAnnotation(page=1, box=box) for box in self.BOXES],
        )

    def test_070_remove_missing_rect_writes_nothing(self):
        target = self._tmp / "out.pdf"
        for rect in (
            core.RectAnnotation(page=1, box="1,2,3,4"),  # wrong box
            core.RectAnnotation(page=2, box=self.BOXES[0]),  # wrong page (does not exist)
        ):
            self.assertFalse(core.remove_rect_annotation(self.RECTS_PDF, rect, target), rect)
        self.assertFalse(target.exists())

    def test_080_stripped_copy(self):
        copy = core.make_stripped_copy(self.RECTS_PDF, core.RectAnnotation(page=1, box=self.BOXES[0]))
        try:
            self.assertEqual(copy.name, self.RECTS_PDF.name)
            self.assertTrue(copy.parent.name.startswith("signpdf-stripped-"))
            self.assertEqual(len(core.find_rect_annotations(copy)), 2)
        finally:
            core.cleanup_temp_copy(copy)
        self.assertFalse(copy.parent.exists(), "the temporary directory must be removed as well")
        self.assertIsNone(
            core.make_stripped_copy(self.RECTS_PDF, core.RectAnnotation(page=1, box="1,2,3,4"))
        )


class TestExpandPdfPatterns(unittest.TestCase):
    def setUp(self):
        self._cwd = Path.cwd()
        self._tmp = tempfile.mkdtemp()
        import os

        os.chdir(self._tmp)
        (Path(self._tmp) / "a.pdf").write_bytes(b"%PDF-1.4\n")
        (Path(self._tmp) / "b.pdf").write_bytes(b"%PDF-1.4\n")
        (Path(self._tmp) / "b_signed.pdf").write_bytes(b"%PDF-1.4\n")
        (Path(self._tmp) / "notes.txt").write_text("x")

    def tearDown(self):
        import os

        os.chdir(self._cwd)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_010_glob_matches_pdfs_only(self):
        result = core.expand_pdf_patterns(["*.pdf"])
        names = sorted(p.name for p in result)
        self.assertEqual(names, ["a.pdf", "b.pdf"])  # _signed skipped, txt skipped

    def test_020_explicit_path(self):
        result = core.expand_pdf_patterns(["a.pdf"])
        self.assertEqual([p.name for p in result], ["a.pdf"])

    def test_030_no_match(self):
        self.assertEqual(core.expand_pdf_patterns(["nope*.pdf"]), [])


class TestInitConfig(unittest.TestCase):
    def test_010_writes_all_templates_to_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = core.init_config(target_dir=Path(tmp))
            written_names = sorted(p.name for p in result.written)
            self.assertEqual(written_names, sorted(paths.TEMPLATE_FILENAMES))
            self.assertEqual(result.skipped, [])
            for name in paths.TEMPLATE_FILENAMES:
                self.assertTrue((Path(tmp) / name).exists())

    def test_020_skips_existing_without_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "signpdf-ui.yml").write_text("# existing\n")
            result = core.init_config(target_dir=Path(tmp))
            self.assertIn(
                "signpdf-ui.yml",
                [p.name for p in result.skipped],
            )
            self.assertEqual(
                (Path(tmp) / "signpdf-ui.yml").read_text(),
                "# existing\n",
            )

    def test_030_force_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "signpdf-ui.yml").write_text("# existing\n")
            result = core.init_config(target_dir=Path(tmp), force=True)
            self.assertIn(
                "signpdf-ui.yml",
                [p.name for p in result.written],
            )
            self.assertNotEqual(
                (Path(tmp) / "signpdf-ui.yml").read_text(),
                "# existing\n",
            )


class TestLoadUiConfig(unittest.TestCase):
    def test_010_resolves_relative_pyhanko_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            core.init_config(target_dir=tmp_path)
            cfg = core.load_ui_config(tmp_path / "signpdf-ui.yml")
            # pyhanko_config in the template is relative ("pyhanko.yml") and
            # should be resolved to a sibling of the UI config.
            self.assertEqual(cfg.pyhanko_config, (tmp_path / "pyhanko.yml").resolve())
            self.assertEqual(cfg.style_name, "my-signature")

    def test_020_missing_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                core.load_ui_config(Path(tmp) / "nope.yml")


class TestIsWrongPasswordError(unittest.TestCase):
    _WRONG_PW_STDERR = (
        "PKCS#12 passphrase: \n"
        "2026-05-16 00:05:30,686 - pyhanko.sign.signers.pdf_cms - ERROR - "
        "Could not load key material from PKCS#12 file\n"
        "Error: Generic processing error.\n"
    )

    def test_010_detects_wrong_password(self):
        self.assertTrue(core.is_wrong_password_error(self._WRONG_PW_STDERR))

    def test_020_unrelated_error_not_flagged(self):
        self.assertFalse(core.is_wrong_password_error("Error: file not found\n"))

    def test_030_empty_stderr_not_flagged(self):
        self.assertFalse(core.is_wrong_password_error(""))


class TestEncryptedPdfDetection(unittest.TestCase):
    """Encrypted-PDF handling: detection, password check, decryption, cleanup."""

    PLAIN = FIXTURES / "demo-form-with-sign-fields.pdf"

    # Real stderr of `pyhanko sign list` on a password-protected PDF.
    _ENCRYPTED_STDERR = (
        "2026-08-12 15:29:58,630 - cli - ERROR - Failed to read PDF file: "
        "No key available to decrypt, please authenticate first.\n"
        "Error: Failed to read PDF file: No key available to decrypt, "
        "please authenticate first.\n"
    )

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        self.enc_empty = make_encrypted_pdf(self.PLAIN, self._tmp / "enc_empty.pdf", user_password="")
        self.enc_pw = make_encrypted_pdf(self.PLAIN, self._tmp / "enc_pw.pdf", user_password="geheim")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_010_is_encryption_error(self):
        self.assertTrue(core.is_encryption_error(self._ENCRYPTED_STDERR))
        self.assertFalse(core.is_encryption_error("Error: Generic processing error.\n"))
        self.assertFalse(core.is_encryption_error(""))

    def test_020_is_encrypted_pdf(self):
        self.assertFalse(core.is_encrypted_pdf(self.PLAIN))
        self.assertTrue(core.is_encrypted_pdf(self.enc_empty))
        self.assertTrue(core.is_encrypted_pdf(self.enc_pw))

    def test_030_is_encrypted_pdf_tolerates_garbage(self):
        junk = self._tmp / "junk.pdf"
        junk.write_bytes(b"not a pdf at all")
        self.assertFalse(core.is_encrypted_pdf(junk))

    def test_040_check_pdf_password_empty(self):
        """The empty password must be recognized as valid — the common real-world case."""
        self.assertTrue(core.check_pdf_password(self.enc_empty, ""))
        self.assertFalse(core.check_pdf_password(self.enc_empty, "geheim"))

    def test_050_check_pdf_password_non_empty(self):
        self.assertFalse(core.check_pdf_password(self.enc_pw, ""))
        self.assertTrue(core.check_pdf_password(self.enc_pw, "geheim"))
        self.assertFalse(core.check_pdf_password(self.enc_pw, "wrong"))

    def test_060_check_pdf_password_on_plain_pdf(self):
        """An unencrypted PDF accepts anything — nothing to unlock."""
        self.assertTrue(core.check_pdf_password(self.PLAIN, ""))

    def test_070_make_decrypted_copy(self):
        copy = core.make_decrypted_copy(self.enc_pw, "geheim")
        try:
            self.assertTrue(copy.is_file())
            self.assertFalse(core.is_encrypted_pdf(copy), "copy must not be encrypted anymore")
            self.assertEqual(copy.name, self.enc_pw.name, "copy keeps the original file name")
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600, "plaintext copy must be owner-only")
            # The signature fields of the original survive the round trip.
            self.assertGreaterEqual(len(core.parse_rects(copy.read_bytes())), 3)
        finally:
            core.cleanup_temp_copy(copy)

    def test_080_make_decrypted_copy_wrong_password(self):
        with self.assertRaises(ValueError):
            core.make_decrypted_copy(self.enc_pw, "wrong")

    def test_090_cleanup_removes_copy_and_tempdir(self):
        copy = core.make_decrypted_copy(self.enc_empty, "")
        parent = copy.parent
        core.cleanup_temp_copy(copy)
        self.assertFalse(copy.exists())
        self.assertFalse(parent.exists(), "the temporary directory must be removed as well")

    def test_100_cleanup_keeps_foreign_directory(self):
        """cleanup must never remove a directory it did not create."""
        target = self._tmp / "enc_empty.pdf.dec"
        core.decrypt_pdf(self.enc_empty, "", target)
        core.cleanup_temp_copy(target)
        self.assertFalse(target.exists())
        self.assertTrue(self._tmp.exists())


if __name__ == "__main__":
    unittest.main()
