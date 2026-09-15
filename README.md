[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

# signpdf-ui

An interactive terminal UI (TUI) that wraps [pyhanko](https://github.com/MatthiasValvekens/pyHanko) so you can sign PDFs on Linux without memorizing flags.

Advantages over Okular (which can also sign PDFs):

- Easier setup (e.g. no Thunderbird needed)
- Better customization of visual representation (text and watermark image)

## Install

```bash
pip install signpdf-ui
```

After installing, run the one-time setup once:

```bash
signpdf-ui --init
```

This copies the bundled configuration templates (`signpdf-ui.yml`, `pyhanko.yml`, `watermark.png`) into your user config directory — typically `~/.config/signpdf-ui/` on Linux. Use `--init --force` to overwrite existing files.


## Getting started
Run

```bash
signpdf-ui --demo
```

to copy bundled demo PDFs to `/tmp/pdfsign-ui-demo-<timestamp>/` and print usage instructions.
You can play around with those files and the bundled p12-certificate (password: `KXzolC-test-pw-s9Ckp7oZ`) — created for this demonstration purpose only.


## Customization

To make signpdf-ui actually useful you have to customize it:

- 1. `signpdf-ui` → button "Edit config for user interface" → insert the path for your p12 certificate at `default_cert: ...`.
- 2. `signpdf-ui` → button "Edit config for backend (pyhanko)" → adapt the stamp text to your needs.
- 3. (optional) Adapt the png watermark image at `$HOME/.config/signpdf-ui/watermark.png` or set a different one. This has great impact on the visual appearance of your signature.

Test your setup with the demo PDF-files.


## Usage

### Interactive UI

Three ways to launch the wizard:

| Command | When to use |
| --- | --- |
| `signpdf-ui` | Files are in the working directory — pick them inside the wizard. |
| `signpdf-ui FILE.pdf` | You already know the file — opens directly at step 2 (mode selection). |
| `signpdf-ui "docs/*.pdf"` | Multiple files matching a glob — opens at step 2 with all matches pre-loaded. |

When started with a file or pattern, press **Alt+←** at any point to go back to step 1 (file path pre-filled).


![screenshot: signpdf-ui main menu](docs/img/screenshot1.png)


Main menu entries:

- **Sign PDF(s)** — four-step wizard: file/pattern → mode (existing signature field or custom area) → field/rect → certificate → confirm & sign. The confirmation screen shows the exact `pyhanko sign addsig ...` command(s) inline, with a **Copy to clipboard** button.
- **Edit config for user interface** / **Edit config for backend (pyhanko)** — opens the respective YAML file in `$VISUAL` / `$EDITOR` (or `xdg-open`).
- **Send feedback** — opens a dialog to send a short message (and optional e-mail address) to the developer.
- **Quit (Ctrl+q)** — exits (also available from any screen).

### Defining the signature area visually with Okular

When you choose **"Place the signature in a custom area"**, the UI automatically extracts any existing rectangle annotations from the file and lists them together with their page number. The first one is preselected: its page and coordinates are taken over into the field spec and it is marked with `(selected)` — pick another one from the list to change that.

By default the selected rectangle is deleted before signing (checkbox **Delete this rect before signing**), so it does not show up in the signed output. The deletion happens in a temporary copy; the original file is never modified. When signing several files, the rectangle is removed from every file that contains an identical one (same page and coordinates); the others are signed unchanged.

If no rectangle is present (or you want a new one):

1. Click **"Open copy in Okular to draw rect"**.
   A temporary copy of the PDF opens in Okular — the original file is never touched.
2. In Okular, select the **Rectangle annotation tool** (1. Activate annotation toolbar from *Tools* menu or press (F6); 2. Select Rectangle (hidden inside the Arrow-dropdown) or press Alt + 0).
3. Draw a rectangle over the desired signature area, **save** with **Ctrl+S**, then **close Okular**.
   The UI reads the temp file automatically and imports the new rectangle.
4. The page number is detected automatically; adjust the field name if needed, then proceed.

> **Note:** Save with **Ctrl+S** in Okular (not the sidecar `.okular` format). Draw exactly one rectangle — the UI will complain otherwise.

### Password-protected (encrypted) PDFs

pyhanko refuses to touch encrypted PDFs and aborts with
`Failed to read PDF file: No key available to decrypt, please authenticate first.`
This also affects files that open in any viewer without asking, because they use an
**empty** user password — a common artifact of document workflows in public administration.

![screenshot: unlock dialog for a password-protected PDF](docs/img/screenshot-encrypted-pdf.png)

signpdf-ui detects this right after file selection and offers to unlock the file:

- If the empty password works, the dialog says so and a single **Unlock** press is enough.
- Otherwise you can type the password (with retries) or cancel the signing.
- The file is then decrypted into a temporary copy (owner-readable only) that is
  removed when you leave the wizard. The original file is never modified.
- The **signed output has no password protection** — the UI points this out on the
  confirmation and result screens.

The equivalent manual workaround is `qpdf --password='' --decrypt in.pdf out.pdf`.

### Non-interactive CLI

For (batch) signing without the UI, use `pyhanko sign addsig` directly — the confirmation screen in the UI shows the exact invocation, which you can copy to the clipboard as a starting point.

## Configuration

`signpdf-ui.yml` lives next to `pyhanko.yml` in the user config dir. Keys:

| Key | Purpose |
| --- | --- |
| `default_cert` | Path to a `.p12` file used as the default in the cert picker. |
| `pyhanko_config` | Path to the pyhanko style YAML. Relative paths resolve against the directory of `signpdf-ui.yml`. |
| `style_name` | Stamp style name (must exist in `pyhanko.yml`). |
| `editor` | Optional editor command override for the "Edit config" buttons. |

The bundled `pyhanko.yml` defines a single stamp style `my-signature` with a watermark background. To change name, layout, watermark, etc., edit `pyhanko.yml` directly (see pyhanko's [stamp documentation](https://pyhanko.readthedocs.io/)).

## Development

```bash
pip install -e .
python -m pytest
```

Test layout:

- `tests/test_core.py` — unit tests for command building and the two parsers (field-list parser, rect extractor). These are the things most likely to break under future pyhanko or PDF format changes, so they get explicit coverage.
- `tests/test_e2e.py` — invokes the real `pyhanko sign addsig` against the bundled demo PDFs and the test certificate. Skipped if `pyhanko` is not on `PATH`.
- `tests/test_tui.py` — headless Textual pilot tests for visual layout and wizard navigation (uses `IsolatedAsyncioTestCase` + Textual's `run_test`).
- `tests/fixtures/` — demo PDFs + a self-signed test certificate (password `KXzolC-test-pw-s9Ckp7oZ`, not used anywhere else).
