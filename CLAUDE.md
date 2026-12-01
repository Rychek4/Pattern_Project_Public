# Working on Pattern

Notes for anyone changing this code, including an AI coding assistant opened
in this folder. Pattern is a hobby project shared as-is; if something is
broken, fixing it in your own fork is the intended route.

## Start here

- `README.md` explains what Pattern is and how the pieces fit.
- `docs/KNOWN_ISSUES.md` lists what is unfinished, untested or surprising.
  Check it before assuming a problem is new.
- `docs/INSTALL.md` covers installing and the `pattern` command.
- `docs/reference/` has a document per subsystem. Read the code as the
  authority; where a document and the code disagree, the code is right.

## Running the tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The suite makes no network or model calls and takes about a minute. It
should pass before and after any change. `tests/web/` holds browser checks
for the web page; `tests/web/README.md` says how to run them. CI
(`.github/workflows/ci.yml`) runs the tests and a real install, start,
log in and stop on Linux and Windows.

## Where things live

| Folder | What it holds |
|---|---|
| `main.py`, `config.py` | Entry point; every setting and its default |
| `engine/` | The turn pipeline, memory topology, experimental retrieval layers |
| `prompt_builder/` | The sources that assemble each prompt |
| `memory/` | Conversation storage, extraction, recall |
| `agency/` | Tools, pulses, reminders, watches, newspaper, the Desk |
| `llm/` | Model clients and routing |
| `interface/` | Web server, web client, terminal interface |
| `core/` | Database, users, logging, health ledger |
| `installer/` | The setup wizard and the `pattern` command |
| `deploy/` | Server install script, nginx site, system service |

## Rules that keep it working

- **Names are settings.** The AI's name and the user's name come from
  `config.AI_NAME` and `config.USER_NAME`. Never hardcode either. Stored keys
  are role-based: the AI is `ai`, a person is `human`.
- **Changing the database needs an upgrade step.** The schema is in
  `core/database.py` at `SCHEMA_VERSION`. If you add or change a table or
  column, raise the version and add a step to `_apply_migrations`, or
  existing installs will stop opening.
- **It must run on Windows and Linux.** Open text files with an explicit
  `encoding="utf-8"`. Do not rely on POSIX permission bits, `fork`, signals
  other than Ctrl+C, or `os.kill(pid, 0)` as a liveness probe (on Windows
  that sends Ctrl+C).
- **Model names are documented or the build fails.**
  `tests/test_model_registry.py` checks that every model ID and model setting
  appears in `docs/reference/MODEL_CALL_REGISTRY.md`.
- **Libraries are pinned** in `requirements.txt`. To update one, raise the
  pin, run the tests and start the app once.
- **Prompts keep their instructions.** Much of the behaviour lives in prompt
  text under `prompt_builder/`, `memory/extractor.py` and
  `agency/system_pulse.py`. Change wording there deliberately.
- **Examples use invented people.** Alex and Jordan are the example users
  and Nova the example AI, in tests and docs. Keep real names, places and
  conversations out of the repository.

## Licence

GNU AGPL v3 (`LICENSE`). If you share a changed version, or run one for other
people over a network, share your changes under the same licence.
