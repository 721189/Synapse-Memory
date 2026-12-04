# Contributing to Synapse Memory

Contributions are welcome. By contributing, you agree that your contribution
will be made available under the repository's [Apache License 2.0](LICENSE).

## Start here

New to the project? You need Python 3.10 or newer, Node.js 20.19 or newer, and
`make`.

1. Fork [Synapse Memory](https://github.com/721189/Synapse-Memory/fork) on GitHub.
2. Clone your fork and enter the repository:

```bash
git clone https://github.com/YOUR_GITHUB_USERNAME/Synapse-Memory.git
cd Synapse-Memory
```

If you already have write access to the upstream repository, you can clone
`https://github.com/721189/Synapse-Memory.git` instead.

On systems where `python` is available:

```bash
make install
make test-fast
```

On Debian/Ubuntu systems where Python is exposed as `python3` instead:

```bash
PY=python3 make install
make test-fast
```

`make install` creates `.venv` and installs the Python and Node dependencies.
`make test-fast` runs the focused security and contract regression tests without
a database. Before opening a pull request, run the full checks when practical:

```bash
make check
make build
```

`make check` runs linting, type checks, and the Python test suite. `make build`
builds the dashboard and bundled gateway. Run `make test` to run the Python
test suite on its own. See `make help` for the other available tasks.

## Find a task

- Check [open issues](https://github.com/721189/Synapse-Memory/issues) before
  starting work, so you can avoid duplicating an existing effort.
- For a bug or developer-experience suggestion, use the repository's issue
  templates and include the smallest reproducible example you can.
- For a larger feature or behavior change, open an issue first to agree on the
  scope before investing in implementation.
- Keep pull requests focused. Add or update tests for behavior changes and
  update the relevant documentation when changing an API, configuration, or
  user-facing behavior.

## Developer Certificate of Origin

Every contribution must include a Developer Certificate of Origin (DCO)
sign-off. Add a `Signed-off-by` trailer to each commit:

```bash
git commit -s -m "fix: describe the change"
```

The sign-off certifies that you have the right to submit the contribution
under the [DCO](DCO). Do not sign off on code, documentation, assets, or other
material that you did not author or are not authorized to contribute.

We do not require a separate Contributor License Agreement at this time.
Contributions are accepted under Apache License 2.0; no contribution grants
the project owner a separate right to relicense your work under proprietary
terms.

## Pull Request Process

1. Explain the problem, implementation, compatibility impact, and test results.
2. Link related issues and include relevant screenshots or logs with secrets
   and personal data removed.
3. Ensure all commits carry the required DCO sign-off.
4. Ensure required CI checks pass.
5. Disclose any new dependencies, copied material, generated assets, or
   licensing restrictions in the pull request description.

## Third-Party Material

Do not copy code, documentation, model weights, datasets, fonts, icons, or
other assets into the repository unless their license permits the intended
use and redistribution. Preserve required notices and record new third-party
materials in the licensing inventory. Linking to a dependency does not
relicense that dependency.

## Code of Conduct

Be respectful and professional in all project interactions.
