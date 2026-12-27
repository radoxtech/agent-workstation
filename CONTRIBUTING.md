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

Never put a real token, key, chat id, host name or private address in code, tests or docs.
Use obvious placeholders such as `acme`, `example-org` and `100.64.0.10`. CI scans for secrets.
