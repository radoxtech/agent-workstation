# Contributing

1. Open an issue first for anything larger than a fix.
2. Change one part per pull request where possible, and run its tests. The commands are in
   [AGENTS.md](AGENTS.md#check-your-work).
3. A change to what a proxy allows needs a test for the allowed case **and** for the refused one.
4. New options are off, or empty, by default. A missing list means "none".
5. After changing dependencies, update both lock files in the app's directory:

   ```bash
   uv lock
   uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.12 -o requirements.lock
   ```

CI runs only light checks: the tests, the linters and a secret scan. Before a release, and after a change that they
cannot judge, also run on your own computer:

- the tests on the newest Python, on macOS as well as Linux: `uv run --python 3.14 pytest`
- the playbook on a clean Ubuntu virtual machine, twice: the second run must report `changed=0`
- the agent's containers, with one task that reads a page and writes a file

Never put a real token, key, chat id, host name or private address in code, tests or docs.
Use obvious placeholders such as `acme`, `example-org` and `100.64.0.10`. CI scans for secrets.
