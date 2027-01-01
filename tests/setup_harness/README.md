# Setup harness

Does setup still work on a computer that is not the developer's?

```bash
make setup-harness
```

Needs PostgreSQL (`brew install postgresql@17`). Each scenario gets a temporary
HOME, the real cloud server, a simulated Seestar and a node agent run from this
checkout. Python processes can only reach this computer, so a run cannot find a
real telescope or touch production.

| Layer | Where | Covers |
|---|---|---|
| Damaged files (`test_*.py`) | any Mac, CI | config, credentials, sign-in, Claude config |
| Real installer (`installed_check.py`) | CI only | clean install and reinstall of the `.pkg` |

## The pass rule

After the damage, setup either reaches "ready" or tells the person what is
wrong, and running the installer again repairs it. Claude's config is not ours
to overwrite when it cannot be parsed; there it only has to be explained.

## Known failures

Listed in `KNOWN` in `test_damaged_files.py` as strict expected failures. Fixing
one makes its test fail until the entry is removed.

## Not covered

- `install()` imitates `build/macos/postinstall.sh`; only the CI installer job
  runs the real script.
- "Ready" includes completing the setup page again. It does not prove a member
  would know to reopen it.
- Gatekeeper, macOS permission prompts, the setup window and Claude Desktop.
- `--doctor` and assistant detection read `/Applications` and running processes,
  so their wording can differ between computers.
