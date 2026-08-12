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
