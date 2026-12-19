# Agent instructions

## Project priorities

- Preserve the existing `ascii_pdf.py` CLI and argument behavior.
- Use `ascii_conversion.py` and `ascii_pdf.py` as the conversion source of truth.
- When work is explicitly approved as a sequence of phases, implement one phase
  at a time and stop at its checkpoint. Otherwise, continue across closely
  related implementation and verification work.
- Keep changes surgical. Do not silently install dependencies or use administrator
  access. Install or restore dependencies only after a manifest change or a
  verified missing-dependency failure, and report the reason.
- Use argument arrays for subprocesses. Never construct a shell command from
  user-controlled filenames or settings.

## Agent guidance improvement

- During work, look for concrete, reusable ways to improve agent instructions,
  skills, prompts, or project workflows for efficiency and sound coding decisions.
- Bring worthwhile suggestions to the user with the observed issue and expected
  benefit. Do not edit agent-customization files without the user's approval.
- Keep suggestions evidence-based and selective; do not elevate one-off details
  into permanent guidance.

## Native build

On POSIX systems, build `ppm-ascii` with pkg-config flags when available. This
discovers headers and libraries under package-manager prefixes such as MacPorts
`/opt/local`:

```sh
gcc -std=c11 -Wall -Wextra -Wpedantic -O2 -o ppm-ascii ppm.c \
  $(pkg-config --cflags --libs libpng libjpeg libwebpdemux libwebp libexif lcms2)
```

If pkg-config metadata is unavailable, use the platform's documented include
and linker paths with `-lpng -ljpeg -lwebpdemux -lwebp -lexif -llcms2`.
Do not install native packages automatically; report missing headers such as
`jpeglib.h` and give the user the package-manager-specific install command.

Do not commit the compiled `ppm-ascii` binary or virtual environments.

## Testing

- Run the smallest relevant tests first.
- Run the existing suite `python3 -B -m unittest discover -s tests -v` for broad
  changes or final verification when warranted.
- For local-app changes, run:
  `python3 -m unittest tests.test_local_app`
- Prefer `.venv/bin/python -m unittest tests.test_local_app` when the repository
  virtual environment exists and contains the declared Python dependencies.
- Report test counts, failures, skips, and platform limitations.
- Real conversion tests should prefer `tests/test_local_app.py` and preserve the
  temporary text-grid/profile cleanup requirements.

## Local app

- Bind only to loopback and preserve session-token, Host, and Origin checks.
- Keep uploads, fonts, generated PDFs, text grids, and profiles within private
  session storage. Publish only final PDFs.
- Recheck filename collisions immediately before publication.
- Process conversion jobs sequentially and clean subprocess temporary files on
  success, failure, and cancellation.

## Documentation and platform checks

Update `README` for setup, launch, and behavior changes. Distinguish verification
performed in the Codespace/Linux environment from macOS-only or manual browser
verification that still requires a human.
