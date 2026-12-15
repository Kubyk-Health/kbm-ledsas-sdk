<!-- Thanks for contributing! Please fill this in and keep the checklist. -->

## Summary

<!-- What does this PR change, and why? Link any related issue: "Closes #123". -->

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Documentation
- [ ] Refactor / internal
- [ ] Other:

## Checklist

- [ ] Tests added/updated and `pytest` passes locally
- [ ] The checks in CONTRIBUTING.md "Pull request checks" pass locally (`ruff check .`, `black --check .`, the strict `mypy` check of the public modules, the typed consumer, the documented calls, `pytest -m "not integration" -W error`, the example tests, the integration tests with none skipped, the reproducible build, the secret scans)
- [ ] For a user-facing change: an entry in `CHANGELOG.md` under `## [Unreleased]`
- [ ] All commits are **signed off** for the DCO (`git commit -s`)
- [ ] I am not introducing any secrets, credentials, or private/internal references
