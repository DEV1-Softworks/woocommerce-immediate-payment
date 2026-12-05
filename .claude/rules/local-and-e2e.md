# Local store and browser tests

- `docs/local-development.md` describes the local stack, simulated payments, the browser
  tests and real mode. Keep it in step with `docker/`, `e2e/` and the Makefile.
- Never run anything automated against the real Pey. `docker/smoke.sh` skips its payment
  checks, `docker/connect-store.sh` refuses and the browser tests abort in global setup
  unless the local backend is in fake mode. A new script or test that connects a store,
  creates a charge or pays one needs the same guard.
- Switch modes only with `make real-mode` / `make fake-mode` (`docker/pey-mode.sh`): it
  refuses while a charge is open and disconnects the store before going live, so a made-up
  API key is never sent to Pey. Never write a Pey credential to `docker/.env` or a script.
- `e2e/` is a Playwright project (TypeScript, Chromium, one worker). Versions are pinned
  exactly in `package.json` and installed with `npm ci`. `make lint-e2e` runs `tsc`.
- Browser tests go through the real pages: the block checkout, the payment page, wp-admin.
  A payment is made only through `support/pey.ts` (`/_fake-pey/payments`); never mark an
  order or a charge paid from a test, and never call the backend's store API from one.
- Test code reaches WordPress with `php()` / `wp()` and the backend's CLIs with `backend()`
  in `support/stack.ts`: `docker compose exec` into running containers, code on stdin.
  Use them to read state and to prepare what no page can (an onboarding code), not to do
  what the test is about.
- Select by the plugin's own ids, classes and `name` attributes, or by texts read from the
  page's `data-config`. The store runs in `es_MX`: never match a translated string.
- Tests sign in as `e2e-admin`, which global setup creates with a random password and
  teardown deletes. Never use or change the store's own administrator.
- A test that waits minutes is tagged `@slow` in its title and runs only with
  `make e2e SLOW=1`. CI runs those too.
- Every shell script under `docker/`, `infra/demo_store/` and `infra/rehearsal/` is listed
  in `lint-docker` (shellcheck).
- `docker/wordpress/` (the bootstrap script, `php.ini`, the mu-plugin) is also what the demo
  store in AWS installs itself with. A change there changes both stores: run
  `make rehearse-demo-store` as well as `make up`.
