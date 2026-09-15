"""Shared test helpers."""

from pathlib import Path


def make_encrypted_pdf(
    src: Path,
    target: Path,
    *,
    user_password: str = "",
    owner_password: str = "owner-secret",
) -> Path:
    """Write an encrypted copy of `src` to `target`.

    Uses the pyhanko API so no external tool is required in CI. The equivalent
    command line (qpdf >= 11) would be::

        qpdf --encrypt --user-password=<user> --owner-password=<owner> --bits=256 \\
             -- src.pdf target.pdf

    A *user_password* of "" produces exactly the kind of file this project
    stumbled over: openable in any viewer, yet rejected by pyhanko.
    """

    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.pdf_utils.writer import copy_into_new_writer

    with src.open("rb") as fh:
        writer = copy_into_new_writer(PdfFileReader(fh, strict=False))
        writer.encrypt(owner_pass=owner_password, user_pass=user_password)
        with target.open("wb") as out:
            writer.write(out)
    return target


def add_page_with_rect(src: Path, target: Path, rect=(100, 200, 250, 275)) -> Path:
    """Write `src` plus an extra last page carrying one /Square annotation to `target`.

    The new page keeps its /Annots array *direct* (the bundled fixture uses an
    indirect one), so both layouts are covered.
    """

    from pyhanko.pdf_utils import generic
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.pdf_utils.writer import copy_into_new_writer

    name = generic.NameObject
    with src.open("rb") as fh:
        writer = copy_into_new_writer(PdfFileReader(fh, strict=False))
        square = writer.add_object(
            generic.DictionaryObject(
                {
                    name("/Type"): name("/Annot"),
                    name("/Subtype"): name("/Square"),
                    name("/Rect"): generic.ArrayObject(generic.NumberObject(c) for c in rect),
                }
            )
        )
        page = generic.DictionaryObject(
            {
                name("/Type"): name("/Page"),
                name("/MediaBox"): generic.ArrayObject(generic.NumberObject(c) for c in (0, 0, 595, 842)),
                name("/Resources"): generic.DictionaryObject(),
                name("/Annots"): generic.ArrayObject([square]),
            }
        )
        writer.insert_page(page)
        with target.open("wb") as out:
            writer.write(out)
    return target
