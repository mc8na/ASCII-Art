---
name: project-build-test
description: Build and test ASCII-Art using its native converter, Python suite, and local-app workflow
---

# ASCII-Art build and test

## Setup

Use an existing virtual environment when available. Do not install dependencies
automatically in a routine build/test request. If dependencies are missing,
first identify the package and whether its manifest already declares it:

```sh
python3 -m pip install -r requirements.txt
python3 -m pip install -r requirements-test.txt
```

Build the native converter before integration tests:

```sh
gcc -std=c11 -Wall -Wextra -Wpedantic -O2 -o ppm-ascii ppm.c \
   $(pkg-config --cflags --libs libpng libjpeg libwebpdemux libwebp libexif lcms2 libheif libtiff-4)
```

Use pkg-config flags when available so non-system prefixes such as MacPorts
`/opt/local` supply both headers (including `jpeglib.h`) and libraries. If
pkg-config metadata is unavailable, use the platform's include and linker paths
with `-lpng -ljpeg -lwebpdemux -lwebp -lexif -llcms2 -lheif`. Do not install native
packages automatically; report the missing package and give the user the
appropriate package-manager command.

When build or test experience reveals a repeatable workflow gap, suggest a
specific improvement to this skill or `AGENTS.md`, explaining its benefit. Wait
for the user's approval before changing agent guidance.

## Verification

1. Run the smallest relevant tests first.
2. Use `.venv/bin/python -m unittest tests.test_local_app` when the project
   virtual environment exists and has its dependencies; otherwise use
   `python3 -m unittest tests.test_local_app`.
3. Run `python3 -B -m unittest discover -s tests -v` only when the task warrants
   the complete suite or as the final verification for a broad change.
4. Run the smallest relevant CLI tests before escalating to the full suite.
5. For source-thumbnail changes, add or run a PPM `--thumbnail` smoke test and
   the nearby HEIC thumbnail test when HEIC support is available.
6. Start `./launch_app.sh --no-browser` only after verifying `ppm-ascii`.
7. Use `curl` with a loopback URL to verify a page response; do not report browser
   interactions that were not manually exercised.

Report passed/skipped test counts and explain missing native packages or
platform-only limitations.
