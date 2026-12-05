# Documentation

- `README.md` (quick start, index), `HANDOVER.md` (for whoever takes the project over) and
  `docs/`. A change to behaviour updates the page that describes it in the same pull
  request. A new page under `docs/` is linked from both `README.md` and `HANDOVER.md`.
- One page per subject, linked from the others, not repeated in them:
  `architecture.md` (how the parts fit), `operations-runbook.md` (what an operator does),
  `security.md` (what is protected and where the proof is), `deployment.md`,
  `known-gaps.md`, and one page for each part of the API and the plugin.
- Write only what the code does. Check a claim against the code or a test before writing
  it, name the test when it is the proof, and say plainly what was not tried: a procedure
  nobody ran is marked as such.
- A new alarm, log message an operator should act on, stack output, operator command or
  secret goes into `operations-runbook.md`. A new item family or function goes into the
  tables of `architecture.md`.
- `TODO(pey-docs)` in code is followed by `(known gap <n>)`, and the table at the end of
  `docs/known-gaps.md` lists the file. A new assumption about Pey's API is a new numbered
  entry there.
- A new runtime dependency of the backend, or a third-party file in the plugin, is added
  to `HANDOVER.md` with its license. "State at handover" there is kept true: update it
  when something is deployed or paid for the first time.
- `backend/tests/test_documentation.py` checks the links and anchors between pages, the
  markers against `known-gaps.md`, and the Lambda packages against `HANDOVER.md`.
- Commands in the docs must work as written. No real secret, account id or store address
  in an example.
