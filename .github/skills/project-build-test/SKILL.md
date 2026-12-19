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
  -lpng -ljpeg -lwebpdemux -lwebp -lexif -llcms2
```

## Verification

1. Run the smallest relevant tests first.
2. Use `python3 -m unittest tests.test_local_app` for local-app changes.
3. Run `python3 -B -m unittest discover -s tests -v` only when the task warrants
   the complete suite or as the final verification for a broad change.
4. Run the smallest relevant CLI tests before escalating to the full suite.
5. Start `./launch_app.sh --no-browser` only after verifying `ppm-ascii`.
6. Use `curl` with a loopback URL to verify a page response; do not report browser
   interactions that were not manually exercised.

Report passed/skipped test counts and explain missing native packages or
platform-only limitations.
