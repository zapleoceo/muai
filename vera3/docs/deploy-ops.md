# Deploy & ops

Automatic background checks start after a successful deployment receipt.
The dispatch targets the current master, which may already include a later merge.
Skip it when the same master SHA already has a pending or running full run, or
when a completed successful run has a green `test` job. If lookup fails,
run the checks. Each release still requires its own deployment evidence. If master
moves between the two calls, the run skips planning; the next deployment starts another.
A running full run is never cancelled: releases come every 10-15 minutes, so none would
finish. The newest one waits and covers every merge before it. The run takes up to three
server and four Chromium machines, about 25 minutes of work; one of each at a time took
about 35 minutes for the server part and over an hour with Chromium.

## Auto-deploy

Push to `master` → `.github/workflows/deploy.yml` ("Deploy vera3 to Hetzner")
runs the release pipeline. The static gates of the `docs` job precede the backend
and Chromium tests. Pull requests check affected Docker images. The `images`
job builds the production images and publishes them to ghcr.io; the VPS only
downloads them and verifies the running stack. Markdown-only
edits under `vera3/docs/` skip this workflow on pushes and pull requests.

1. **`docs` job** — any file changed under `vera3/services/` or
   `vera3/shared/` must be matched by a change under `vera3/docs/`; new MCP
   tools, environment variables and tables must also be named there.
   Opt-out per commit: literal `docs-not-needed`.
2. **Static gates**, in the same `docs` job (a separate job waited for a runner once more):
   strict static analysis on the diff and a short monitor check.
   - **Secret scan** on added lines (bot tokens, `sk-…`, AWS keys, private
     keys, `ghp_…`).
   - **Ruff** with extended ruleset `E,F,W,I,B,UP,SIM,C4,RET` — no
     warnings tolerated (`SIM` = simplify, `C4` = comprehensions,
     `RET` = unreachable-after-return).
   - **Vulture** dead-code detector on the files this push touched
     (`--min-confidence 80`) — surfaces unused funcs, classes, vars
     that ruff's `F401`/`F841` miss.
   - Behavioral docs are still required by the docs gate, including new public
     MCP tools, environment settings and tables. No mandatory enumeration of
     ordinary Python function/class names; the old name-sync script is optional
     diagnostics, not a CI or preflight gate.
   - **Monitor smoke** runs all `test_monitor*.py` with only pytest when the
     monitor, its tests or CI configuration change. It covers OOM reports,
     sustained alerts and recovery. A failure blocks both test matrices.
   - **`collect` jobs** run `pytest --collect-only` beside the test groups, once with the packages of
     `test-shard` and once with those of `console-e2e` (`ci_install.sh e2e-packages`, no Chromium). An import
     error or a missing package shows there in a couple of minutes. The groups do not wait for it
     (that saves over a minute), and `test` of a full run stays red without it. Neither job
     needs a database. `collect` and `test-shard` set test values of `TOKEN_SECRET` and `INTERNAL_SECRET` for every folder.
3. **`test-shard` jobs** — pytest split into six parallel jobs (live
   `pgvector/pgvector:pg16` service each, `RUN_INTEGRATION_TESTS=1`).
   `PYTEST_SHARD=k/n` keeps one shard's files (`tests/conftest.py`, layout in
   `tests/ci_shard.py`: a whole file goes to one shard, greedy by measured file
   time from `tests/ci_shard_timings.json`; a file missing there is estimated
   at 0.05 s per unit test and 0.4 s per Postgres test). Without the variable a local `pytest tests/` runs
   everything. Inside a job pytest-xdist runs one process per runner core
   (`-n auto --dist loadfile`); `use_worker_database` in `tests/ci_worker_db.py`
   gives each process its own Postgres database (`worker_database_url`). It
   connects only with `PYTEST_WORKER_DATABASES=1` and the `vera` / `vera_test`
   database on localhost, and refuses anything else before connecting. Coverage
   uses `sys.monitoring` (`COVERAGE_CORE=sysmon`). A test that hangs for 4 minutes ends the run:
   the log names the test and shows its stack. If pytest itself does not end,
   it is stopped after 30 minutes with the stacks of all processes, before the 35 minute limit. GitHub Free runs 20 jobs at
   once across all runs: one full run takes up to 14 for tests, so two at once queue.
3b. **`test` job** — combines the shards' coverage data and feeds it to:
   - **per-package coverage floors** (`scripts/check_coverage.py`);
   - **Diff-cover** (`scripts/ci_gate_diffcover.sh`) — new/changed lines must
     be covered: ≥75% over `vera_shared`, `gateway`, `media_worker`,
     `brain_search`, `mcp`, `mcp-hub`, `dispatcher`; ≥60% over `dashboard`,
     `bot-telegram`, `brain-triage`, `ingestor-gmail`, `ingestor-slack`,
     `ingestor-telegram`. Postgres-only lines count (all shards run Postgres);
     lines run only by `console-e2e` browser tests do not. Caught: "added a
     function without a test";
   - informational (`continue-on-error`): whole-tree `ruff`.
3a. **`typecheck` job** — informational `mypy shared/vera_shared`
   (`continue-on-error`, not in `deploy`'s `needs`).
3c. **`console-e2e` jobs** — browser tests in Chromium, eight shards the same way,
   one process each: under xdist a shard once ran past its 20 minute limit
   (23.12.2026). The job takes every `tests/unit/test_*.py` that mentions the
   `chromium` fixture, whatever the file is called.
   A full run is the background run after a merge or a manual recovery. In a pull request only the
   affected ones run, and only if
   `ci_browser_scope.py` finds console assets, UI entry points/contracts, or browser
   tests in the exact diff. `is_interface` declares the production path rules and
   `needs_browser` also checks actual Chromium fixture references in changed tests
   in both revisions. A mention in a fixture string does not trigger the browser suite.
   `BACKEND_SYMBOLS` names the reviewed function bodies. In `agent_registry.py` these
   are `prepare_payload`, `_runtime` and `_replace_first`; the single literal `OPERATIONS`
   table is specific to that module. In `absent_responsible.py`, `_successor` and
   `_clear_wait_pin` stay backend only while the watchdog has no consumer outside the
   scheduled chain. Changes to their imports, constants, signatures, decorators,
   classes or top-level names still run Chromium. Mixed PM modules such as
   `console/office_pm.py` keep the regular interface checks.
   Before PR gates, each job fetches master and the PR head independently.
   The head must still match the event; downstream jobs also require the base
   pinned by docs. A moved head stops the run. A moved master does not: every job keeps the base of the first one.
   If GitHub's merge ref has older parents, CI builds a deterministic merge
   from the fetched parents and runs the normal gates on that checkout.
   Conflicts stop before tests. Receipts record the actual checkout; this
   preparation alone does not enable ready reuse or mark skipped jobs as tested.
   Updates of a draft pull request run `docs` and up to 24 affected unit
   test files. Interface changes also run one Chromium job: quick selection
   includes all explicitly changed browser tests and existing mapped screen tests,
   retaining exact named cases when the multi-screen file itself is unchanged.
   The mapping also covers the affected agent refresh, access touch and Inbox
   regressions seen in full CI. Existing ranked related guards (including static
   build/cache checks) are retained; a mapped case replaces a heuristic whole-file
   selection for its screen. Mixed mapped/unmapped changes also use the old
   two-file budget (reduced by explicitly changed browser files) for the unmapped
   paths. A console smoke test runs when no tests are selected. A missing mapped file falls back to that heuristic;
   a missing named case runs its existing file. A green quick run on the merged head allows the release. The browser
   gate uses `release_browser_plan`: explicitly mapped screens run all of their
   selected tests (not the quick ranking's two-file cap). Known groups cover Kanban, Virtual Office, Office map, Broker, Finance, Agents/access/policy, Projects, Journal, Wiki and People; multi-screen fixtures use the relevant named cases. Unknown or mixed
   runtime changes retain full Chromium when needed; manual recovery retains the
   full gate. The run still records
   `tested-tree-*` and `qa-checkout-*` artifacts for Office. The deploy does not read them.
   `browser-nightly.yml` is scheduled once a day for 18:23 UTC (01:23 local UTC+7), away from the top-of-hour load.
   GitHub started nothing in the slots of 28 and 29 December 2026 and gives no reason; check for a run with
   `event=schedule` after a change of the time. The cron line is changed by a commit of a GitHub account with write access.
   It runs all five of its own Chromium shards on master, independently of release and without deploying.
   The browser scope includes Dashboard files, shared modules that Dashboard
   imports, Chromium tests and their CI configuration. The import check excludes
   the worker-only prompt_review.py consumer while it is reached only through the
   scheduled prompt_nightly callback in dashboard.background. An additional
   consumer of either module or a direct change to a Dashboard file still counts.
   Selector-only changes use the scope unit tests. If browser scope cannot be determined, the
   full Chromium suite runs. If a draft cannot select
   affected tests, it reports a failure even if Chromium passed.
4. **`image-plan` and `build` jobs** — in every non-static pull request run, the exact
   diff selects Docker images for an early build check (`push: false`).
   The build does not wait for the tests. Every branch builds every affected image,
   including source-only and smoke.py changes. A failed Dockerfile step makes
   the PR workflow fail before release; images are not published. Per-service
   GitHub Actions caches keep unchanged dependency layers reusable.
   Dashboard changes also test the Dispatcher image, which copies Dashboard
   sources. Shared Python source and files outside services do not select images on a pull request:
   they are only copied into images and tests cover them, while fifteen builds took most of the runners.
   Shared dependency files (`pyproject.toml`, constraints) still select every Python image. A service Dockerfile
   change selects that service and its known dependants. Unknown inputs and an
   unavailable comparison base check all known images. Docs, tests, and CI or
   deploy scripts skip image builds.
   On `master` the **`images` job** publishes the release images next to `docs`, see
   [Образы выпуска](#образы-выпуска). The release still verifies every running service.
5. **`deploy` job** — only for a push (or manual run) on `master`;
   `needs: [docs, images, test-shard, test, console-e2e]`. The tests may be
   skipped only when `ci_reuse_tests.py` found a green check of the merged pull request, see
   [Release batch](#release-batch). SSH to the server
   with a restricted key wired in `/root/.ssh/authorized_keys` to
   `command="/usr/local/bin/vera3-deploy"`. The client sends the tested
   `GITHUB_SHA`, and the job requires the exact `deployed-sha:` after health checks.
   If the release fails, `deploy.sh` returns the previous images. The step `Name the change to revert`
   then writes to the run what production runs now and the exact `git revert -m 1 <SHA>`.
   Migrations are never rolled back.
6. **`notify` job** — if ANY job above failed or was cancelled on a
   non-PR run, DMs the owner via the bot (`TELEGRAM_BOT_TOKEN_VERA`,
   `OWNER_TELEGRAM_ID`) in plain Russian: what failed, which version works, who fixes it, the link.
   The names of the failed jobs and the revert command stay in the run summary. The Office incident
   card carries the same command
   ([office-mail-intake.md](office-mail-intake.md)).

### What gates a release, and where the full suite runs

Decision of the owner, 29.12.2026. A pull request gets the quick check only: the tests affected by the
changed files, the tests on Postgres (`tests/integration`, `tests/pg`: all of them when server Python or
a migration changed, otherwise the changed ones), and the affected screens in Chromium.
Changed server code also takes the unit tests up to three imports away (at most 150 files) and the
shared guards of `affected_tests.py`.
Chromium is installed without `--with-deps`: the runner image already has its libraries, and apt only
added fonts for Chinese, Japanese and Thai text from a mirror that could take four minutes.
More than 60 selected files run on two machines, split by file (`test` and `test-part-2`).
The background run takes at most 3 server and 4 Chromium machines at a time (the account has 20 for all
repositories), so it lasts about twice as long and leaves room for pull request checks.

A change of one console screen takes that screen's test files. The screen comes from the explicit table
of `ci_browser_scope.py`, or else from `js/apps.js` and the import graph (`ci_screen_tests.py`): the files
that address its sections as `#section`. They run on one machine per 6 files, six at most. Code shared by
every screen (the shell, shared styles, `kit.js`, removed lines of `api.js`), an asset nothing can place or a
selection over 48 files takes the whole set in the eight groups. Added lines of `api.js` follow the screen
changed with them. A test that opens a screen only by clicking is not selected; the full run on master
after the merge is what catches it. A green
quick check on the head is what `ci_reuse_tests.py` asks for before it deploys a merge. Marking a pull
request ready or naming its branch `release/*` no longer starts the full suite.

After the production workflow completes and releases the `deploy-production` group, `start-full-tests.yml` receives its completion event. It accepts only a successful push from this repository's `master` and verifies the successful restricted deployment job for that event's exact run, attempt, and SHA. It then starts `deploy.yml` with `background=true` and `affected_browser_only=true`. Waiting for a runner to dispatch full checks does not delay the next deployment. The full run covers all
server groups on `master` and includes Chromium when the selected revision affects the interface.
It compares against the last verified full Chromium ancestor, covering all merges since that run.
If there is no usable evidence, it runs Chromium.
The full Chromium suite also runs nightly, and a manually started background run keeps the full suite by default.
The background workflow cannot deploy. Manual runs without a receipt use their own queue.
If several deployments schedule automatic checks for the same master SHA, the dispatcher reuses a successful `test` result or lets a pending run finish. A cancelled or failed run does not suppress the checks.
`sqlite_db` creates the tables once per process and hands every test a copy of that file:
creating them for each test took most of the time of the database tests. A red one reaches the owner through `notify`.
Affected images are built on every non-static PR, including source and smoke.py changes.
The release builds them again in the `images` job, and the deploy returns the previous ones if it fails.
Migrations are never rolled back.

### Changes without tests

Decision of the owner, 29.12.2026. A pull request that touches only documentation or the
settings listed in `ci_static_scope.py` runs the `docs` and `quality` gates, without pytest, Chromium and image
builds. One other file in the diff brings the affected tests back; scripts, migrations and dependency lists
are not settings. A changed test is not one either: it runs in its own pull request (#1376 was merged without
running the only file it changed). An empty or unreadable diff waives nothing. Full server runs cover the server tests.
The nightly Chromium workflow covers the entire browser suite.

Edits of `vera3/docs/**/*.md` alone still start nothing at all. Starting CI for them would also deploy and
run the full suite after every merge of a page.

What other repositories do after the same decision: `AIbroker` has a quick check and a background full run
(`full-tests.yml`). `sniffer` and `veranda_my` still wait for the full run of the pull request and have no
background one.

### Balancing the full test suite

The six server jobs and eight Chromium jobs keep separate file costs. The
controller aggregates setup, call and teardown times from successful tests
into `CI_TIMING_REPORT`. Reports contain relative test file names and seconds
only. The workflow retains `timings-server-*` and `timings-browser-*` for seven
days. A failed upload of these optional measurements does not fail tests.

The `docs` job uses `ci_timing_history.py` to
calculate a median per file from up to three distinct successful PR heads in
this repository. It checks the last 100 successful PR runs of this workflow,
ignoring reruns, incomplete shard sets and duplicates within a profile. On a
cold start or API timeout it falls back to committed timings and test counts.
The fallback is decided once for the whole matrix. A partial rerun must read
the same immutable `ci-shard-plan` via `CI_TIMING_PLAN`. If download fails,
retry the failed job. If the plan has expired, start a fresh full run. Never
repartition just one shard. Selection, coverage floors and checkout receipts
are independent of file costs.

The test environment installs its editable packages in one pip invocation.
The browser environment also resolves packages in one pass. Both still use
the pinned constraints, verify installed versions and use the shared pip cache.
Compare the last finishing shard, overall elapsed time and runner minutes
across comparable full runs after the first timing reports are available.

### Проверка стабилизации CI от 29.12.2026

В `test_pm_waiting.py` память пауз изолируется для каждой новой тестовой БД.
В проверке обновления доски `test_console_live_store_browser.py` допустим
только CLS < 0.0001 (наблюдавшийся шум Chromium до 0.000079); фокус,
сохранность элемента и отсутствие посторонних изменений DOM проверяются точно.
Это адресный допуск для этого сценария, не общий порог браузерных тестов.

В текущем workflow уже шесть серверных частей с лимитом 35 минут и раскладкой
по времени. Старый случай остановки за 21 минуту на 74% не требует повторного
увеличения лимита без новых измерений. После применения исправлений нужен
полный CI, независимое ревью и пять последовательных полных прогонов master
без утечки состояния PM, превышения указанного CLS и таймаута test-shard.
Зафиксировать SHA, ссылки, время каждой части и результат выпуска; локальные
проверки сами по себе этот критерий не закрывают.

### Release batch

Owner's decision of 29.12.2026: a pull request is merged on its own green quick check, and a
release that breaks production is returned. Ready pull requests can be merged one after
another, without updating them to the new `master` and without a common batch. The deploys
queue up. GitHub keeps only the newest waiting run, which ships everything merged before it.

- Each push of a pull request gets the quick run, draft or ready. To test a branch in full before the
  merge, run `gh workflow run deploy.yml --ref <branch> -f background=true`; it deploys nothing.
- Merge with `gh pr merge <number> --merge --match-head-commit <SHA>`, not with squash.
- Two changes can be green apart and break together. The quick check does not see that:
  the release checks and the full run of `master` do.

A batch is still possible when several changes must ship together:

1. `bash vera3/scripts/release_train.sh 585:<full SHA> 593:<full SHA>` in a clean
   checkout merges the reviewed commits into a new `release/<UTC time>` branch and
   opens one pull request. A pull request whose head moved or that conflicts is
   left out and named, again on the last line. The API alone names the head: the pull ref can lag, and
   without an answer the pull request is left out. The script never writes to `master`. `TRAIN_DRY_RUN=1`
   only shows the result. Before pushing it runs `preflight.sh --deep` on the whole batch: the
   fast gates, then tests in this order: the shared guards that scan the whole code (`GUARDS` in `affected_tests.py`,
   one list; `test_migration_chain_pg.py` needs `PREFLIGHT_PG_URL`), the tests the batch itself changes, and every
   test the batch reaches through any chain of imports, most likely and quickest first. The output says how many
   files of each group ran and how many did not fit; this is not the full CI. A new failure
   stops the script and names the test and the pull requests whose files it uses. A test that also fails on
   `master` on the same machine, or passes when run alone, is named but does not stop the batch. Tests get
   8 minutes (`PREFLIGHT_TEST_LIMIT`, seconds) and one file at most a minute, the comparison with `master` up to half as much again. What
   did not fit is listed as `НЕ ПРОВЕРЕНО`, and the full suite runs after the merge anyway. New migrations are listed in two groups: those the deploy applies itself, and those marked
   `-- deferred-until:`, which it skips until that date. A migration with a dangerous command and no mark stops the script: the deploy would refuse it. A pull request also needs a GitHub review
   of exactly that SHA from the owner or a collaborator with the separate
   line `VERDICT: PASS`. A quote or the words "CODE PASS" inside a sentence are not a verdict. `VERDICT: BLOCK`, requested
   changes, or the word BLOCK in a review without a verdict line keep it out until a later `VERDICT: PASS` on the same SHA.
   No verdict, or a page GitHub did not return, keeps it out too. All agents review from the owner's account, so the
   script does not prove that the reviewer is independent: the release holder checks that. The script prints every review of each SHA it took:
   read them before the merge, and once more on the batch itself, because a review can say BLOCK
   without any status check.
2. The batch passes the quick check once; the full suite runs on `master` after the merge.
3. The deploy applies the new migrations itself, after the download of the images and before the new containers
   start ([rules](#миграции-учёт-и-дрейф)). The old code keeps running on the new schema for a
   while, and stays on it after a rollback, so a migration that breaks the running code does not
   go into a batch.
4. Merge it with a merge commit (`gh pr merge <number> --merge --match-head-commit <SHA>`),
   not with squash. GitHub then marks the included pull requests as merged.
5. On `master` the `docs` job runs `ci_reuse_tests.py`. `merged_head` takes the second parent of
   the merge commit, and `passed_ci` requires a successful pull request run of `deploy.yml`
   for exactly that commit from a branch of this repository, with `docs` green (a red
   test job makes the run red). The run must belong to the merged PR. When GitHub omits the PR
   number after merge, the gate uses the source receipt uploaded by its docs job.
   The gate confirms that the same run attempt is still complete and green after reading the proof.
   The normal push runs the static gates and deployment with its health checks.

The docs job records the source pull request number, head and attempt in the
`qa-source-pr` artifact for checks targeting `master`. This evidence remains
available when GitHub clears the run's pull request association after merge.

After a rerun of failed jobs GitHub lists the untouched `docs` job under the new attempt while its
receipt keeps the number of the attempt that ran it. `ci_reuse_tests.py` accepts the receipt of any attempt
of the same run, pull request and SHA, so a rerun of a flaky image build does not stop the deploy.

The push waits up to six minutes for the source association, for a queued or running newest
matching run, and for an incomplete answer: right after a merge GitHub may not list the run,
its jobs or its receipt yet. A red run stops the push at once, a run still missing after six
minutes stops it too, both before deployment. The step log names the last answer it saw. An earlier green run does not supersede the newest matching run.
For recovery, run `gh workflow run deploy.yml --ref master`
to verify and deploy the current `master` revision under the production lock.
Browser scope is compared with the last successfully deployed `master` SHA.
If the history is unavailable, pass the last verified `deployed-sha` explicitly
with `-f recovery_base=<SHA>`.
If the batch fails, build a new one without the pull request that broke it. To roll
back production, see [rollback](#откат-одна-команда), then revert the merge commit
(`git revert -m 1 <SHA>`) through a pull request.

**A job hit its time limit.** Every job has its own `timeout-minutes` in
`deploy.yml` (`docs` 15 on a master push, 10 otherwise, `collect` 10, `test-shard` 35, `test` 10,
`console-e2e` 20, `deploy` 55), and a job that reaches it ends as `cancelled`,
not `failure` — this is not a failing test. `deploy` then does not run, so the
new version does NOT reach production even if the PR is already merged. Open
the job log and confirm the test step was cut off rather than failed, rerun only
the unsuccessful jobs with `gh run rerun <run-id> --failed`, and count the
release as done only when the `deploy` log shows `deployed-sha:` with the right
commit. If the limit trips again, look for what slowed the job down instead of
raising the limit right away. Example: on 22.12.2026 the PR #472 rollout was cut
off at `console-e2e (2)`, and a rerun fixed it. On 26.12.2026 one of the then three
`console-e2e` shards was cut off at 83% on a slow runner, so there are five now.

Shared CI plumbing lives in two scripts so it exists once:
`vera3/scripts/ci_install.sh lint|monitor|test|report|typecheck|e2e` (the ONLY dependency list; `test` and `e2e` are stopped after 4 minutes and tried once more — add a new
service package there) and `vera3/scripts/ci_diff_base.sh` (diff base for
push vs pull request). For a GitHub PR merge ref, the checked merge commit's first
parent is the base when its second parent matches the event's PR head. This keeps
the quality gates, diff coverage and image plan on the same tree even if the
event reports a stale base. Other checkouts keep the event base.
Concurrency: PR runs are grouped per branch and
superseded runs are cancelled; push/dispatch runs share one queue and are
never cancelled, so an in-flight deploy cannot be interrupted.

### ⚠️ Manual server edits are NOT durable

`vera3-deploy` resets the checkout to the tested commit from the release
run, then `rsync -az --delete` mirrors it onto `/var/www/vera3/` (env files
and sessions excluded, everything else replaced). Any file edited or
`scp`'d directly onto the server **that isn't committed to `master`**
gets silently wiped back to whatever `master` last had, the next time
this pipeline runs (push to master, or a manual `workflow_dispatch`) —
even if that run isn't about your change at all. This already happened
once (2026-07): a long session's worth of uncommitted hotfixes across
~20 files got reverted in one shot, including a fix that was masking a
production crash, which promptly came back. Database migrations are safe
(they're not part of the file sync — Postgres state persists
independently), but application code is not. If you patch the server
directly for a live incident, commit-and-push the same fix before
considering it done — otherwise it's living on borrowed time.

### What this guarantees

Any commit that reaches production has: passing tests, ≥75% coverage on
the actual changes, no dead code in the touched files, no syntax/import
nits, every public name documented, every image buildable, no orphan references to removed
code. If any of those fails, deploy is **blocked** until fixed — you
don't have to remember to check anything yourself.

The wrapper does:

1. `git clone` (or `git fetch + reset --hard origin/master`) the muai repo
   into `/var/www/muai-checkout/`.
2. `exec` **`vera3/infra/deploy.sh` из свежего чекаута** — вся логика деплоя
   живёт в репозитории и правится пушем, а не ssh-ом на сервер. На сервере
   остаётся только обёртка, прибитая к ключу через `authorized_keys command=`.

`deploy.sh` делает:

1. Снимок: образы работающих контейнеров получают тег `rollback-<коммит>`.
   Затем проверку места: меньше 9 ГБ (`MIN_FREE_GB`) — сначала уборка, не помогла — остановка.
2. `rsync vera3/ → /var/www/vera3/` preserving `.env`, sessions, pycache.
3. Скачивание [образов](#образы-выпуска) затронутых сервисов. Если база не подтверждена,
   скачиваются образы всех включённых сервисов. На сервере ничего не собирается.
4. **Миграции**: `scripts/apply_pending_migrations.sh` снимает и проверяет
   [копию базы](#копия-перед-миграциями), затем накатывает всё, чего нет в учёте. Нечего катить — нет и копии.
5. Сравнение образов и настроек включённых служб с контейнерами, затем замену только
   изменившихся. `mcp`, `mcp-hub` и `dashboard` меняются
   [по одному, без перерыва](#замена-офиса-хаба-и-пульта-без-перерыва), если попали в список.
   Остальные запускаются через `docker compose up -d --no-deps --no-build <службы>`
   в `/var/www/vera3/infra`. Пустой список не вызывает запуск контейнеров.
6. **Проверку каждого сервиса** и учёта миграций (см. ниже).

Сбой на шагах 2–4 останавливает выкладку до подмены контейнеров: код **22**, старая версия
работает, дерево и теги образов возвращены к ней. Если правка тут ни при чём (мало места, не
скопировались файлы, не скачались образы, не читается учёт миграций или не снята копия базы), код **24**: устраните
причину и повторите упавшее задание, отменять правку не нужно. Сбой на шагах 5–6 возвращает весь стек на
прошлые образы: код **12**. Код **21** — вернуть не удалось, нужен человек. Код **23** — работу
прервали посередине: проверьте стек (`--verify-only`), вернуть прошлую версию — `rollback_release.sh`.

**Обрыв связи выкладку не отменяет.** Работа пишет в закрытый журнал на сервере,
`/var/log/vera3-deploy/deploy-<время>.log`, а клиент видит его копию (`run_detached`). Клиент пропал —
проверка и автовозврат всё равно дойдут до конца, итог в журнале. CI с живой связью получает тот же
код выхода. Туда же, с правами 600, идут ответы psql и лог шлюза: журнал GitHub Actions открыт, а
в них бывают строки таблиц. Наружу печатаются только имя, код ошибки и путь к файлу. Журналы старше
30 дней (`DEPLOY_LOG_KEEP_DAYS`) убирает сама выкладка, только свои, по имени.

**Сроки.** У job в CI 55 минут (ожидание замка до 10 плюс серверный срок), у работы на сервере общий срок 40 (`DEPLOY_DEADLINE_S`): по нему
снимаются все её процессы, и зависший docker не держит замок вечно. Копии базы отведено 10 минут
(`PRE_MIGRATION_TIMEOUT_S`), иначе код 24. Запрос, который psql уже отдал серверу, базой может
доработаться и после снятия: перед повтором посмотрите `pg_stat_activity`.

Логика разложена по файлам: `deploy.sh` (порядок шагов), `deploy_detached.sh`, `deploy_verify.sh`,
`deploy_rollback.sh`, `deploy_rolling.sh`, `deploy_cleanup.sh`. Обёртку на сервере для этого менять не нужно.

Только проверка, без деплоя: `bash /var/www/vera3/infra/deploy.sh --verify-only`.

### Образы выпуска

Job `images` (`scripts/ci_publish_images.py`) кладёт в `ghcr.io/zapleoceo/muai` полный набор образов каждого
выпуска с тегами `<служба>-<SHA>`. Собираются только службы, изменённые после ближайшего опубликованного
предка. Остальные получают новый тег на тот же образ, поэтому их контейнеры не перезапускаются. Кэш слоёв лежит в
самих образах (`type=inline`). Повтор задания для того же SHA ничего не собирает.
Отказ сборки или публикации повторяется дважды, через 5 и 15 секунд. Повторный сбой не пускает `deploy`, на проде остаётся прежняя версия.

Сервер скачивает уникальные образы по SHA выпуска группами до трёх параллельно, с пятью попытками на образ.
При ошибке он дожидается всей текущей группы и останавливается до смены тегов и миграций.
После успешной загрузки всех групп сервер даёт образам прежние локальные имена `vera3-<служба>:latest` и дальше работает как
раньше: `--no-build`, снимок для отката, проверка. `finance`, `pult-worker` и
`dashboard-reader` берут образ `dashboard`. Сторонние образы
(`pgvector/pgvector:pg16`, `docker:cli`) этот шаг не трогает. Скачивание каждого образа повторяется до пяти раз: связь с хранилищем GitHub рвётся.
Не скачался хоть один образ: код **24**, метки не тронуты.

Постоянного доступа к реестру на сервере нет. `deploy` передаёт свой `GITHUB_TOKEN` первой строкой stdin того же
SSH-соединения. У этого токена одно право, `packages: read`; полный прогон поэтому запускает соседнее задание `full-tests`. `deploy.sh` входит с ним в реестр через временный `DOCKER_CONFIG`, который удаляет сразу после
скачивания. Токен перестаёт действовать с концом задания. При ручном запуске `deploy.sh` без токена закрытые образы не
скачаются; повторяйте упавшее задание в Actions, прошлую версию возвращает `rollback_release.sh`, оба без сборки.

Вернуть сборку на сервере можно отменой слияния, которое ввело этот порядок (`git revert -m 1 <SHA слияния>` через
PR): прежний `deploy.sh` придёт с этой же выкладкой и реестр ему не нужен.

### Выкладка только изменённых служб

Список образов берётся из того же `scripts/ci_docker_services.py`, что и `image-plan`:
на сервере сравниваются последняя подтверждённая версия и версия выпуска.
PR собирает затронутые образы независимо от имени ветки; сервер использует
тот же выбор в формате `compose`. Dashboard затрагивает также dispatcher,
pult-worker и включённый профиль finance. Изменение shared затрагивает Python-образы;
при неизвестных входах скачиваются все образы.

После скачивания `scripts/ci_deploy_services.py` сравнивает ID образа, Compose config-hash,
число реплик и состояние контейнеров. Поэтому даже полный набор образов не означает полный
перезапуск: одинаковые образы и настройки сохраняют работающие контейнеры. Изменённые
настройки окружения учитываются через хеш Compose; неактивные профили не запускаются.
Общей метки версии выпуска в окружении Compose нет, локальные теги образов отдельны
для каждой службы. Прежний общий `up` разрешал Compose согласовывать весь стек;
теперь список целей явный и зависимости не пересоздаются. Автоматическое удаление
осиротевших контейнеров из успешной выборочной выкладки убрано: удаление службы
оператор согласует отдельно. Аварийный возврат по-прежнему восстанавливает весь стек.
Если состояние Docker прочитать не удалось, выкладка останавливается до замены,
не пытаясь угадать список или перезапустить всё.

Приёмка оператором выпуска: до и после двух искусственных выпусков (только документация,
затем один файл dashboard) сохранить ID и `State.StartedAt` всех контейнеров в карточку.
Первый выпуск должен сохранить все контейнеры; второй меняет только dashboard и
спутники с новым образом. Строки `unchanged-container` журнала выкладки содержат ID
и время запуска сохранённых контейнеров до замены; после неё нужно независимо
сверить эти значения через Docker inspect. Это доказательство непрерывной работы,
а не только зелёный статус выкладки. Подтвердить также SHA выпуска и штатную проверку стека.

### Проверка вместо одной галочки шлюза

До 2026-08-27 проверка была одна: отвечает ли `/healthz` у шлюза. Остальные
шестнадцать контейнеров — media-worker, пять реплик триажа, пять ингесторов,
дашборд, поиск, бот, прунер — могли лежать или крутиться на ПРОШЛОМ образе, а
деплой всё равно возвращал ноль. Молчаливый деплой хуже упавшего: код на диске
новый, в контейнере старый, и увидеть это можно только залезнув внутрь
контейнера руками.

Теперь после `up -d` проверяется:

1. каждый сервис из `docker compose config --services` имеет контейнер
   (сервис без контейнера вовсе `ps -a` не показывает — ловится отдельно);
2. все контейнеры, включая реплики, в состоянии `running`;
3. образ контейнера совпадает с текущим id своей ссылки — то есть новый образ не
   остался «в столе», пока контейнер доживает на старом слое;
4. объявленный healthcheck не в состоянии `unhealthy`;
5. шлюз отвечает на `/healthz` (как и раньше);
6. в базе накатаны все миграции этого коммита.

Ссылка на образ берётся из самого контейнера (`.Config.Image`), а НЕ из вывода
`docker compose ps`. Это не придирка: `ps` печатает ссылку, только пока она
разрешается в этот же образ, а как только тег уехал на новую сборку — печатает
sha контейнера, и сравнение sha с самим собой всегда совпадает. Первая версия
проверки на этом и молчала — ровно в том случае, ради которого написана.

Проверка проверена поломкой: остановленный контейнер и уехавший тег дают выход
12 и строку `ПЛОХО` с именем виновника; здоровое состояние — «все сервисы живы
и на свежих образах».

Разовые контейнеры `docker compose run` (бэкфилл, скрипты обслуживания) проверка
пропускает строкой `пропуск …: разовый контейнер` — их узнаёт по метке
`com.docker.compose.oneoff=True`. Они живут на образе, с которым их запустили, и
04.10.2026 идущий бэкфилл связей забраковал выкладку кодом 12 при полностью свежих
сервисах. `deploy.sh` можно `source`-ить в тестах: `main` запускается только при
прямом вызове (`test_deploy_verify_containers.py`).

### Откат: одна команда

```bash
ssh hetzner-root bash /var/www/muai-checkout/vera3/scripts/rollback_release.sh
```

Возвращает предыдущую здоровую версию: её дерево, её образы (без сборки), затем та же проверка,
что после выкладки. Идёт под замком выкладки. Коды: 0 — откачено, 12 — проверка не прошла,
15 — идёт выкладка, 19 — сохранённых образов нет, 20 — здоровая версия уже работает, ничего не
изменено.

- Цель — `refs/vera3/previous`. После сорванной выкладки (есть флаг `vera3-deploy-dirty`) цель —
  `refs/vera3/deployed`, последняя здоровая. Обычно её уже поднял автовозврат, тогда ответ — код 20.
  Уйти ещё на версию раньше: та же команда с `--previous`. Прерванный откат можно запустить ещё раз.
- Хранятся **две** прошлые версии (`IMAGE_ROLLBACK_KEEP` в `infra/prune/retention.sh`, решение
  владельца 27.12.2026), старшие теги снимаются после принятой выкладки. `--list` показывает
  сохранённые, `rollback_release.sh <коммит>` возвращает любую из них, в том числе на два выпуска
  назад. Второй откат без коммита подряд по-прежнему отвечает кодом 19.
- После отката `refs/vera3/deployed` указывает на возвращённый коммит, поэтому обёртка примет
  следующий релиз из `master`. `HEAD` чекаута остаётся на отменённом коммите: что работает,
  показывает `git rev-parse refs/vera3/deployed`.
- Отменённый код остаётся в `master`. Следующая выкладка вернёт и его: сначала исправьте или
  отмените коммит.
- **Миграции назад не катятся**, ни командой, ни автоматически. Отсюда правило «сначала
  расширить, потом сузить»: миграция обязана оставить рабочей предыдущую версию кода. Новую
  колонку, таблицу, индекс добавляет релиз, который их вводит. Удаление, переименование,
  `NOT NULL` и сужение типа — отдельный следующий релиз, когда предыдущая версия старое уже
  не читает и не пишет.
- После отката учёт новее кода. Проверка пишет `ВНИМАНИЕ`, монитор сообщит о расхождении; это
  не ошибка и проходит со следующей выкладкой. Истёкший `deferred-until` откат тоже не проваливает.
- Первая выкладка с этим механизмом снимок сделает, а ссылка `previous` появится после её
  успеха. Нет подтверждённой прошлой версии — выкладка идёт без снимка и пишет об этом.

### Деплой и запросы к `/mcp` на лету (graceful shutdown)

Симптом (2026-10-09 14:00:43 UTC): при выкладке два 502 на `/mcp`, клиенты видели
«user cancelled» / -32603. Причина — пересоздание контейнера `vera3-mcp`:
`compose up -d` пересоздаёт только сервис с изменившимся образом/конфигом (не
всё подряд), но сам `mcp` при изменении кода пересоздаётся всегда: stop → create →
start. Два источника обрыва:

1. **Обрыв на лету.** Дефолтный `stop_grace_period` docker — 10с, uvicorn без
   `timeout_graceful_shutdown` не имел срока дренажа; долгий вызов получал SIGKILL.
   Исправлено: `uvicorn.run(..., timeout_graceful_shutdown=25)` (на SIGTERM новые
   соединения не принимаются, текущие запросы доделываются) и
   `stop_grace_period: 35s` в compose (тест `test_mcp_graceful_shutdown.py`).
2. **Окно недоступности** между остановкой старого и готовностью нового процесса. Закрыто
   30.12.2026, см. следующий раздел.

Сессии: `FastMCP(stateless_http=True, json_response=True)` — состояния сессии в
процессе нет, рестарт её не теряет; клиенту после 502 достаточно повторить вызов
(повторный `initialize` не нужен). Ответ-поток SSE не используется
(`json_response`), поэтому дренаж — это просто доделать текущие POST.

Действий на сервере не требуется: compose и образ приезжают деплоем. Этот деплой
сам и есть первый, который применит `stop_grace_period` (он действует при
следующем пересоздании контейнера, уже с новым значением).

### Замена Офиса, хаба и Пульта без перерыва

Симптом (2026-12-29, 20:49 и 21:28 UTC): при каждой выкладке Офис и Пульт 20–40 секунд отвечали 502.
Правка в `shared/` меняет образы всех служб на Python, а `compose up` сначала пересоздаёт все такие
контейнеры и только потом запускает их, разом на четырёх ядрах. До готовности `mcp` проходило 14 с, Пульта 21 с.

Теперь `deploy_rolling.sh` до общего `compose up` меняет `mcp`, `mcp-hub` и `dashboard` по одному:

1. служба с тем же образом и теми же настройками не трогается;
2. рядом поднимается запасная копия новой версии `vera3-<служба>-spare` на порту на 100 больше (8107, 8108, 8103);
3. она ответила на `/healthz` — правило `iptables` (nat, OUTPUT) ведёт на неё новые соединения nginx;
4. основная копия доделывает начатые запросы и пересоздаётся;
5. основная ответила — правило снимается, запасная доделывает свои запросы и удаляется.

Порты, nginx и compose не меняются. Перезагрузка nginx не используется: после каждой оставались бы старые
процессы с потоками агентов до часа. Внутри сети docker запасная копия отвечает на то же имя (`mcp`), поэтому хаб
тоже не теряет Офис. Доставку событий и фоновые циклы Пульта запасная копия не ведёт.

- Запасная копия не ответила за 90 с (`FRONT_READY_S`): эта служба остаётся на прежней версии, выкладка
  завершается кодом 12, уже заменённые службы возвращает откат. Лог копии лежит на сервере, `front-<служба>-<время>.log`.
- Памяти меньше 600 МБ (`FRONT_MIN_FREE_MB`) или правило не поставилось: служба меняется по-старому, с перерывом
  и строкой `ВНИМАНИЕ`. Вторая копия занимает до 256 МБ, следующая служба ждёт готовности предыдущей.
- Выкладку убили посередине: запросы обслуживает запасная копия. Её убирает следующая выкладка или откат.
  Вручную: `iptables -t nat -S OUTPUT` и `docker ps --filter name=spare`.
- Перерыв остаётся у шлюза, поиска, бота и приёмников, а при откате — у всех служб.

### Остановка пульта (graceful shutdown)

Фоновые циклы могут идти в отдельной службе `vera3-pult-worker` со своим сроком остановки: `pult-worker.md`.

Симптом (2026-12-23): каждый перезапуск `vera3-dashboard` заканчивался SIGKILL через 10с (exit 137). Вкладка пульта
держит открытым `GET /console/api/stream`, а uvicorn без срока ждёт все соединения. До завершения lifespan дело не
доходило: фоновые задачи обрывались, `finance_read_stats` не ставил `stopped_at`.

Исправлено: `--timeout-graceful-shutdown 20` в Dockerfile пульта и `stop_grace_period: 40s` в compose (тест
`test_dashboard_graceful_shutdown.py`). До 29.12.2026 срок был 8с: при замене без
перерыва долгий запрос ленты входящих обрывался с 502. Через 20с uvicorn отменяет оставшиеся запросы и запускает остановку задач;
вкладка переподключается к потоку сама.

`stop_grace_period` хранится в контейнере: при первой выкладке старый контейнер ещё остановится по-старому.
Проверка: `docker events --since 10m --until 0s --filter container=vera3-dashboard --filter event=die` — `exitCode=0`.

### Замок: два деплоя одновременно ломают стек

Поймано вживую 2026-08-27: ручной прогон совпал с прогоном CI, `docker compose
up` упал на конфликте имени контейнера (`vera3-brain-triage-2`), и стек
остался с двадцатью контейнерами в `Created` и неотвечающим шлюзом. У CI есть
своя `concurrency`-группа, но она не знает ни про ручные запуски, ни про
второй раннер. Замок на файле (`flock`, `/var/lock/vera3-deploy.lock`)
знает про всех.

- **полный деплой** при занятом замке выходит сразу, код **15**: ждать нечего,
  следующий push задеплоит свежее;
- **`--verify-only`** ждёт до `LOCK_WAIT_S` (180с): посреди чужого деплоя
  проверка увидела бы полустакан и закричала ложной тревогой. Не дождалась —
  код **16** с явным сообщением, а не выдуманный вердикт;
- **замок не открывается** (нет `/var/lock`, права) — код **17**, отдельно от
  15. Смешивать нельзя: «занято» безопасно пропустить, а «замок сломан» — это
  поломка инфраструктуры, и если научить CI глотать 15 вместе с 17, деплои
  однажды прекратятся вообще без единого алерта.

Тот же замок берут `apply_migration.sh`, `apply_pending_migrations.sh` и `pre_migration_backup.sh`, если
их запустили руками: занят — код 15. Выкладка, пока идёт долгий ручной накат, ответит 15 сама.

**Замок берёт ОБЁРТКА, а не `deploy.sh`** — и это принципиально, нашло ревью.
Обёртка мутирует ОБЩИЙ чекаут (`git fetch` + `reset --hard`), из которого
`deploy.sh` потом делает `rsync`. Замок внутри скрипта защищал бы только
сборку и подъём, а порча источника успевала бы случиться раньше: второй деплой
переписывал бы чекаут под первым во время его rsync. Проверено вживую — при
занятом замке обёртка выходит с кодом 15 и в её логе **ноль** строк
`git fetch`, то есть чекаут не тронут.

Дескриптор наследуется через `exec`, поэтому `deploy.sh` замок не
перебирает: флаг `VERA3_DEPLOY_LOCK_HELD=1` говорит ему, что замок уже наш.
Без флага он взял бы НОВОЕ описание открытого файла и заблокировался на замке
собственного родителя.

Обёртка хранится в `vera3/infra/deploy_entrypoint.sh`. Она принимает через
`SSH_ORIGINAL_COMMAND` полный SHA коммита. Под действующим замком проверяет,
что он входит в `origin/master` и включает последнюю здоровую версию из
локального `refs/vera3/deployed`. До смены checkout обёртка ставит флаг
`vera3-deploy-dirty` в Git. После успешной проверки обёртка атомарно обновляет
ссылку через `git update-ref`, снимает флаг и подтверждает точный SHA. После сбоя
ссылка всё ещё указывает на последнюю здоровую версию, с которой можно
повторить штатную выкладку.

При переходе используйте окно после завершения предыдущего production run.
Под тем же `/var/lock/vera3-deploy.lock` сверьте точный SHA уже работающего
checkout с журналом выкладки и установленными файлами. Запустите штатный
`deploy.sh --verify-only` с `VERA3_DEPLOY_LOCK_HELD=1` и только после успешной
проверки один раз создайте локальную ссылку командой
`git update-ref refs/vera3/deployed "$VERIFIED_SHA" ""` в этом checkout.
Проверьте синтаксис и установите entrypoint атомарно по прежнему пути
`/usr/local/bin/vera3-deploy`. Первый run с новым протоколом должен подтвердить
точный SHA через `deployed-sha:`.

### Уборка мусора: убирает тот, кто насорил

Замер 2026-08-27: на диске 38 ГБ свободно 8.5, при этом **4.76 ГБ образов
Docker (82% всех) никем не востребованы** плюс **3.74 ГБ кэша сборки**. Причина
по построению: каждый деплой пересобирает 13 образов, прежние остаются
висячими, а дневной крон чистит с фильтром `until=72h` — наш же мусор моложе
фильтра, и к 72 часам его накапливается ещё столько же.

Поэтому `collect_garbage` работает в конце успешного деплоя:

- `docker image prune -f` **без `-a`** — только висячие образы; чужие
  проекты машины (aibroker, stepan2) держат свои под тегами и не задеваются;
- `docker builder prune -f --filter until=24h` — кэш BuildKit **хоста**,
  общий для проектов на сервере. Если после обычной очистки свободно
  меньше 15 ГиБ, деплой дополнительно очищает неиспользуемый кэш старше
  двух часов. Всё ещё меньше нужного для сборки (`MIN_FREE_GB`, 9) — старше
  двадцати минут. 4 ГБ кэша остаются. При наличии Брокера эта операция берёт
  его замок после замка Веры, как и ночная уборка на сервере. Перед сборкой
  замка Брокера ждут до 180 с (`BROKER_LOCK_WAIT_S`), после неё не ждут.

29.12.2026 две выкладки подряд остановились по месту при 12,6 ГБ кэша. В первой уборка не началась:
замок держала выкладка Брокера. Во второй срок в два часа нашёл 3 КБ, потому что при выкладке
раз в десять минут почти весь кэш моложе; срок в двадцать минут дал 4,1 ГБ.

**Крон на сервере**, `/etc/cron.d/docker-builder-prune`, раз в 30 минут при свободных меньше 15 ГиБ чистит
неиспользуемый кэш старше двадцати минут и оставляет 2 ГБ, без журнала. До 30.12.2026 срок был два часа: при частых
выкладках весь кэш моложе, и чистить было нечего. Каждого из двух замков (Веры, затем Брокера) крон ждёт до 300 с:
без ожидания уборка часто не начиналась. Пока он ждёт замок Брокера, замок Веры занят. Выкладку это только задержит:
CI сам повторяет попытку при коде 15 до десяти минут. Ночная строка в 03:30 прежняя: срок сутки, 4 ГБ, без ожидания.
Прежний файл: `/root/docker-builder-prune.bak.20261230`.

Деплой пишет итог каждой очистки кэша и причину пропуска в журнал CI. Логи работающих контейнеров
ограничены в Compose тремя файлами по 10 МБ.

Контейнер `vera3-prune` удаляет висячие образы раз в час, а неиспользуемый
кэш старше 72 часов — раз в сутки.

**Откатные копии.** На сервис остаётся `IMAGE_ROLLBACK_KEEP` последних копий, по умолчанию 2;
число задано только в `infra/prune/retention.sh`.

- `vera3-*`: копии — теги `rollback-<коммит>`, порядок по времени замены версии; лишние снимает
  сама выкладка после проверки (`deploy_rollback.sh`). Не получен список тегов — не снимается
  ничего; тег не снялся — список образов этой версии остаётся, следующая выкладка повторит. Текущая и
  `previous` не снимаются никогда; их копия неполна — не снимается ничего. Снимаются только теги
  из известных полных списков и только сервисов из действующего compose.
- Чужие репозитории: тем же часовым циклом `infra/prune/old_copies.sh`, но только из манифеста
  `IMAGE_PRUNE_REPOS` (там же). Сейчас в нём Academy и AIbroker, без Sniffer и SIM: демон общий, и
  проект вписывают лишь после подтверждения тех, кто его выкладывает. Репозиторий без `latest` пропускается, тег перед снятием
  сверяется ещё раз.
  Копия — образ с тегом `previous`, `rollback-*`, `cli-*` или хэшем
  коммита, который не `latest` и на котором нет контейнера; `previous` держится первой, дальше по
  дате сборки. Прочие теги, образы работающих и остановленных контейнеров и тома не трогаются.
  Выкладки этих проектов менять не нужно.
Раньше он гонял `docker system prune -af --filter until=72h`, и это было
единственное место, где vera3 могла снести чужое: `-a` удаляет любой образ,
на который в этот момент не смотрит контейнер, включая **тегированные**
образы aibroker и stepan2. Рассуждение выше (`image prune` без `-a` чужого
не трогает) было записано здесь же — но применялось только к деплою, а
суточный крон продолжал ходить по всему демону. Теперь пара одна и та же в
обоих местах.

Уборка — best-effort (`|| true`): её сбой не имеет права переворачивать
вердикт успешного деплоя в FAILURE. В `--verify-only` не выполняется.

Разовая чистка вживую дала: `system prune` с окном 24ч — 1.4 ГБ, кэш сборки —
2.34 ГБ, полный prune невостребованных образов — ещё 1.76 ГБ. Свободно
**8.5 → 10.34 ГБ**, все 28 контейнеров живы.

Попутно снято ложное подозрение, которое стоит помнить: `du -sh
/var/lib/docker/overlay2` показывал 16 ГБ при учёте образов в 4 ГБ, и это
выглядело как 12 ГБ осиротевших слоёв. Реального содержимого 6.6 ГБ — `du`
обходил смонтированные `merged` двадцати восьми живых контейнеров и считал их
файловые системы повторно. Мерить надо `du --exclude=merged` либо суммой
`overlay2/*/diff`.

## Проверка перед отправкой: git-хук pre-push

Включается один раз на репозиторий и действует во всех его worktree:

```bash
git config core.hooksPath vera3/scripts/hooks
```

- `scripts/hooks/pre-push` запускает `preflight.sh --fast` на отправляемом коммите. Если рабочая копия
  отличается от него, проверяется временная копия коммита.
- Документация, секреты, ruff и vulture обязательны. Если они прошли, `scripts/affected_tests.py` гоняет тесты,
  которые импортируют изменённые модули: сначала изменённые, затем `test_<имя модуля>.py`, затем
  самые связанные, по одному файлу, до первого падения и не дольше 40 секунд (`PREFLIGHT_TEST_LIMIT`). Гейты идут одновременно, около 10 секунд.
  На занятом ноутбуке за это время проходит один-два файла, остальное хук перечисляет.
- Новое падение останавливает отправку. Упавший тест сверяется с базовым коммитом: если он падал и до
  изменения, например из-за Windows, отправка проходит.
- `git fetch` ждёт не больше 30 секунд, установка ruff и vulture — 150. Нет сети — хук пишет, что пропустил.
- Не хватило времени, библиотеки, базы или браузера — хук печатает `НЕ ПРОВЕРЕНО` с именами файлов и
  пропускает отправку. Итог даёт CI.
- Без проверки проходят теги, удаление веток, коммиты из `origin/master` и ветки `release/*`: их гейты
  прогоняет `release_train.sh`.
- В ветке, созданной до появления хука, его нет, пока в неё не влит `master`. Серверный исполнитель
  AIbroker отправляет с `--no-verify`, его ветки проверяет CI.

## Preflight: те же гейты, что в CI, одной командой

`PREFLIGHT_PY=<python> PREFLIGHT_PG_URL=<postgresql+asyncpg://…> bash vera3/scripts/preflight.sh`

- **Режим по умолчанию — гейт.** `RESULT: PASS` (код 0) только если выполнен
  весь обязательный набор и он зелёный: гейты docs / secret scan / ruff /
  vulture, полный pytest вместе с PG-интеграцией, пороги
  покрытия, diff-cover. Не хватает PG URL, `pytest-cov`, `diff-cover`, ruff или
  vulture — `RESULT: INCOMPLETE` (код 3) со списком пропусков. Упал гейт —
  `FAIL` (код 1). Не удался `git fetch` — блокер `stale base: fetch failed`,
  код 1 (база по устаревшему `origin/master` — не доказательство).
- **`--partial`** — диагностика, не допуск к push: `PASS` не печатается,
  итог `RESULT: PARTIAL` (код 0, если выполненное зелёное), PG-строка
  `PG integration: not run — CI authoritative`. **`--fast`** (гейты, затем pytest только по
  затронутым тестам, без порогов покрытия и diff-cover) подразумевает
  `--partial`. **`--deep`** — то же для пакета релиза: связь через любое число импортов, без остановки на
  первом падении. `--base REF` — своя база диффа.
- **`--quick`** — только быстрые гейты: документация, секреты, имена, ruff и vulture. Секунды, итог
  `RESULT: QUICK` или `FAIL`. Ruff и vulture тех же версий, что в CI, `ci_install.sh tools` один раз ставит
  в `~/.cache/vera-ci`, установленный в системе ruff не используется. Нет Python или сети — ruff и vulture
  помечены `SKIP`, проверяется только длина импортов (`ci_gate_imports.sh`).
- Editable-установки venv (`vera_shared`, `services/*`) должны указывать на проверяемый worktree, иначе тесты идут по чужому коду; перепривязка: `<python> -m pip install --no-deps -e vera3/shared -e vera3/services/<имя> …` из корня этого worktree.
- База — `git merge-base origin/master HEAD` после `git fetch`.
- Гейты исполняют те же `scripts/ci_gate_*.sh`, что и `deploy.yml` — разойтись
  им нечему. Режимы скрипта покрыты `tests/unit/test_preflight_script.py`.
- pytest идёт как в CI: cwd `vera3`, `pytest tests/`, без ini-файла
  (rootdir `vera3` → asyncio strict). Из `vera3/shared` не запускать:
  `shared/pyproject.toml` включает `asyncio_mode=auto`, и тесты, зелёные там,
  краснеют в CI.
- Окружение как в CI: `bash scripts/ci_install.sh test` и `… lint` (vulture
  ставится только режимом `lint`). На Windows скрипт берёт корень через
  `pwd` (`/d/…`), который pip не понимает, — запускайте копию с Windows-путём
  в `ROOT`; набор пакетов от этого не меняется.

## Restricted SSH key

Generated once on a dev box:
```
ssh-keygen -t ed25519 -f vera3_gh_deploy -N "" -C "github-actions-vera3-deploy"
```

Public part appended to `/root/.ssh/authorized_keys`:
```
command="/usr/local/bin/vera3-deploy",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 AAAA…
```

If this key leaks, the worst an attacker can do is re-run our wrapper.
No shell, no scp, no port-forward, no agent-forward.

Stored in GH Secrets as `HETZNER_SSH_KEY_VERA3`. The old (full-root)
`HETZNER_SSH_KEY` is no longer used by Vera's deploy and can be removed.

## Monitor

`vera3/scripts/vera3-monitor.sh` — Bash script run by cron
`*/5 * * * * bash /var/www/vera3/scripts/vera3-monitor.sh`, **straight from the
deployed tree**, so a repo edit reaches the live monitor with the next deploy.
Until 2026-08-28 cron ran a hand-installed copy at `/usr/local/bin/vera3-monitor`
that the deploy never touched — the versioned file was decorative and nothing
said so. Do not reintroduce that copy. The script sources its sibling
`vera3-monitor-notify.sh` (delivery and routing), deployed by the same rsync.
Who receives which alert key and the Office fallback are described
in [monitor-notifications.md](monitor-notifications.md).

Checks 12 dimensions:

1. Every service in `docker compose config` runs its declared replica count —
   the list is derived from compose, never spelled out in the script (below)
2. `/healthz` on gateway, brain-search, dashboard
3. HTTPS dashboard reachable through Cloudflare
4. Disk usage <85% (warn) / <92% (critical)
4b. **Host RAM** <94% (warn) / <97% (critical), measured as
   `MemAvailable` — page cache is reclaimable and doesn't show in `free`.
   Raised from 87/93 on 2026-09-03 (see «Пороги памяти» below)
4c. **OOM-kills in the last hour** (`journalctl -k`), reported separately:
   by the time a percentage check runs the memory is free again, so the
   kill itself is invisible to dimension 4b
4d. **Swap** <90% used. Added 2026-09-03: swap was not watched at all, and
   exhausted swap — not the RAM percentage — was what actually preceded
   the 27 host-wide OOM kills of 02–03.09
5. Postgres `pg_isready`
6. Gmail accounts polled in last 30 min
7. Telegram events flowing in last 1h (userbot disconnected detection)
8. Triage backlog <5k (warn) / <10k (critical)
9. ≥1 LLM token available (not all in cooldown)
10. SSL cert expiry on `aib.zapleo.com` Origin cert <14 days

Alerts to `@Dimondra_Ai_Bot` DM to `OWNER_TELEGRAM_ID`. State-file
throttle 30 min (or `monitor_throttle_min` setting — see below).

### Container user and healthchecks

All images ran as **root** until 2026-09-01. On a box whose daemon is shared
with two other projects and where one container mounts `docker.sock`, that is
an unnecessary rung on the escalation ladder. Ten of eleven now run as uid
10001 (`USER vera`, added after `pip install` — installation writes to the
system `site-packages`).

`ingestor-telegram` ran as root until 2026-11-12 for one reason: it writes its
StringSession into the `vera3_tg_sessions` volume, Docker only transfers
ownership from the image onto an *empty* volume, and the production volume
was already owned by root - adding `USER` alone would have meant
`Permission denied` on the session write right after the automatic deploy.
On 2026-11-12 the volume was chowned on the host *before* the deploy (the
running root container keeps writing regardless of ownership):

```bash
docker run --rm -v vera3_vera3_tg_sessions:/s alpine chown -R 10001 /s
```

and the image got the same `USER vera` (uid 10001) as the other ten, with
`/sessions` created and owned by `vera` in the image so a fresh volume gets the
right owner by itself. Now all eleven images run as uid 10001.

then add the same two lines to its Dockerfile.

`brain-triage` also gained a `HEALTHCHECK`. It was the only replicated
service with a real "process alive, doing nothing" failure mode (pool
exhaustion by background tasks) and no way to observe it: Docker and the
monitor both count containers and restarts, not progress. Liveness is a
file the worker touches at the top of every loop iteration — deliberately
**not** a DB probe, since a brief Postgres outage would then take down all
five replicas at once, and they are not what needs fixing.

### Memory ceilings (`mem_limit`)

Until 2026-09-01 **no container had a memory limit at all**, and the monitor
had no memory dimension either. On a 3.7 GiB box shared with `aibroker-*`
and `stepan2-*`, that meant a leak or one heavy batch anywhere let the
OOM-killer pick the victim — possibly in another project — and the only
trace was dimension 1 (a container went missing) or the restart-loop check,
i.e. always after the fact.

Every service now carries `mem_limit`. Two things to keep straight:

- It is a **ceiling, not a reservation**. The sum (4.6 GiB) deliberately exceeds physical
  RAM. The point is to kill a *runaway* container instead of a random
  neighbour; slow collective growth is still the host's problem, which is
  what dimensions 4b/4c are for.
- Each limit has a **measured floor** — the RSS of the service's entry-point
  module right after import — and the limit itself is that floor × ~2.5-3,
  since the SQLAlchemy pool, httpx buffers and processing peaks sit on top.
  It is therefore still a ceiling, not a measurement of working RSS.
  Under-sizing is the dangerous direction: too tight a limit kills a healthy
  container, i.e. causes the outage it is meant to prevent. That is not
  hypothetical — the measurement caught `bot-telegram` set to 160m while
  importing 169 MB, which would have been OOM-killed before its first
  update. Per-service numbers, the aiogram cause, and how to re-measure:
  [`deploy-ops-memory.md`](deploy-ops-memory.md). First quiet hour on prod,
  run `docker stats --no-stream` and tighten them down to reality.

**Состав стека берётся из compose (2026-08-28).** Раньше монитор сверялся с
прибитым списком из семи имён, а сервисов двенадцать: `media-worker`,
`ingestor-slack`, `ingestor-trello`, `prune` не охранялись вовсе.

27.08 деплой (столкновение ручного прогона с CI) оставил снесёнными
`media-worker`, `ingestor-trello` и `bot-telegram` — поднялись они лишь
28.08 в 04:26, через 15 часов. Прибитый список подвёл обоими концами:

* `media-worker` и `ingestor-trello` в нём не значились — ни одной тревоги;
  распознавание картинок и голосовых стояло всю ночь, а нашлось по логу
  крона доливки, который упирался в мёртвый контейнер.
* `bot-telegram` в нём был, и монитор прислал **6 тревог за 15 часов**
  (13:10 → 04:20). Но рядом в каждой стоял `vera3-ingestor-instagram` —
  сервис, снятый ранее и забытый в списке. Сообщение прочли как шум про
  instagram: instagram убрали из списка (коммит `eb87701b`), тревога
  позеленела, мёртвый бот остался мёртвым ещё на четыре часа.

Мораль не «читать тревоги внимательнее», а убрать источник шума: снятый
сервис обязан уходить из охраны сам. Теперь список сервисов и число реплик
читаются из `docker compose config --format json`, поэтому новый сервис
охраняется с момента появления в compose, а снятый — перестаёт немедленно.
Отдельная проверка «хотя бы одна реплика brain-triage» ушла туда же: три
живых из пяти она считала нормой. Пустой ответ (мёртвый демон, сломанный
compose, нет `jq`) — это тревога, а не тишина: промолчать в такой момент
значит снять охрану со всего стека.

Проверить логику без побочных эффектов: `vera3-monitor.sh --check-containers`
печатает по строке на проблему и не трогает ни env, ни postgres, ни telegram
(тест `tests/unit/test_monitor_containers.py` гоняет её с подставным docker).

Что этой проверкой ПОКА не покрыто — чтобы не выглядело закрытым:

* Сервисы за `profiles:` в вывод
  `docker compose config` не попадают и потому не охраняются — это и нужно.
  Проверено на compose `2.40.3`; поведение профилей между версиями менялось,
  так что при апгрейде стоит перепроверить, что выключенный сервис не
  вернулся в список и не начал слать тревоги, которые нечем чинить.
* Проверка `/healthz` (пункт 2) всё ещё ходит по прибитому списку
  `gateway brain-search dashboard`. Живой контейнер с повисшим приложением
  внутри нового сервиса она не заметит — тот же класс, отдельная задача.

**Пороги памяти (2026-09-03).** Подняты с 87/93 на 94/97, и это не глушение.
31.08 на брокере появился локальный анализатор картинок (llama.cpp,
Qwen3-VL-4B): пока модель в работе, он законно держит 4–5 ГБ, и бокс штатно
уходит на 88–91%. Прежние пороги били по нормальной работе — за пять часов
владелец получил 14 сообщений «RAM 91%» / «RAM back to 81%».

Опасным этот процент был, пока контейнеру была разрешена подкачка. Docker без
`memswap_limit` даёт вдвое от лимита памяти, поэтому анализатор оставался
внутри своих 5600 МБ ОЗУ, добирал разницу из свопа хоста и выел все 4 ГБ.
Дальше память кончалась у ХОСТА, и ядро выбирало жертву по всей машине
(`global_oom`, 27 убийств за 02–03.09; postgres был кандидатом наравне с
llama-server). 03.09 в `aibroker/docker-compose.yml` добавлен
`memswap_limit == mem_limit`: подкачка контейнеру запрещена, превышение
убивает его внутри своего cgroup — одна картинка не распознана, остальное
не задето.

Поэтому высокий процент ОЗУ перестал быть предвестником беды. То, что бедой
было, ловят две другие проверки: 4c (факт OOM-kill) и новая 4d (занятость
подкачки). Мера сместилась с предсказания по проценту на два признака,
каждый из которых означает ровно то, что означает.


**Anti-flapping (2026-08-06).** An alert now needs `monitor_fail_streak`
(default 2) consecutive failed checks; `recover()` resets the streak.
Before that a single bad check alerted immediately and the recovery wiped
the state file, so the 30-min throttle never engaged across an
alert→recover→alert cycle — the owner got pairs of «⚠️ no telegram events»
/ «✅ recovered» all night. The telegram-silence window also went 1 h → 3 h
(`monitor_tg_silence_h`): overnight traffic drops to 1-6 events/hour and a
completely empty *hour* is normal (measured 2026-08-05: 22:00 UTC had 0,
neighbours 2-5), while an empty three-hour stretch never occurred.

**Anti-flapping, the recovery side (2026-09-02).** The 2026-08-06 fix only
guarded the alert direction, and the same hole reopened from the other end:
`recover()` fired on the FIRST good sample and deleted the state file, which
doubles as the throttle timestamp — so an oscillating fault produced an
alert/recover pair per swing with the throttle never engaging. Memory swung
31% ↔ 95% every 10-20 minutes (the broker's local vision model loads ~5 GB,
gets OOM-killed, reloads) and the owner got **14 messages in 5 hours** for
one continuous fault. Recovery now needs `monitor_ok_streak` (default 3)
consecutive good checks — symmetric with `monitor_fail_streak` — and
`alert()` resets that counter. Paired thresholds (`mem_warn` +
`mem_critical`) also used to send two identical «recovered» lines; the
lower key now clears quietly via `recover ... quiet`.

### Disk hygiene

Бокс 38 ГБ делится с aibroker/stepan2, поэтому Vera держит свой след
ограниченным:

- **Docker-логи**: демон-дефолт (`/etc/docker/daemon.json`) — 50m×3 на
  контейнер, т.е. до ~2 ГБ на одну Vera. Compose переопределяет его
  явным якорем `x-logging` (10m×3) для всех сервисов vera3.
- **Логи cron-скриптов** (`vera-backup`, `vera-media-requeue`,
  `vera3-monitor`, `vera3-sync-projects`; сам скрипт доливки очереди с
  2026-08-27 — `scripts/media_requeue.py`, крон запускает его через
  `docker exec -i vera3-media-worker python -`, имя лога прежнее; с 26.12.2026 тот же проход
  делает сам media-worker, и крон можно снять, см. [`media-worker.md`](media-worker.md)): `infra/logrotate/vera` →
  `/etc/logrotate.d/vera`, weekly ×4 + compress, `su root adm`
  (без него logrotate отказывается: `/var/log` принадлежит `root:syslog`).
- **Уборка Docker (сервис `prune`)**: висячие образы (`docker image prune -f`,
  без `-a`) — каждый час; там же `infra/prune/old_copies.sh` (см. ниже); кэш сборки
  (`builder prune -f --filter until=72h`) — раз в сутки (каждый 24-й проход цикла). Раньше оба шли раз в сутки, и диск
  успевал забиться между проходами. `system prune -a` по-прежнему запрещён:
  демон общий с aibroker/stepan2.
- **Кривая роста диска**: каждый запуск `vera3-monitor.sh` (раз в 5 минут)
  дописывает в `/var/log/vera3-monitor.log` строку
  `2026-10-13T12:00:00Z disk / used=61G avail=12G pct=85`. Раньше лог был пуст:
  алерты идут в syslog через `logger`, stdout скрипт не писал. Скорость роста:
  `grep ' disk / ' /var/log/vera3-monitor.log | awk 'NR==1||END'` — сравнить
  `used` двух строк и поделить на разницу времени. Размер лога ~30 КБ/сутки,
  ротация уже есть (`infra/logrotate/vera`, weekly ×4). Скрипт и compose
  попадают на сервер обычным деплоем (`/var/www/vera3/scripts/`, cron зовёт их
  оттуда); контейнер `prune` подхватит новую команду после `compose up -d`.
- **`shm_size: 256mb`** у postgres — Docker даёт `/dev/shm` 64 МБ, из-за чего
  `VACUUM events` падал с «could not resize shared memory segment»
  (2026-07-24). Автовакуум этим НЕ затронут — он всегда однопоточный;
  страдают ручной `VACUUM` и параллельные seq-scan'ы brain-search. Обход без
  перезапуска контейнера: `VACUUM (PARALLEL 0, ANALYZE) events`.
- Мёртвые строки в `events` (63k на 2026-07-24 после массовых UPDATE) — это
  НЕ поломка: порог автовакуума `50 + 0.2×live` ≈ 80k ещё не был достигнут.
  После разовых массовых правок статуса имеет смысл прогнать `VACUUM ANALYZE`
  руками, не дожидаясь порога.
- Разовые выгрузки (`*.csv`, `kb_*.sql`) в `/var/backups/vera/` — не часть
  схемы ротации, удалять вручную; для бэкапов есть per-project дерево.
Recovery messages on flip back to healthy.

## Runtime settings (Пульт: «Вера» → «Оповещения и очередь»)

Monitor thresholds and the backfill rate limit are editable at runtime
in the Pult, «Вера» → «Оповещения и очередь» (`studio/settings`) — no redeploy needed. Registry: `vera_shared.control.SETTINGS`.
Values live in `app_control` (same KV table as `backfill_paused`); the
Bash monitor script reads them directly via `psql` on each tick.

| Setting | Default | What it does |
|---|---|---|
| `monitor_throttle_min` | 30 min | Repeat-alert cooldown per alert key |
| `monitor_fail_streak` | 2 проверки | Сколько провалов ПОДРЯД до алерта (монитор раз в 5 мин → авария видна через ~10 мин, моргнувшая проверка молчит) |
| `monitor_ok_streak` | 3 проверки | Сколько успехов ПОДРЯД до «восстановлено» (симметрично fail_streak; без него мигающая авария давала пару сообщений на каждый скачок) |
| `monitor_tg_silence_h` | 3 ч | Окно тишины telegram до алерта «userbot отвалился» |
| `monitor_backlog_enabled` | on | Whether to alert on triage backlog size at all (turn off during a known-large backfill) |
| `office_waiting_signal` | on | Писать ли владельцу в Telegram о задачах Офиса, которые долго никто не берёт (см. `office-telegram-answers.md`) |
| `triage_backlog_warn` / `_huge` | 5000 / 10000 | Pending-event thresholds for the two backlog alert levels |
| `monitor_mem_warn_pct` / `_crit_pct` | 94 / 97 % | Пороги памяти хоста (по `MemAvailable`). До 03.09.2026 были 87/93 |
| `monitor_swap_warn_pct` | 90 % | Порог занятости подкачки — настоящий предвестник глобального OOM |
| `backfill_max_per_hour` | 0 (unlimited) | Even-tempo cap on triage+media LLM requests/hour, shared globally across all replicas — see `brain.md` |
| `cluster_label_deadline_s` | 240 с | Сколько ждать free-пул на подпись кластера графа (фоновая задача может ждать дольше интерактивных 120с) |
| `cluster_label_retries` | 2 | Повторы запроса ярлыка при таймауте, потом фолбэк «кластер N» |
| `no_provider_cooldown_min` | 30 мин | Кулдаун circuit breaker'а после «no provider available» от брокера (см. `llm-broker.md`) |
| `budget_cap_cooldown_min` | 30 мин | То же после «daily budget cap reached». Пауза-проба, не дальше ближайшей 00:00 UTC — блокировка «до полуночи» останавливала vision на 23ч при живом пуле (инцидент 31.07) |
| `graph_hub_percentile` | 99 % | Узлы со степенью выше перцентиля исключаются из кластеризации как сверх-хабы (см. `identity.md`) |

Deploy-time parameters (replicas, concurrency, batch size) are shown
read-only on the same page for reference — they require a redeploy to
change (`docker-compose.yml` / server `.env`).

## Project membership sync

`ingestor-telegram/sync_projects.py` populates `project_membership`
(migration 010) from Telegram folders + chat-name rules + Gmail account
patterns — the deterministic source of truth `brain_triage/worker.py`
uses to override the LLM's `project` guess. See `domain-model.md` for
the table shape and matching rules.

Run manually (uses the ingestor's live Telethon session):
```bash
docker exec vera3-ingestor-telegram python -m ingestor_telegram.sync_projects
```

Not on a cron yet — folder/name-rule membership changes rarely (new
project chat added, folder reorganized). Re-run by hand after either.
Safe to re-run anytime: every write is idempotent (`ON CONFLICT ...
DO UPDATE`), and `derive_people()` does a clean delete+reinsert of
`kind='person'` rows each run.

**Deploy-order caution:** the very first run after migration 010 lands
should happen *before* any triage batch executes the membership-override
UPDATE in `worker.py` — otherwise that override's third query (reset
LLM-guessed itstep/veranda to `other` for chats not yet in
`project_membership`) will wipe existing classifications on an empty
table. Safe if triage is paused (`backfill_paused=1`) while you apply
the migration and run the sync once.

## Ежемесячный отчёт бани → «Веранда и Баня»

`scripts/banya_monthly_report.sh`, root cron (сервер в UTC, 03:00 UTC = 10:00 Нячанг):

```cron
0 3,5,8 1 * * bash /var/www/vera3/scripts/banya_monthly_report.sh >> /var/log/banya-monthly-report.log 2>&1
```

1-го числа забирает с veranda.my сумму бани без кальянов за прошлый месяц
(`GET /internal/banya-month-summary`, `X-Report-Secret`) и шлёт в группу от
имени Димы через `/actions/send_message` (api.md):

    Сумма без кальянов: 120 009 500
    К выплате 24 001 900

К выплате — 20% (`App\Banya\MonthlyPayout` в veranda_my). Три запуска в день —
страховка от недоступной veranda.my; после успеха маркер
`/var/lib/banya-monthly-report/sent-YYYY-MM`, повторной отправки нет. Сбой —
алерт владельцу ботом. Проверка без отправки:
`YM=2026-09 DRY_RUN=1 bash /var/www/vera3/scripts/banya_monthly_report.sh`.
Выключить — убрать строку из crontab или очистить `TG_SEND_SECRET`.
С 30.12.2026 список `TG_SEND_ALLOWED_CHATS` больше не ограничивает отправку.

## Слияние точных дублей графа: план → проверка → применение → откат

Класс дублей и правила — `identity.md`, раздел «Точные дубли графа». Скрипт
`scripts/merge_graph_duplicates.py` запускается разово, вручную, в образе
`brain-triage` (там `vera_shared`; новый код должен быть уже задеплоен). Скрипты
и отчёты подмонтированы томами; каталог отчётов один раз: `mkdir -p
/var/lib/vera3-reports`.

```bash
cd /var/www/vera3/infra
RUN="docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts \
  -v /var/lib/vera3-reports:/reports brain-triage python /scripts/merge_graph_duplicates.py"

# 0. страховка: дамп графовых таблиц (читает, ничего не меняет)
docker exec vera3-postgres pg_dump -U vera -d vera \
  -t entities -t entity_aliases -t entity_avatars -t memberships \
  -t relationships -t identity_nodes -t merge_suggestions \
  > /var/lib/vera3-reports/graph-before-$(date +%F).sql

# 1. план — БД не меняет (режим по умолчанию)
$RUN --plan /reports/plan.json

# 2. ПРОВЕРКА ГЛАЗАМИ: каждое действие несёт reason и досье сторон (who);
#    неоднозначное лежит в действиях с action=skip — их скрипт не применяет
less /var/lib/vera3-reports/plan.json

# 3. применение; без --report скрипт откажется. Можно по одному случаю: --case 4
$RUN --apply /reports/plan.json --report /reports/rollback-$(date +%F).json

# 4. откат всего (или упавшего на середине прогона) по отчёту
$RUN --undo /reports/rollback-2026-10-03.json
```

Что полезно знать:

- **Отчёт пишется после каждого действия**, поэтому прогон, упавший на
  середине, оставляет рабочий rollback того, что успело примениться.
  Существующий отчёт скрипт не перезаписывает.
- Каждое действие — отдельная транзакция. Действие, чья сущность с момента
  плана исчезла или переименована, пропускается и попадает в `skipped` отчёта:
  план нельзя применять «по старым данным» через недели, составьте новый.
- Откат (`undo_report`) идемпотентен — откатанные записи помечены, повторный
  запуск ничего не делает. Откат возвращает удалённые сущности с прежними id;
  строки, появившиеся у keep после слияния, остаются у него.
- Проверка после применения (только SELECT): число сущностей упало ровно на
  число `drop` в применённых действиях; заглушек `tg_user_*` с чатом того же
  tg id не осталось.
- План по SELECT-выгрузке без подключения к БД (для разбора на ноутбуке):
  `--plan out.json --snapshot export.json`, формат выгрузки — `snapshot_from_dict`
  (ключи `entities`, `aliases`, `degree`, см. `identity.md`).
- **Ингесторы можно не останавливать.** Слияние берёт блокировку строк
  (`SELECT … FOR UPDATE`) keep и drop, поэтому одновременный upsert ингестора
  по ним ждёт коммита; единственный побочный эффект — предупреждение в логе,
  если ингестор успел найти уже слитый alias до коммита (сообщение не теряется,
  граф дойдёт при следующем). Если хочется чистого окна —
  `docker compose stop ingestor-telegram ingestor-gmail ingestor-slack` на
  время `--apply` и `start` после.
- **Порядок записи в отчёт:** намерение (`intent`) на диск → коммит → `done`.
  Падение между коммитом и `done` не теряет откат: `--undo` проверяет по БД,
  дошёл ли коммит.
- Случаи 3 и 4 без доказательства (миграция, `sender_id == chat_id`) попадают в
  план как `skip` с причиной — их разбирает владелец вручную.
- **Служебные ящики (случай 6)** применяются отдельно от остального плана.
  Меняются только `entities.type` и `entities.name`; связи, алиасы и события
  остаются на месте. Список — JSON `{"адрес": "имя организации"}` в каталоге
  отчётов, права 600, в репозиторий не кладётся; адреса только точные.

  ```bash
  # дамп двух таблиц и проверка, что он читается и полный
  D=/var/lib/vera3-reports/entities-before-$(date +%F).dump
  (umask 077; docker exec vera3-postgres pg_dump -U vera -d vera -Fc \
    -t entities -t entity_aliases > "$D")
  docker exec -i vera3-postgres pg_restore -a -t entities -f - < "$D" \
    | awk '/^COPY /{on=1;next} /^\\\.$/{on=0} on{n++} END{print n+0}'
  docker exec vera3-postgres psql -U vera -d vera -Atc 'select count(*) from entities'

  $RUN --plan /reports/mailboxes.json --service-mailboxes /reports/service-mailboxes.json
  jq '.actions[] | select(.case==6)' /var/lib/vera3-reports/mailboxes.json   # глазами
  $RUN --apply /reports/mailboxes.json --case 6 --report /reports/mailboxes-rollback.json
  $RUN --undo /reports/mailboxes-rollback.json                               # откат
  ```

  Прогон прервался — отчёт годен для `--undo`. Чтобы продолжить применение,
  повторите `--apply` тем же планом с НОВЫМ файлом отчёта: сделанное попадёт в
  `skipped`, остальное применится; откатывать тогда оба отчёта, сначала новый.
  Прерванный `--undo` запускается повторно тем же файлом. Если сущность правили
  после применения, откат её не трогает, печатает причину и выходит с кодом 1.

  Без `--case 6` применится весь план. Старые упоминания по имени, уже
  записанные в `event_entities`, уйдут только при пересчёте связей.
- Не запускайте `--apply` по плану, составленному до деплоя фиксов
  первопричин: ингестор успеет завести новые дубли того же класса.

## Чистка связей графа: план → проверка → применение → откат

Правила — `identity.md`, раздел «Качество связей». Скрипт
`scripts/clean_relationships.py` (рядом с `merge_graph_duplicates.py`, тот же
образ `brain-triage` и тома `/scripts`, `/reports`) запускается разово, вручную,
ПОСЛЕ деплоя кода с правилами записи — иначе rel-extract тут же допишет мусор
обратно. Связи не удаляются: `is_current = false` либо приведение к канонической
форме (`convert`).

```bash
cd /var/www/vera3/infra
RUN="docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts \n  -v /var/lib/vera3-reports:/reports brain-triage python /scripts/clean_relationships.py"

# 0. страховка: дамп таблицы связей (читает, ничего не меняет)
docker exec vera3-postgres pg_dump -U vera -d vera -t relationships \n  > /var/lib/vera3-reports/relationships-before-$(date +%F).sql

# 1. ПРОХОД soft — без модели, БД не меняет; в stdout счётчики и по 10 примеров на правило
$RUN --plan /reports/rel_plan.json

# 2. ПРОВЕРКА ГЛАЗАМИ: план содержит имена и факты — личные данные, храните вне репозитория
# 3. применение; без --report скрипт откажется, существующий отчёт не перезаписывает
$RUN --apply /reports/rel_plan.json --report /reports/rel_rollback-$(date +%F).json

# 3б. ПРОХОД canonical — только форма (канон) для ВСЕХ текущих, включая одиночные имена;
#     модель не нужна. Тот же цикл: --plan, глазами, --apply с --report, --undo.
$RUN --phase canonical --plan /reports/rel_canonical.json
$RUN --apply /reports/rel_canonical.json --report /reports/rel_rollback-canonical-$(date +%F).json

# 4. ПРОХОД verify — одиночные имена судит модель (нужны БД и брокер; запускать на
#    сервере, не на ноутбуке). Сначала пробная партия:
$RUN --phase verify --plan /reports/rel_verify.json --limit 50
less /var/lib/vera3-reports/rel_verify.json        # вердикт и цитата у каждой связи
# затем полный прогон (уже вынесенные вердикты берутся из rel_verify.verdicts.jsonl)
$RUN --phase verify --plan /reports/rel_verify.json
$RUN --apply /reports/rel_verify.json --report /reports/rel_rollback-verify-$(date +%F).json

# 5. откат по отчёту
$RUN --undo /reports/rel_rollback-2026-10-03.json
```

- **Порядок:** сначала soft, применить, и только потом verify — он берёт связи,
  оставшиеся после soft. Verify ходит в брокер: общий пул, поэтому начните с
  `--limit`, смотрите стоимость (`stats.cost_usd` в плане и строки
  `rel_verify … cost_usd` в логе); параллелизм по умолчанию 4
  (`--concurrency`). Брейкер сбоя брокера отвечает мгновенно: такие связи
  попадают в `stats.unverified` и не гасятся — повторите прогон позже.
- Автор сообщения для проверки факта вычисляется из события (`event_source`,
  `event_meta` в срезе); `EXPORT_SQL` отдаёт для этого ключи авторства и алиасы
  концов. Скрытое или пропавшее событие и текст без единого конца — `unverified`.
- **Verify-план:** `retire` (правило `weak_name`) только для «no»;
  `skip` (`weak_name_verified`) для «yes» (с цитатой) и «unclear». Применять можно
  частями — действие по строке, изменившейся после плана, пропускается.
- **Пары с устоявшимся общением verify не судит** (с 04.10.2026): связь, чья пара
  (`established_pairs`) имеет ≈8+ дней контакта по `pair_stats`, попадает в план
  `skip` с правилом `pair_established` и не стоит вызова брокера; число — в
  `stats.established`. Нужна заполненная `pair_stats` (накат 040, см. «Связь как
  пара» ниже); `--refresh-pair-stats` пересоберёт её перед проходом. Без таблицы
  освобождать нечего, и verify идёт по всем кандидатам как раньше.
- Правила soft-плана (счётчики в `counts`): `fact_mismatch` и прочие причины
  `relationship_reject_reason` (одиночное имя здесь не гасится); `symmetric_duplicate`,
  `inverse_duplicate`, `contradiction`; `convert_inverse` (одиночная
  `reports_to` / `child_of` переписывается в `boss_of` / `parent_of`);
  `convert_blocked` (каноническая тройка уже занята погашенной строкой —
  оставлено как есть, `action=skip`).
- Связи без события-источника (`derived_from_event_id IS NULL`, заведены руками)
  по правилам извлечения не судятся; при конфликте ручная побеждает.
- Отчёт с намерениями пачки (по 200) пишется на диск с fsync ДО коммита.
  `--undo` возвращает только строки, чьё состояние всё ещё равно «после»;
  повторный запуск идемпотентен.
- Строка, изменившаяся после составления плана, пропускается (`skipped`):
  устаревший план применять нельзя, составьте новый.
- План по SELECT-выгрузке без подключения к БД: `--plan out.json --snapshot
  export.json`. Выгрузку делает `EXPORT_SQL` из
  `vera_shared/graph/rel_cleanup_snapshot.py`
  (`psql -At -v owner=<OWNER_TELEGRAM_ID> -f export.sql`, только SELECT).

## Secrets

Server `.env` at `/var/www/vera3/infra/.env` (mode 600):

| Var | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | postgres root; обязателен: compose пишет `${POSTGRES_PASSWORD:?...}`, дефолта `vera` больше нет, без него `docker compose` не стартует |
| `TOKEN_SECRET` | signature of session cookies; also Fernet for saved tokens until `TOKEN_STORAGE_KEY` is set (no `tokens` table) |
| `TOKEN_STORAGE_KEY` / `TOKEN_STORAGE_KEY_READ` | separate key of saved tokens, `<version>:<secret>`; empty = `TOKEN_SECRET`. Enable only in the order of [security.md](security.md#encryption-key-rotation) |
| `INTERNAL_SECRET` | `X-Internal-Secret` для gateway, brain-search и tools-сервера юзербота; обязан быть у каждого, кто их зовёт, в том числе у дашборда (без него «Спросить Веру» отвечала 502, 03.10.2026; держит `test_compose_internal_secret.py`) |
| `OWNER_TELEGRAM_ID` | `169510539` |
| `TELEGRAM_BOT_TOKEN` / `_USERNAME` | `@Dimondra_Ai_Bot`; `TOKEN_SECRET` и `TELEGRAM_BOT_TOKEN` в compose тоже через `:?` - пустое значение роняет запуск |
| `TELEGRAM_API_ID` / `_HASH` / `_PHONE` | Telethon MTProto |
| `GMAIL_CLIENT_ID` / `_SECRET` | OAuth app |
| `BROKER_URL` | `https://aib.zapleo.com` |
| `BROKER_PROJECT_KEY` | one-shot from broker `/admin/projects` |
| `VERA_DAILY_GLOBAL_CAP_USD` | daily LLM spend for the monitor alert (sent at 90%); no service stops at it |
| `TG_SEND_SECRET` | `X-Send-Secret` для `/actions/send_message` (отправка от имени Димы); пусто = выключено |
| `TG_SEND_ALLOWED_CHATS` | устаревшая переменная, с 30.12.2026 не применяется |
| `BANYA_REPORT_SECRET` | `X-Report-Secret` к `veranda.my/internal/banya-month-summary` (тот же ключ в .env veranda) |
| `BANYA_REPORT_CHAT_ID` | куда слать отчёт бани: `-1003799072880` («Веранда и Баня») |

## Миграции: учёт и дрейф

Удаление устаревшего удержания карточек миграцией 163 выполняется после обновления
всех служб: сначала код без зависимости от колонки, затем штатный накат отложенной
миграции. Дата отсрочки и порядок отката описаны в
[порядке удаления удержания после восстановления](agent-room.md#удаление-удержания-после-восстановления-миграция-162).

Миграции накатывает **выкладка**: после скачивания образов и до подмены контейнеров
`scripts/apply_pending_migrations.sh` берёт все файлы, которых нет в `schema_migrations`
(таблица — миграция 021), и катит их по порядку имён через `scripts/apply_migration.sh`. Тот
отказывается применять дважды и сам пишет строку в учёт. Руками он работает по-прежнему.

| В файле | Что делает выкладка |
|---|---|
| ничего особенного | накатывает |
| `-- deferred-until: ГГГГ-ММ-ДД` | пропускает с сообщением до этой даты включительно; после даты — обычная миграция, накатит сама |
| удаление данных: `DROP TABLE/COLUMN/SCHEMA/TYPE/EXTENSION/SEQUENCE`, `DROP … CASCADE`, `TRUNCATE`, `DELETE`, `MERGE … DELETE`, `DETACH PARTITION`, `UPDATE` без `WHERE` или с `WHERE true` | нужна метка `-- destructive-ok: причина` |
| ломает прошлую версию кода: `RENAME`, `SET SCHEMA`, смена типа, `SET NOT NULL`, `ADD COLUMN … NOT NULL` без значения, новый `CHECK`, `UNIQUE` или уникальный индекс, `DROP FUNCTION`, `DROP VIEW` без замены | нужна метка `-- breaks-previous-ok: причина` |

Нет метки или причины в ней — выкладка останавливается, не накатив **ни одной** миграции, старая
версия работает. `destructive-ok` ставьте, когда предыдущая версия кода без этих данных работает,
`breaks-previous-ok` — когда она переживёт изменение: автовозврат вернёт её на новую схему
([откат](#откат-одна-команда)).

Команды ищет `scripts/migration_scan.py`: убирает комментарии и строки, затем разбирает код, тела
функций и динамический `EXECUTE`. Триггеру с `DELETE` внутри тоже нужна метка. Временные таблицы,
созданные выше в том же файле, метки не требуют. Новые ограничения таблицы, созданной в этом же файле,
тоже: прошлый код её не знает. Расширение списка в `CHECK` (снять и поставить заново) сканер от сужения
не отличает, поэтому метка нужна и ему. `UPDATE … WHERE id > 0` он не остановит: от такой ошибки
защищает [копия базы](#копия-перед-миграциями). Что нужно вашему файлу:
`python3 vera3/scripts/migration_scan.py <файл>`.

Обычный накат ждёт замок таблицы 5 секунд (`MIGRATION_LOCK_TIMEOUT` или `SET` в файле): за ожидающим
DDL встала бы в очередь вся работа с таблицей. Не дождался — код ошибки `55P03`, выкладка остановлена:
запустите её ещё раз, когда таблица освободится. Файл, где только `CREATE INDEX CONCURRENTLY`, ждёт
5 минут (`MIGRATION_INDEX_LOCK_TIMEOUT`): чтение и запись он не держит. Свой короткий `lock_timeout` в
такой файл не пишите, он сорвёт построение. `statement_timeout` снят, сроки из `db/engine.py` на psql не
действуют. Многочасовой накат в выкладку не ставьте: у работы на сервере 40 минут. Ему `deferred-until` и ручной
запуск в своё окно.

#### Копия перед миграциями

`scripts/pre_migration_backup.sh` зовётся после скачивания образов, до первой миграции. Копия пишется
непосредственно в `/mnt/vera-nas-backup/contabo-direct/vera/predeploy` через уже установленный
`vera-nas-backup-ready` (точный SMB mount с шифрованием). Временный каталог и финальная копия находятся
на том же mount: локального fallback нет. Копия принята, если `pg_dump` не упал, файл не пуст,
`pg_restore -l` видит таблицу учёта, полный `pg_restore -f /dev/null` прочитал файл до конца и
SHA256 прочитанных байтов с NAS совпал с SHA исходного потока. Только после этого одним переименованием
публикуется новый каталог с `vera-pre-migration-<UTC>-<pid>.dump`, `.sha256` и `COMPLETE`.
Иначе код 24: ни одна миграция не запущена, старая версия работает.

- Успешная копия всегда новая, независимо от ночного расписания. Общий lock
  `/run/vera-direct-nas-backup.lock` не даёт запускать несколько прямых копий одновременно.
- Прежние готовые копии, незавершённые следы прошлых запусков и исторический локальный архив
  `/var/backups/vera-adhoc` не удаляются при накате; старый `pre_migration_prune.sh` больше
  не вызывается автоматически. При ошибке удаляется только собственный временный каталог,
  если точный mount всё ещё доступен.
- Место проверяется на NAS перед копией: размер таблиц плюс 2 ГБ (`PRE_MIGRATION_RESERVE_GB`).
  Не хватает места или пропал mount — код 24, без локальной копии.
- Данных `event_embeddings` в копии нет, если ни один накатываемый файл эту таблицу не упоминает;
  если упоминает, эти данные включены. Это отличается от обычного ночного дампа.
- Перед ручным накатом: `bash /var/www/vera3/scripts/pre_migration_backup.sh <файл.sql>`.
- **Срок выкладки:** перед выпуском прямого режима подтвердить время полного чтения/проверки
  на реальном NAS и согласовать `PRE_MIGRATION_TIMEOUT_S`, общий `DEPLOY_DEADLINE_S` и CI.
  Нынешние 10/40/55 минут нельзя считать достаточными автоматически; при превышении срока
  миграции по-прежнему не запускаются.

**Восстановить.** Всё, что записано после копии, в неё не вошло: старая версия работала и во время
наката. Испорчена одна таблица — верните только её. Базу целиком — в новую, испорченную не удаляя.
Сначала `rollback_release.sh`, если новый код уже работает. Замок выкладки держите до конца:

```bash
exec 9>/var/lock/vera3-deploy.lock; flock -n 9 || echo "идёт выкладка, подождите"
# Для новой копии используйте путь каталога из журнала, содержащий COMPLETE.
cd /mnt/vera-nas-backup/contabo-direct/vera/predeploy/vera-pre-migration-…
test -f COMPLETE && C=vera-pre-migration-….dump && sha256sum -c "$C.sha256"
P="docker exec -i vera3-postgres"

# одна таблица: в отдельную базу, дальше сравнить и перенести строки
$P createdb -U vera vera_restore && $P pg_restore --exit-on-error -U vera -d vera_restore < "$C"

# вся база: остановить всё, кроме postgres, и поменять базы местами
cd /var/www/vera3/infra && docker compose stop $(docker compose config --services | grep -vx postgres)
# в копии нет данных event_embeddings: взять их из старой базы, пока она под рукой
$P sh -c 'pg_dump -U vera -d vera -a -t event_embeddings | psql -X -q -v ON_ERROR_STOP=1 -U vera -d vera_restore' > /dev/null
$P psql -U vera -d postgres -v ON_ERROR_STOP=1 -c 'ALTER DATABASE vera RENAME TO vera_broken' -c 'ALTER DATABASE vera_restore RENAME TO vera'
docker compose up -d --no-build && VERA3_DEPLOY_LOCK_HELD=1 bash deploy.sh --verify-only
```

Перенос `event_embeddings` не прошёл (внешний ключ на новые события, испорчена сама таблица) — оставьте её
пустой, строки пересчитает реэмбеддинг. Настройки и права самой базы (`ALTER DATABASE … SET`,
`GRANT … ON DATABASE`) `pg_restore` не возвращает, повторите их. Миграция, которая испортила данные, осталась в `master`: исправьте её до следующей
выкладки, иначе она накатится снова. `vera_broken` удаляйте после решения владельца. Сам порядок
проверяет `test_apply_pending_pg.py` на маленькой базе.

Файл накатывается **только под своим настоящим именем**: версия в учёте — это
имя файла, и скрипт отказывается работать с именем, которого нет в
`infra/migrations`. Копировать файл на сервер можно, но под тем же именем,
что в репозитории. Почему это правило появилось и как учёт разошёлся с базой
в сентябре 2026 — [history/2026-09-13-migrations-drift.md](history/2026-09-13-migrations-drift.md).

**Почему раньше катили руками и что изменилось (25.12.2026).** Боялись DDL с блокировкой на
горячей таблице и миграции, упавшей посреди выкладки. На деле ручной шаг забывали: код пакета #602
вышел раньше своей миграции 128. Теперь блокировку ограничивает `lock_timeout`, а сбой наката
случается до подмены контейнеров, и работает старая версия.

Расхождение видно в двух местах:

1. **Монитор, проверка 12** (`migrations_drift`): `scripts/check_migrations.sh`
   сверяет файлы `infra/migrations/*.sql` с `schema_migrations`. Алерт по
   обычной streak-логике, throttle 720 мин — долг, а не авария минуты, но
   напоминает дважды в сутки, пока не закрыт. Уходит координатору в Офис, а не
   владельцу (`monitor-notifications.md`).
   Намеренно отложенная миграция (код уже выкачен, накат позже по регламенту)
   помечается в своём файле строкой `-- deferred-until: ГГГГ-ММ-ДД` — до этой даты
   включительно она не тревога (`deferred_until` в `check_migrations.sh`), после —
   обычное расхождение. Так 04.10.2026 перестали приходить алерты про 039.
2. **Выкладка** (`verify_migrations` в `infra/deploy_verify.sh`). `check_migrations.sh` различает два
   случая: код 1 — миграция не накатана или учёт не читается, выкладка не принята; код 3 — в учёте
   есть версия, которой нет в репозитории (так бывает после отката), только предупреждение.

Цепочку целиком проверяет `tests/integration/test_migration_chain_pg.py`: пустая база, схема до 002
(`tests/integration/schema_before_002.sql` и `infra/sql/graph_substrate.sql`), все миграции по порядку,
затем сравнение таблиц, колонок, типов и `NOT NULL` с ORM. Законные расхождения перечислены в самом
тесте с причиной. Индексы, триггеры и значения по умолчанию он не сравнивает.

Для незаписанной миграции проверка дёшево смотрит объекты, которые та создаёт
через `IF NOT EXISTS` (индекс, таблица, расширение, колонка), и пишет одно из:
`объекты есть (N из N), но в учёт не записана` / `применена частично` /
`не применена`. VIEW, DROP и данные не проверяются — такая миграция
называется `не записана в учёт (объекты автоматически не проверяются)`.
В учёт проверка **ничего не пишет**: «объекты есть» ещё не значит «миграция
выполнена целиком», это решает человек. Отдельно ловится строка в учёте без
файла (переименование) и нечитаемый учёт — лежащий postgres не выглядит как
«расхождений нет».

Проверить без побочных эффектов: `vera3-monitor.sh --check-migrations`
(тест `tests/unit/test_monitor_migrations.py` воспроизводит состояние 13.09 на
подставном psql).

**CONCURRENTLY.** Индекс на большой горячей таблице — `CREATE INDEX
CONCURRENTLY` без `BEGIN/COMMIT` (в транзакции он запрещён; `apply_migration.sh`
шлёт файл в psql без `-1`, команды идут по одной). 029 переписана так до
наката. Ловушка: упавшее построение оставляет индекс INVALID, и `IF NOT EXISTS` при повторе его молча
пропустит. Поэтому `apply_migration.sh` смотрит `pg_index.indisvalid` **до** наката: недостроенный
индекс этой же миграции убирает и строит заново, так что сорванный накат достаточно повторить. Чужой
невалидный индекс останавливает накат до первой команды: проверьте, не строит ли его кто-то сейчас,
затем удалите `DROP INDEX CONCURRENTLY` (тест `test_apply_migration.py`).

Ограничение сверки: `check_migrations.sh` находит объекты только по
неквалифицированным именам без кавычек. Объект `public.x` или `"X"` не будет
посчитан — проверка занизит «есть N из M», но не объявит миграцию
применённой. Имена в миграциях писать без схемы и кавычек.

## Ретенция usage_log

`usage_log` растёт на строку с **каждого** LLM-вызова
(`broker_usage._log_usage`) и до 2026-09-01 не чистилась ничем — политики
хранения в репозитории не было вообще. При 10-14 тыс. триажей в час это
сотни тысяч строк в сутки.

Дашборд при этом считал по ней агрегат без `WHERE`, то есть полным сканом
всей накопленной истории, на каждое обновление кэша (TTL 60 c, плюс поллинг
`/_progress` раз в 30 c, пока страница открыта). Теперь запрос ограничен
окном в 30 дней — самый широкий `FILTER` там и был `:month`, поэтому цифры
не изменились — а под окно добавлен `ix_usage_created_at` (миграция 029).
Существующие индексы не годились: `ix_usage_provider_date` ведёт с
`provider`, `ix_usage_event` — с `event_id`.

Чистка — отдельным крон-скриптом, не миграцией (удаление по времени
неидемпотентно и держало бы блокировку):

```cron
40 4 * * * docker exec -i vera3-postgres psql -qU vera -d vera < /var/www/vera3/scripts/prune_usage_log.sql >> /var/log/vera-usage-prune.log 2>&1
```

Признак живой чистки — её лог (`/var/log/vera-usage-prune.log`), а не
отсутствие старых строк. Почему: [history/2026-09-04-usage-log-cron-missing.md](history/2026-09-04-usage-log-cron-missing.md).

Время 40 минут, а не 15: в `15 4` уже стоит `aibroker-prune-jobs.sh`, а обе
задачи ходят в один демон и в соседние базы.

Срок — 90 дней, правится одним числом в самом скрипте. Удаляет порциями по
50 тыс. с `COMMIT` в цикле, поэтому не держит долгую блокировку и не раздувает
WAL; на пустом хвосте выходит с первой итерации.

### mcp_request_log: срок 30 дней и миграция 052

Тот же скрипт чистит и `mcp_request_log` (журнал запросов сервиса mcp, см.
`mcp-claude.md`) — вторым блоком, порциями по 50 тыс., срок 30 дней. Крон-строка
не меняется. **Миграцию `052_mcp_request_log.sql` нужно накатить ДО деплоя**
(`scripts/apply_migration.sh`): без таблицы запись журнала молча не проходит —
в логе раз в минуту `mcp_request_log persist failed`, ответы клиентам не страдают.
То же относится к `143_mcp_request_log_path.sql` (колонка `path`): сначала миграция, потом код.

## Падающие systemd-юниты

Монитор следит за контейнерами, а не за systemd-юнитами, поэтому падающий
юнит для него невидим. Признак — растущий лог без ротации и
`systemctl list-units --all | grep activating`. Случай, после которого это
записано: [history/2026-09-04-vera-backfill-dead-unit.md](history/2026-09-04-vera-backfill-dead-unit.md).

## pgvector: накат и откат

Что и почему — `brain.md`, «Эмбеддинги: pgvector и смысловой поиск». Здесь
только порядок. Каждый шаг обратим, код работает в любой промежуточной
точке (без колонки/индекса — прежний поиск). Оценки — по замерам 2026-09-13
(444 тыс. строк, pgvector 0.8.2, `mem_limit` postgres 768m, 4 vCPU).

Обозначения: `PSQL='docker exec -i vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1'`,
`BF='docker exec -i vera3-brain-search python - '` с
`< /var/www/vera3/scripts/backfill_pgvector.py` в конце команды.

0. **Проверки.** `SELECT extversion FROM pg_extension WHERE extname='vector'`
   ≥ 0.8 (iterative scan); `df -h /` — нужно ≥ 3 ГБ; свежий ночной бэкап.
1. **Деплой кода** обычным пушем — ДО миграции. Старый код, увидев колонку
   после рестарта, сравнивал бы halfvec с `CAST(:q AS vector)`.
2. **Миграция 030.** `docker exec -i -e PGOPTIONS='-c lock_timeout=5s' vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 < infra/migrations/030_event_embeddings_pgvector.sql`.
   Nullable-колонка без DEFAULT и `SET STORAGE` — только каталог, < 1 с, но
   берут ACCESS EXCLUSIVE: `lock_timeout` не даст повиснуть за долгой
   транзакцией и заблокировать всех за собой (упало — повторить).
   Откат: `ALTER TABLE event_embeddings DROP COLUMN embedding_vec;
   DELETE FROM schema_migrations WHERE version='030_event_embeddings_pgvector';`
3. **Рестарт** `vera3-gateway vera3-brain-triage-1 vera3-brain-triage-2
   vera3-brain-search` — «колонка есть» кэшируется на процесс; до рестарта
   триаж пишет только JSONB (исторически; JSONB снят 038/039).
4. **Бэкфил** в фоне: `nohup sh -c 'docker exec -i vera3-brain-search python - --batch 1000 < /var/www/vera3/scripts/backfill_pgvector.py' >> /var/log/vera-backfill-pgvector.log 2>&1 &`.
   Чтение+разбор на проде ~1800 строк/с, с записью и паузой 0.2 с между
   порциями ожидаемо **10–20 мин**. Память — порция 1000 строк, в пределах
   shared_buffers. Диск: heap таблицы +~1 ГБ (строки ~2.1 КБ в строке,
   PLAIN), WAL временно до `max_wal_size` 1 ГБ; старые версии строк —
   автовакуум, после окончания желательно `VACUUM (PARALLEL 0, ANALYZE)
   event_embeddings`. Прервался — запустить снова, продолжит. Итог —
   `$BF --status`: `remaining` 0, `unfillable` ~2496 (JSON null — норма).
   Ночной дамп станет больше на ~1 ГБ (float16 почти не сжимается).
   Откат: как в шаге 2 (DROP COLUMN — каталог; место вернёт только
   VACUUM FULL в окно обслуживания).
5. **Индекс:** `$BF --index`. HNSW по битам, `CONCURRENTLY` — запись не
   блокируется, но ждёт завершения старых транзакций. Ожидаемо **5–15 мин**
   (два прохода по таблице + вставка 444 тыс. узлов, один воркер),
   `maintenance_work_mem` 192 МБ → пик контейнера ~600 МБ из 768 — смотреть
   `docker stats vera3-postgres`; NOTICE «graph no longer fits» значит только
   «медленнее». Размер ~0.2 ГБ (`--status`). Прерванная постройка
   оставляет невалидный индекс — повторный `--index` его пересоздаст.
   Откат: `DROP INDEX CONCURRENTLY ix_event_embeddings_vec_bq`.
6. **Проверка качества:** `$BF --recall 30` — точный перебор ~1 ГБ на
   запрос, **1–5 мин**. Приёмка: recall@10 ≥ 0.90. Ниже — не включать,
   принести цифру на разбор (варианты — в brain.md). Плюс `EXPLAIN` без
   исполнения: `BEGIN; SELECT set_config('hnsw.ef_search','1000',true);
   EXPLAIN SELECT event_id FROM event_embeddings ee WHERE ee.embedding_vec IS
   NOT NULL ORDER BY (binary_quantize(ee.embedding_vec)::bit(1024)) <~>
   (SELECT binary_quantize(embedding_vec)::bit(1024) FROM event_embeddings
   WHERE embedding_vec IS NOT NULL LIMIT 1) LIMIT 1000; ROLLBACK;` — должно
   быть `Index Scan using ix_event_embeddings_vec_bq`.
7. **Включение:** `docker restart vera3-brain-search`; в логе
   «ANN-индекс доступен», на запросах — `retrieval=fts+ann: N → M`.
   Откат: `DROP INDEX CONCURRENTLY …` **и** рестарт brain-search (без
   рестарта процесс помнит «индекс есть» и гнал бы seq scan по всему корпусу).
   Если рестарт забыт, поиск не ложится: смысловой шаг идёт в точке
   сохранения с `statement_timeout` на транзакцию
   (`vectors.ANN_STATEMENT_TIMEOUT_MS`, 8 с) и при таймауте пропускается —
   выдача остаётся полнотекстовой, в логе `ann: смысловой шаг пропущен`.
8. `DROP COLUMN embedding` (JSONB) — выполнено миграциями 038/039, см.
   «Снятие JSONB-эмбеддингов» ниже.

## Снятие JSONB-эмбеддингов: 038, 039, VACUUM FULL

Что и почему — `brain.md`, «Эмбеддинги: pgvector». Старая колонка
`event_embeddings.embedding` (JSONB) снимается в три шага; код после релиза её
не читает и не пишет. Замер 2026-10-03: 471 184 строки, таблица 5003 МБ (heap
1240, индексы 211 вместе с HNSW 189, остальное ~3.5 ГБ — TOAST JSONB);
`embedding_vec IS NULL` у 2484 строк, все JSON `null`, чужой размерности нет;
диск 43/75 ГБ; `pg_repack` в образе нет (pgvector 0.8.2 единственное
расширение), PG 16.14.

Обозначения: `PSQL='docker exec -i vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1'`.

0. **Проверки.** `df -h /` свободно ≥ 10 ГБ; свежий ночной бэкап.
   **Бэкап JSONB перед снятием** (ночной дамп `event_embeddings` исключает, поэтому
   отдельно, вне корня NAS-синхронизации `/var/backups/vera`):
   `mkdir -p /var/backups/vera-adhoc && docker exec vera3-postgres pg_dump -U vera -d vera -t event_embeddings -Fc -Z 6 > /var/backups/vera-adhoc/event_embeddings-pre039-$(date +%F).dump`
   и `ls -lh` (оценка 1.5–2.5 ГБ, 3–6 мин; поверх этого `pg_restore -l` для
   проверки читаемости). Восстановление — `pg_restore -c -t event_embeddings`.
1. **Миграция 038** (мгновенно, ACCESS EXCLUSIVE на миллисекунды под
   `lock_timeout` 5 с): `scripts/apply_migration.sh infra/migrations/038_event_embeddings_jsonb_nullable.sql`.
   Старый код продолжает работать. **Обязательно ДО пуша нового кода**: проверить
   `SELECT 1 FROM schema_migrations WHERE version='038_event_embeddings_jsonb_nullable'`.
   Без 038 новый INSERT без JSONB падает на NOT NULL; факт из `remember` при этом
   не теряется (вектор пишется в отдельной точке сохранения, `_write_vector`), а
   события без вектора доэмбеддит reembed, но окно лучше не открывать вовсе.
2. **Релиз кода** обычным пушем в `master`. Не раньше, чем вся флотилия
   (gateway, brain-search, brain-triage-1/2, mcp) работает на новом образе:
   `docker ps --format '{{.Names}} {{.Image}}'`.
3. **Сутки наблюдения.** `SELECT count(*) FROM event_embeddings WHERE
   embedding_vec IS NULL` не растёт (должно быть ~2484 и неподвижно); в логах
   brain-search нет «event_embeddings недоступна». Откат до 039: `ALTER TABLE
   event_embeddings ALTER COLUMN embedding SET NOT NULL` невозможен, пока есть
   строки с NULL, обычно откат — вернуть образ, 038 вреда не делает.
4. **Миграция 039** (минуты, без долгой блокировки записи):
   `scripts/apply_migration.sh infra/migrations/039_drop_event_embeddings_jsonb.sql`.
   Внутри: предохранитель (> 10000 строк без вектора → стоп), `CHECK (embedding_vec
   IS NOT NULL) NOT VALID`, `DELETE` 2484 строк, `VALIDATE CONSTRAINT` (скан
   1.2 ГБ, 1–3 мин, запись идёт), `SET NOT NULL` без скана по проверенному CHECK,
   `DROP COLUMN` (каталог). Короткие ACCESS EXCLUSIVE под `lock_timeout` 5 с;
   упало на таймауте — повторить, файл идемпотентен. Удалённые строки
   доэмбеддит цикл reembed brain-triage: 100 событий за цикл, старые «дыры» идут
   хвостовым окном (`reembed.py`), так что полный проход занимает часы, а не
   минуты. Следить: `SELECT count(*) FROM events e WHERE triage_status='done'
   AND content_text<>'' AND NOT EXISTS (SELECT 1 FROM event_embeddings m WHERE
   m.event_id=e.id)` убывает.
5. **Возврат места: `VACUUM FULL`.** DROP COLUMN диск не освобождает: ~3.5 ГБ
   лежит в TOAST до перезаписи. Окно ночью (Джакарта спит, ~20:00 UTC):
   - Что произойдёт: ACCESS EXCLUSIVE на `event_embeddings` на всё время,
     перезапись heap (~1.2 ГБ, 1–3 мин) и пересборка индексов, главный из них
     HNSW 189 МБ — 5–15 мин (как в шаге 5 pgvector). Итого **10–20 мин**
     недоступности таблицы. Нужно свободного места ≈ размер новой таблицы с
     индексами ≈ 1.5 ГБ + WAL: при 30 ГБ свободно запас большой. Итог: таблица
     5003 МБ → ~1.5 ГБ, возврат ~3.5 ГБ.
   - Перед: `docker stop vera3-brain-triage-1 vera3-brain-triage-2` (иначе
     записи встанут в очередь на блокировке; пауза безопасна, события ждут
     в `pending`). Остановка триажа **обязательна**; brain-search можно не
     останавливать — поиск деградирует до полнотекста (см. ниже), но `remember`
     в gateway/MCP и счётчики дашборда будут ждать конца VACUUM.
   - `docker exec vera3-postgres psql -U vera -d vera -c "SET maintenance_work_mem='192MB'; SET max_parallel_maintenance_workers=0; VACUUM (FULL, ANALYZE, VERBOSE) event_embeddings"`
     в `tmux`/`nohup`, не в голом ssh. Контейнер на 768m: смотреть `docker stats`.
   - После: `docker start vera3-brain-triage-1 vera3-brain-triage-2`;
     `SELECT pg_size_pretty(pg_total_relation_size('event_embeddings'))`;
     `ix_event_embeddings_vec_bq` валиден (`backfill_pgvector.py --status`);
     `df -h /`.
   - Если brain-search НЕ остановлен: поиск не виснет. Запрос с JOIN по таблице
     обрывается по `lock_timeout` 3 с, поиск идёт на полнотексте без вектора
     (`retrieval: event_embeddings недоступна`), а ANN-шаг ещё и под
     `statement_timeout` 8 с. Кто висит до конца блокировки: `remember` в
     gateway, счётчики дашборда (`COUNT(*) FROM event_embeddings`), триаж
     (поэтому его стопим).
   - Дешевле варианта нет: `pg_repack` не установлен, а установка расширения в
     образ ради одного раза хуже окна. Альтернатива без долгой блокировки —
     `CREATE TABLE event_embeddings_new (LIKE event_embeddings INCLUDING ALL)`,
     копия порциями, дозапись дельты и `RENAME` в короткой транзакции плюс
     пересоздание FK/индексов вручную; сложнее и рискованнее при таблице,
     которая перестраивается за 15 минут, поэтому не выбрана.
   - Откат невозможен после DROP COLUMN, кроме восстановления из дампа шага 0.

## Многоязычный полнотекст: накат 031

Что и почему — `brain.md`, «Полнотекст на нескольких языках». Порядок
**обратный** pgvector: сначала индекс, потом код. Новый код ищет
`russian OR indonesian`; без второго индекса вся FTS-выборка уходит в
parallel seq scan (замер 13.09: 7.7 с на одну конфигурацию против 3.5 с по
индексу).

0. **Проверки.** `df -h /` — нужно ≥ 1 ГБ (индекс ~150 МБ + WAL);
   `SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid` — пусто
   (иначе `apply_migration.sh` откажется писать учёт по чужой причине).
1. **Миграция:** `scripts/apply_migration.sh infra/migrations/031_events_fts_multilingual.sql`.
   `ix_events_fts_russian` уже есть — no-op. `ix_events_fts_indonesian` —
   `CONCURRENTLY`, запись в `events` не блокируется, ждёт старых транзакций
   (длинная транзакция триажа задержит старт — это не зависание).
   Оценка: to_tsvector на 445 тыс. строк ~1 мин CPU на проход, два прохода
   + сортировка GIN при `maintenance_work_mem` 64 МБ (сливает на диск, в
   `mem_limit` 768m укладывается) — **3–10 мин**. Размер ~150 МБ
   (`SELECT pg_size_pretty(pg_relation_size('ix_events_fts_indonesian'))`).
   Поток NOTICE «word is too long to be indexed» — норма (base64 в письмах).
   Упало/прервано → `DROP INDEX CONCURRENTLY IF EXISTS ix_events_fts_indonesian`
   и шаг 1 заново.
2. **Проверка плана** (только чтение): `BEGIN READ ONLY; EXPLAIN SELECT id
   FROM events WHERE (to_tsvector('russian', content_text) @@
   to_tsquery('russian','pembayaran:*') OR to_tsvector('indonesian',
   content_text) @@ to_tsquery('indonesian','pembayaran:*')); ROLLBACK;` —
   ожидается `BitmapOr` над `Bitmap Index Scan on ix_events_fts_russian` и
   `… ix_events_fts_indonesian`, не `Seq Scan`.
3. **Деплой кода** обычным мерджем. Рестарт не нужен сверх деплоя.
   Откат кода — revert; откат индекса — `DROP INDEX CONCURRENTLY
   ix_events_fts_indonesian` и `DELETE FROM schema_migrations WHERE
   version='031_events_fts_multilingual'`, **только после** отката кода.

## Куски длинных событий (032): накат

Что и почему — `brain.md`, «Длинные тексты». Номер 031 зарезервирован под
многоязычный FTS (параллельная ветка); 032 от 031 не зависит, от 030 —
только расширением `vector` (повторено в самой миграции).

1. **Деплой кода** обычным пушем. Без таблицы код работает как раньше; потолок
   входа 32 тыс. включается сразу — новые письма/сессии уже не теряют хвост.
2. **Миграция:** `docker exec -i -e PGOPTIONS='-c lock_timeout=5s' vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 < infra/migrations/032_event_chunk_embeddings.sql`.
   Новая пустая таблица + индекс на пустой таблице — < 1 с; блокировка
   на `events` — только SHARE ROW EXCLUSIVE под внешний ключ, мгновенно.
3. **Рестарт** `vera3-brain-triage-1 vera3-brain-triage-2 vera3-brain-search` —
   наличие таблицы и индекса кэшируется на процесс. В логе триажа
   «куски длинных событий доступны».
4. **Опционально, бэкфил:** `docker exec -i vera3-brain-triage-1 python - --estimate < /var/www/vera3/scripts/backfill_chunks.py`
   (ожидаемо ~1.7 тыс. событий, ~10 тыс. кусков, ~5 млн токенов), затем без
   `--estimate` в фоне через `nohup`. Перезапуск безопасен. Расход идёт из
   того же пула ключей voyage, что и триаж.
5. **Проверка:** `SELECT COUNT(DISTINCT event_id), COUNT(*),
   pg_size_pretty(pg_total_relation_size('event_chunk_embeddings')) FROM
   event_chunk_embeddings`; на поиске — отсутствие `ann: смысловой шаг пропущен`.

Откат: `DROP TABLE event_chunk_embeddings; DELETE FROM schema_migrations
WHERE version='032_event_chunk_embeddings';` **и** рестарт brain-search и
brain-triage (иначе процессы по кэшу обращаются к таблице: поиск пропустит
смысловой шаг по таймауту/ошибке в точке сохранения, триаж залогирует
отказ записи кусков). Потолок 32 тыс. откатывается только кодом.
Таблица воспроизводима из `events` — в ночной дамп её можно не брать
(`VERA_EXCLUDE`), но при ~25 МБ это не срочно.

## Backup

Ночной cron `30 3 * * * /usr/local/bin/vera-backup.sh` (исходник —
`vera3/scripts/vera-backup.sh`, ставится вручную). Раскладка —
**пер-проектная**, сервер держит только короткий буфер, длинная история
живёт на Synology NAS:

Бэкапим только НЕвоспроизводимое: код приходит из git, а `event_embeddings`
(3.6 ГБ, 66% БД) пересчитываются из `events` через брокер — их данные
исключаются из **всех** vera-дампов (`VERA_EXCLUDE`, дефолт
`event_embeddings`). Схема таблицы в дампе остаётся, на restore пустая
таблица дозаполняется реэмбеддингом. Дамп vera: **129 МБ** вместо 1.8 ГБ.
`events`, граф, `usage_log`, `.env` — воссоздать нельзя, бэкапим.

- `/var/backups/vera/<project>/daily/YYYY-MM-DD/` (project ∈ aibroker,
  stepan2, vera) — `secrets.tar.gz` (`.env` проекта — без TOKEN_SECRET дампы
  бесполезны) + SHA256SUMS; дамп БД рядом лежит только у проектов, не
  перечисленных в `SKIP_DB_PROJECTS` (дефолт `vera aibroker stepan2` — то есть
  ни у кого: все дампы идут NAS-потоком, см. ниже). Ротация `KEEP_DAILY_DAYS` (**2** — буфер на случай
  пропуска NAS-пула, не хранилище). Каталоги из манифеста удерживаемого архива ротация не трогает (см. «Удерживаемый архив»).
- `/var/backups/vera/vera/weekly/YYYY-MM-DD/` — раньше недельный vera.dump
  (без `event_embeddings`; `FULL_DOW`, 7 = воскресенье; `KEEP_WEEKLY_DAYS` 7).
  Скрипт его больше не создаёт; уже лежащие каталоги ротируются как обычно.

Все параметры — env-переменные скрипта, не правки кода.

### Дампы БД — только через NAS-поток (Vera 2026-10-23, aibroker/stepan2 2026-10-24)

Решение владельца: БД `vera` теперь бэкапится отдельным потоком NAS
(forced-command пользователь `verastream` → `/usr/local/bin/vera-stream` →
`sudo vera-stream-run` → `pg_dump` базы vera, 02:00 по Вьетнаму, ежедневно,
проверено). Старый ночной `vera-backup.sh` **больше не пишет дампы БД Vera** —
ни daily `vera.dump`, ни weekly. Переменная `SKIP_DB_PROJECTS` (через запятую и/или пробел, дефолт
`vera aibroker stepan2`) перечисляет проекты, у которых дамп пропускается; в логе строка
`db dump of <project> skipped (SKIP_DB_PROJECTS; DB goes to NAS stream)`.
Отказ `docker ps` при включённых дампах — ошибка: секреты сохраняются, ротация не
удаляет старые копии, код возврата 1.

Серверная сторона NAS-потока (forced command `stream <project>`) обслуживает
vera, aibroker, stepan2 и sniffer. 23.10 в 19:30–32 UTC владелец подтвердил
cutover: ночные NAS-задачи включены (Vera 02:00, Broker 02:15, Stepan2 02:30,
Sniffer 02:45 по Вьетнаму), первые pull-ы проверены (дамп + sha256 + счётчики +
COMPLETE). Поэтому с 24.10 дефолт `SKIP_DB_PROJECTS=vera aibroker stepan2`
(запятая и/или пробел): сервер дампы БД этих проектов больше не пишет. Sniffer
в `vera-backup.sh` не входит и не менялся.

Что где теперь:

| Что | Кто делает | Где |
|---|---|---|
| дампы БД vera, aibroker, stepan2, sniffer | NAS-поток `stream <project>` | на NAS, не на сервере |
| `secrets.tar.gz` (`.env`, TOKEN_SECRET) + `SHA256SUMS` каждого из vera/aibroker/stepan2 | `vera-backup.sh`, cron 03:30 UTC без изменений | `/var/backups/vera/<project>/daily/…`, забирает NAS-pull |

Секреты остаются в старом скрипте намеренно: поток их не несёт, а без
`TOKEN_SECRET` зашифрованные токены в дампе бесполезны. Существующие каталоги
и история не удаляются; ротация (`KEEP_DAILY_DAYS`, `KEEP_WEEKLY_DAYS`)
работает как раньше, старые `vera/weekly/*` просто дожитут срок и уйдут.

Вернуть дампы БД в старый скрипт (все проекты): `SKIP_DB_PROJECTS=` (пусто) в окружении
cron-строки, например `30 3 * * * SKIP_DB_PROJECTS= /usr/local/bin/vera-backup.sh`.
`WWW_ROOT` (дефолт `/var/www`) — корень `.env` проектов, нужен тестам.

Деплой (`deploy.yml`) скрипт в `/usr/local/bin` **не ставит**: `deploy.sh` лишь
rsync-ит `vera3/` из `/var/www/muai-checkout` в `/var/www/vera3/` (там git нет).
После мержа и деплоя — вручную:

```
cp -p /usr/local/bin/vera-backup.sh /root/vera-backup.sh.bak-$(date +%F)
install -m 0755 /var/www/vera3/scripts/vera-backup.sh /usr/local/bin/vera-backup.sh
sha256sum /var/www/vera3/scripts/vera-backup.sh /usr/local/bin/vera-backup.sh   # хэши должны совпасть
```

Тест: `vera3/tests/unit/test_backup_skip_db.py` (заглушка `docker`, временный
`DEST`).

### Свежесть копий, учебное восстановление, пересчёт векторов (MEM-06, 2026-12-25)

Карточка `pult-r1-backup-freshness-20261225`. Прежние копии и порядок их хранения не
меняются. **Выкладка кода ничего из этого не включает**: порядок ниже.

**Отметка копии.** `vera3/scripts/vera-backup-mark.sh` после копии пишет
`/var/lib/vera-backup/marks/<project>.<kind>.mark` (время окончания, размер, sha256).
Отметка ставится только за полную непустую копию, иначе остаётся прежняя. Сбой отметки
(нет каталога, места, прав, счётчика) не меняет ни байты, ни код возврата копии.

- `vera-backup.sh` отмечает каждый `secrets.tar.gz` (`<project>.secrets`).
- Дампы БД идут NAS-потоком (`vera-stream-run`), их отмечает обёртка вокруг `pg_dump`.
  Отметка значит «сервер отдал полный дамп», а не «NAS его сохранил»: обратного канала
  от NAS нет. Исходники обоих скриптов лежат в `scripts/vera-stream` и `scripts/vera-stream-run`,
  на сервер их ставят руками, шаг 4 ниже.

**Монитор.** Проверка 3a3 `check_backup_freshness` (вход `--check-backup-freshness`) зовёт
`vera-backup-mark.sh check`. Ожидаемые отметки перечислены в файле
`/var/lib/vera-backup/marks/expect`; пока его нет, монитор молчит. Отметке больше
`BACKUP_MARK_MAX_AGE_H` (26) часов, её нет или она битая — тревога `backup_stale` в Офис
(не владельцу), повтор не чаще 6 ч.

**Порядок включения.** Каждый шаг после проверки предыдущего.

1. Выложить код. Проверка: `bash /var/www/vera3/scripts/vera3-monitor.sh --check-backup-freshness`
   ничего не шлёт.
2. Создать каталог: `install -d -m 0755 /var/lib/vera-backup /var/lib/vera-backup/marks`.
3. Поставить новый `vera-backup.sh` в `/usr/local/bin` (команды с копией прежнего — в разделе
   выше). После ночного прогона есть три отметки `*.secrets.mark`.
4. Поставить `vera-stream-run` из репозитория: он сам отмечает дампы, если есть каталог отметок.
   Сначала сверить, что на сервере не правили прежнюю версию, и сохранить её копию:

   ```
   cd /var/www/vera3/scripts
   diff /usr/local/bin/vera-stream-run vera-stream-run   # отличается только вызов pg_dump
   cp -p /usr/local/bin/vera-stream-run /root/vera-stream-run.bak
   install -m 0755 vera-stream-run /usr/local/bin/vera-stream-run
   ```

   После ночи NAS принял все дампы, sha256 на NAS совпал с отметками `*.db.mark`.
   Для sniffer.db монитор проверяет отметку потока NAS. При тревоге он отдельно показывает время изменения последнего непустого локального файла PostgreSQL. Локальный файл не подтверждает доставку на NAS и не снимает тревогу.

5. Включить монитор, перечислив только те отметки, которые уже есть:

   ```
   cd /var/lib/vera-backup/marks
   echo "vera.db aibroker.db sniffer.db vera.secrets aibroker.secrets" > expect
   bash /var/www/vera3/scripts/vera-backup-mark.sh check && echo свежие
   ```

6. Историческое учение: старые локальные дампы в `/var/backups/vera-adhoc` сохраняются. Для новых прямых копий при переносе задания учения выбирайте только каталог с `COMPLETE` на NAS; не используйте незавершённые `.partial` и не создавайте локальный fallback.
   Ниже прежнее расписание (до перевода на прямой NAS).

   ```
   0 5 1 * * D=$(ls -t /var/backups/vera-adhoc/vera-pre-migration-*.dump | head -1); bash /var/www/vera3/scripts/vera-restore-drill.sh --dump "$D" >> /var/log/vera-restore-drill.log 2>&1
   ```

Включено 26.12.2026. Первое учение: 411 секунд, число строк сошлось. Базы stepan2 на сервере
больше нет, в `expect` её не вносить: её заменила SIM, её ночную копию пишет `sim-backup.sh`.
Совпадение sha256 на самом NAS с отметками с сервера не проверить.

Выключить: удалить `expect` (монитор молчит), переименовать каталог `marks` (отметки не
пишутся). Копии при этом идут как прежде.

**Учебное восстановление.** `vera3/scripts/vera-restore-drill.sh --dump <файл> [--sha256 <hex>] [--no-report]`.
Копия восстанавливается в отдельном временном контейнере: тот же образ, что у
`vera3-postgres`, без сети, 768 МБ памяти без подкачки, одно ядро. При нехватке памяти на
сервере ядро снимает его первым. Данные лежат в анонимном томе и удаляются вместе с
контейнером. Рабочая база только читается: размер таблиц и `count(*)` в режиме read only.

- Учение не начинается, если свободной памяти меньше предела контейнера плюс 1 ГБ или места
  меньше размера базы без `event_embeddings` ×1,2 + 1 ГБ + запас 5 ГБ. Если место тает до
  запаса по ходу или вышел срок (`DRILL_MAX_S`, час), контейнер удаляется. Итог в обоих
  случаях «НЕ ПРОВЕРЕНО».
- Второе одновременное учение не запускается (`/var/lock/vera-restore-drill.lock`). По
  SIGTERM и при ошибке контейнер удаляется. После `kill -9` он завершится сам по сроку, а
  следующий запуск найдёт его по метке `vera.restore-drill=1`.
- Сверяются `DRILL_TABLES` (дефолт `events entities event_entities usage_log app_control
  gmail_accounts`). Допуск — большее из 20 строк и 5% таблицы. Пустая или отсутствующая в
  копии таблица — провал. `event_embeddings` в дамп не входит и не сверяется.
- Ошибка `pg_restore` выводится кодом и видом (`archive`, `data`, `extension`, `constraint`,
  `schema`, `server`, `space`, `other`): в её тексте бывают значения полей. Журнал временного
  Postgres выключен по той же причине.
- Коды: 0 — сошлось, 1 — провал, 2 — ошибка запуска или не тот sha256, 3 — не проверено. Итог
  уходит в Офис через `vera_shared.office.monitor_notice`, владельцу не идёт.

**Пересчёт векторов после восстановления.** Таблица `event_embeddings` после restore пустая.
Фоновый `brain_triage.reembed` заполнял бы её неделями. Вызовы платные, поэтому без `--pay`
скрипт только печатает, сколько событий ждут и сколько вызовов уйдёт:

```
docker exec -i vera3-brain-triage-1 python - < /var/www/vera3/scripts/reembed_missing.py
docker exec -i vera3-brain-triage-1 python - --pay --limit 500 < /var/www/vera3/scripts/reembed_missing.py
```

Отбор событий тот же, что у триажа. `--limit` по умолчанию 500 событий за запуск. Пачка
повторяется до трёх раз; полученный вектор повторно не покупается. Курсор
(`/tmp/reembed_missing.cursor` в контейнере) останавливается перед первым незаписанным
событием, код возврата тогда 1, следующий запуск начнёт с него. Пачка без единого вектора
останавливает прогон. Если её держит одно событие, найти его с `--batch 1` и пройти дальше
через `--start-id`. После векторов идут куски: `backfill_chunks.py`, затем индекс:
`backfill_pgvector.py --index`.

**Шифрование архива секретов — подготовлено, выключено.** Если задать
`SECRETS_AGE_RECIPIENTS=<файл открытых ключей age>` в окружении крона
`vera-backup.sh`, вместо `secrets.tar.gz` будет писаться `secrets.tar.gz.age`. Если
нет `age` или файла ключей, открытый архив не пишется, прогон завершается с кодом 1 и
ротация пропускается. Где хранить закрытый ключ, решает владелец: вопрос передан
claude-duet. До включения нужно добавить `*.age` в счёт объёма монитора
(`backup_scan_total`) и в `vera-backup-prune.sh`, а также проверить, что NAS-pull
забирает новое имя.

Тесты: `test_backup_mark.py`, `test_backup_secrets_mark.py`, `test_restore_drill.py`,
`test_reembed_missing.py` (`vera3/tests/unit/`), `tests/integration/test_restore_drill_pg.py`
(настоящий контейнер, только в CI).

### Удерживаемый архив (retained archive) — манифест (2026-10-24)

Контекст. После cutover на NAS-поток (23–24.10) на сервере остались исторические
локальные копии, сделанные ДО cutover: `aibroker|stepan2|vera/daily/2026-10-21..23`
(дамп + `secrets.tar.gz` + `SHA256SUMS`), `vera/weekly/2026-10-18`,
`sniffer/sniffer-202610{17..23}-0300.dump` и четыре разовых `.sql.gz` (июль, корень
`/var/backups/vera`: `kb_before_scripts_2026-07-25_0518`, `kb_branch1_before_facts_2026-07-24_2155`,
`product_before_campus_2026-07-25_0436`, `product_before_weekdays_2026-07-25_0417`).
Решение владельца: **сейчас не удалять**; вопрос об удалении — после напоминания
**23.12.2026**. Это напоминание владельцу, а не автоматическая чистка: ни один скрипт
ничего по этой дате не удаляет.

Архив задаётся **точным списком файлов**, а не исключением деревьев по дате. Список —
манифест `/var/backups/vera/RETAINED.manifest`, владелец **root:root**, режим `0444`
(`validate` отвергает другого владельца и доступ на запись группе/остальным).
Утилита — `vera3/scripts/vera-retained-manifest.sh` (на сервере `/var/www/vera3/scripts/`;
её зовут `vera-backup.sh`, `vera3-monitor.sh`, `vera-backup-prune.sh`; в `/usr/local/bin` не копируется).

Формат (UTF-8, LF, поля через TAB):

```
# vera-retained-manifest v1
# generated 2026-10-25T10:00:00Z root=/var/backups/vera
<sha256, 64 hex><TAB><размер, байт><TAB><mtime, epoch, секунды><TAB><путь от /var/backups/vera>
# end entries=<N>
```

Хвост `# end entries=N` обязателен: усечённый файл невалиден. Невалидно и всё прочее
(заголовок, число полей, не-hex sha256, дубль, `..`/абсолютный путь, строки после хвоста)
и **любой симлинк на любом участке пути** от корня вниз (`generate`, `validate`, `verify`,
`holds`, `listed`, `pending` проверяют каждый компонент; `realpath` файла обязан лежать под корнем).

Команды (от root; `--root` по умолчанию `/var/backups/vera`):

```
T=/var/www/vera3/scripts/vera-retained-manifest.sh
bash $T generate /root/retained-paths.txt --out /var/backups/vera/RETAINED.manifest.new  # список -> манифест (разово)
bash $T install  /var/backups/vera/RETAINED.manifest.new   # под блокировкой: validate + атомарный mv в RETAINED.manifest
bash $T validate                                            # 0 = валиден
bash $T verify                                              # sha256 каждого файла + запись кэша проверенных
bash $T holds aibroker/daily/2026-10-21                     # 0 = каталог удерживается
bash $T pending                                             # объёмы, как их видит монитор
```

`generate` берёт только явный список (по пути на строку, `#` — комментарий; исходный список —
`retained-paths.txt`, 40 путей), проверяет обычный файл, отсутствие симлинков и `realpath` под
корнем, считает размер, mtime, sha256 и **не пишет ничего**, если хоть один путь плохой;
существующий файл не перезаписывает без `--force`.

**Целостность без чтения 5 ГБ каждые 5 минут.** Манифест хранит sha256, но монитор хэш на тике не
считает. Вместо этого `verify` (оператор и ежедневный cron) полностью хэширует файлы и пишет
кэш `/var/lib/vera3-monitor/retained.verified` (`RETAINED_CACHE`): для каждого проверенного
файла — точную идентичность `dev:inode:size:mtime_ns:ctime_ns` и sha256; заголовок кэша
привязан к sha256 манифеста. Монитор считает файл архивом, только если его текущая
идентичность совпала с записью кэша. Файл, подменённый с тем же размером и возвращённым
`touch -d` mtime, всё равно меняет ctime (его не выставить `touch`-ом) и поэтому не совпадёт:
он попадёт в объём и в алерт «changed/unverified». Файл ещё ни разу не проверенный (нет
кэша, кэш устарел) тоже считается объёмом, пока `verify` не пройдёт. Кэш с другим владельцем
или записываемый группе/остальным игнорируется (= всё «не проверено»).

Cron для `verify` (предложение): `15 4 * * * bash /var/www/vera3/scripts/vera-retained-manifest.sh verify >> /var/log/vera-retained-verify.log 2>&1`
— после ночного бэкапа (03:30). `chgrp -R`/`chmod -R` меняют ctime даже у файлов с уже верными
группой и режимом (проверено на сервере 24.10), поэтому ночной шаг в `vera-backup.sh` теперь
правит только записи, которым это реально нужно (`find ... ! -group` и предикат прав,
эквивалентный `g+rX,o-rwx`; симлинки не трогаются). Для неизменённых файлов архива ctime не
сдвигается, и 04:15-й `verify` должен быть штатным повторным кэшированием без расхождений
(он всё равно хэширует ~5 ГБ ежедневно; чаще раза в сутки запускать не нужно). Ненулевой код
и строки `FAIL` в логе — повод разбираться. Новый подкаталог или файл с неверными правами
по-прежнему исправляется (и получает новый ctime, но он не из архива).

**Границы защиты.** Это обнаружение изменений непривилегированным процессом и ошибкой
оператора. От подмены правами root (замена файла с одновременной правкой кэша и манифеста,
правка ФС в обход, сдвиг системных часов) оно **не защищает**; настоящую защиту от
этого даёт только внешняя копия (NAS) и независимая сверка sha256 с неё.

**Ротация `vera-backup.sh`.** Каталог `daily|weekly/YYYY-MM-DD` не удаляется, если в нём есть
хоть один файл манифеста. Режим **защищённый по умолчанию** (`RETAINED_REQUIRED=1`):
манифест отсутствует, нечитаем, невалиден, нет утилиты, нет `flock` или не взялась блокировка —
за этот прогон **не удаляется ничего**, в лог `ERROR: ... ROTATION SKIPPED`. Прежнее поведение
«без манифеста ротировать» — только явным `RETAINED_REQUIRED=0`.

Гонка: ротация берёт блокировку `/var/lock/vera-retained.lock` (`RETAINED_LOCK`; ту же берёт
`install`), один раз читает манифест в **неизменяемый снимок**, решает по снимку (`holds`) и
**непосредственно перед каждым `rm`** сверяет, что живой манифест на месте и его sha256 равен
снимку; иначе каталог пропускается (`манифест изменился/пропал после решения`). Остаточное окно
между этой сверкой и `rm` — микросекунды и только для того, кто пишет манифест в обход блокировки.

Страховка `HOLD_DATES` (дефолт `2026-10-18 2026-10-21 2026-10-22 2026-10-23`) **остаётся поверх
манифеста на весь переходный период**; убрать её — отдельным изменением, когда манифест
установлен и проверен. До тех пор те же даты в других проектах тоже не ротируются.

**Монитор (`vera3-monitor.sh`, секция 3a2).** Объём бэкапов остаётся в диагностическом
логе `backup_pending`, но больше не вызывает Telegram-алерт или сообщение о восстановлении.
Старый совмещённый ключ гасится тихо; ошибки манифеста имеют отдельный ключ
`backup_manifest`. Восстановление манифеста подтверждается только `manifest=ok`,
а не малым объёмом или отсутствием необязательного манифеста.

| Состояние | Лог / алерт |
|---|---|
| манифест валиден, архив проверен и не менялся | `manifest=ok cache=ok retained_bytes=N`, молчит |
| файл архива изменился (размер/mtime) | `changed_files=K`, его байты в диагностике **и** алерт `backup_retained_changed` «Retained file changed/unverified» с путями |
| файл совпал с манифестом, но не подтверждён кэшем (подмена с тем же размером, нет/устарел кэш) | `unverified_files=U`, байты в диагностике, тот же алерт |
| файл архива пропал | `missing_files=K`, алерт `backup_retained_missing` |
| манифеста нет (при `RETAINED_REQUIRED=1`), он нечитаем/невалиден или с симлинком в пути | `manifest=error`, алерт `backup_manifest` «unreadable/invalid ... UNKNOWN»; объём считается целиком |
| манифеста нет и `RETAINED_REQUIRED=0` | `manifest=none`, объём только в логе; это не подтверждение восстановления манифеста |

Алерты `backup_retained_*` идут с throttle 720 мин (`RETAINED_ALERT_THROTTLE_MIN`) и общим
streak-фильтром. Проверки диска и запаса (`disk_warn`, `disk_critical`, `disk_runway`) не затронуты.

**`vera-backup-prune.sh` и удерживаемый архив (ревью 2026-10-24).** Prune удаляет файл только
при валидной отметке `<файл>.nas-confirmed` (sha256 из `SHA256SUMS` + пересчёт) — сегодня
этих отметок не создаёт никто, то есть удаляет он 0 файлов. Но удерживаемый файл мог бы
получить отметку вручную (вариант A подтверждения), поэтому prune теперь **пропускает любой
файл из манифеста** (причина `retained` в строке лога) и при существующем, но невалидном
манифесте (или без утилиты) не удаляет ничего (`PRUNE SKIPPED`). Защищённый режим тот же,
что у ротации: `RETAINED_REQUIRED=1` по умолчанию, **манифеста нет — prune не удаляет
ничего** (`ERROR ... ОТСУТСТВУЕТ`); прежнее поведение — только явным `RETAINED_REQUIRED=0`.
Если манифест или утилита пропали уже ПОСЛЕ стартовой проверки, ответ `listed` — ошибка,
а не «не в списке»: весь прогон прекращается (`PRUNE ABORTED`), пустые каталоги не чистятся.
Так же ротация: ошибка `holds` останавливает её целиком (`ROTATION ABORTED`). Семантика подтверждения не менялась.

**Установка. Порядок: СНАЧАЛА защитный скрипт, ПОТОМ манифест.**

```
# 1. Оба защитных скрипта (fail-closed без манифеста, HOLD_DATES у ротации) — ДО их ближайших окон
#    cron: ротация 03:30 UTC, prune каждый час в :20. Пока манифеста нет, ни один ничего не удаляет.
#    Дерево /var/www/vera3/scripts уже обновлено деплоем.
for f in vera-backup.sh vera-backup-prune.sh; do
  cp -p /usr/local/bin/$f /root/$f.bak-$(date +%F)
  install -m 0755 /var/www/vera3/scripts/$f /usr/local/bin/$f
  sha256sum /var/www/vera3/scripts/$f /usr/local/bin/$f      # хэши совпадают
done
# 2. Манифест: во временный файл -> validate -> install (блокировка + атомарный mv) -> verify (кэш)
T=/var/www/vera3/scripts/vera-retained-manifest.sh
cd /var/backups/vera
bash $T generate /root/retained-paths.txt --out RETAINED.manifest.new
chown root:root RETAINED.manifest.new
bash $T install RETAINED.manifest.new
bash $T verify                                   # sha256 всех файлов + кэш; без него монитор считает архив объёмом
bash $T pending                                  # status=ok cache=ok, changed/unverified/missing = 0
# 3. Ежедневный verify в cron (см. выше). HOLD_DATES остаётся на весь переход.
```

Монитор запускается из развёрнутого дерева, поэтому после деплоя и до шага 2 он будет сообщать
`manifest=error` («manifest MISSING») — это ожидаемо; после шагов 2 он замолкает.

**Откат:** вернуть `/root/vera-backup.sh.bak-<дата>` и `/root/vera-backup-prune.sh.bak-<дата>`
в `/usr/local/bin/` (в первом хотфикс `HOLD_DATES`); манифест старому скрипту не мешает, удалять его не нужно. При
`RETAINED_REQUIRED=1` пропажа манифеста останавливает ротацию и поднимает алерт.

Тесты: `vera3/tests/unit/test_backup_retained.py` (временное дерево, `touch -d`, подставные
`curl`/`logger`/`docker`; реальные пути не затрагиваются; симлинк-тесты и тест блокировки
пропускаются там, где нет симлинков/`flock`).

**Открыто:** статус «NAS получил» в Broker — отдельный вопрос; здесь он НЕ реализован,
`rc=0` сервера не считается подтверждением NAS.

### Backups → Synology NAS (за NAT) — настроено 2026-07-14

NAS сам **забирает** дерево бэкапов (исходящее соединение — NAT не
мешает; QuickConnect для rsync не годится). Ключевая пара сгенерирована
НА NAS (задача «Zapleo keygen» в Task Scheduler, ключ
`/root/.ssh/hetzner_backup`) — приватный ключ никогда не покидал NAS.
На сервере — пользователь `verabackup`: key-only, в `authorized_keys`
зашита команда `/usr/bin/rrsync -ro /var/backups/vera` — ключ физически
не может ничего, кроме read-only rsync этой папки. Группа `verabackup`
имеет `g+rX` на дерево (скрипт поддерживает это на каждом прогоне).

На Synology — задача Task Scheduler «Zapleo backup pull» (root,
ежедневно 05:00):

```
KEY=/root/.ssh/hetzner_backup
DEST=/volume1/Backup/Zapleo
mkdir -p "$DEST"
rsync -az -e "ssh -p 9617 -i $KEY -o StrictHostKeyChecking=accept-new" verabackup@195.201.31.49:/ "$DEST/"
find "$DEST"/*/daily -maxdepth 1 -type d -name "20*" -mtime +60 -exec rm -rf {} \; 2>/dev/null
find "$DEST"/*/weekly -maxdepth 1 -type d -name "20*" -mtime +180 -exec rm -rf {} \; 2>/dev/null
exit 0
```

Без `--delete` — история накапливается на NAS и чистится своим
retention (60 дней daily / 180 weekly). Источник `:/` — rrsync уже
прибил корень к /var/backups/vera, дерево на NAS повторяет пер-проектную
структуру (`Zapleo/vera/…`, `Zapleo/aibroker/…`).

### Prune локальных дампов и запас по диску (2026-10-14)

Исходник `vera3/scripts/vera-backup-prune.sh` ставится как
`/usr/local/bin/vera-backup-prune.sh` (cron root `20 * * * *`, лог
`/var/log/vera-backup-prune.log`; CI его **не** деплоит, копируется вручную).
До 2026-10-14 скрипт удалял дамп по признаку `atime > mtime`, но atime
говорит лишь, что чтение началось. 13.10 так удалено 595 МБ после
70-секундной сессии NAS без подтверждения полной копии.

Новое правило: дамп удаляется **только** если (1) он есть в `SHA256SUMS` своего
каталога, (2) рядом лежит `<имя>.nas-confirmed`, первое слово которого равно
sha256 из `SHA256SUMS`, (3) mtime старше `SETTLE_MIN` (30 мин), (4) нет
открытых дескрипторов. Проверка (4) делается через `fuser` (пакет psmisc,
на сервере `/usr/bin/fuser`; путь переопределяется `FUSER`): если `fuser`
не найден, файл не удаляется (причина `no_fuser`). Всё остальное остаётся: нет, пустое или чужое
подтверждение; файл не в `SHA256SUMS` (разовые `pre-055-*.dump`).
`SHA256SUMS` и `*.nas-confirmed` не удаляются. Строка лога: удалено MB,
оставлено файлов, неподтверждено MB, счётчики причин (`no_confirm`,
`mismatch`, `not_listed`, ...).

**После выкатки prune не удаляет НИЧЕГО, пока не принят механизм
подтверждения.** Диск до тех пор освобождает только ротация `vera-backup.sh`
(`KEEP_DAILY_DAYS`=2).

`.nas-confirmed` означает **независимо проверенное** сохранение на NAS. Его
нельзя генерировать автоматически из локального `SHA256SUMS` (это проверка
сервера самого с собой), и ничего в репозитории его не создаёт. Пока механизма
нет, сохраняется всё.

Формат маркера: первая строка — sha256 строчными hex, перевод строки LF
(CR, пробелы и регистр при чтении игнорируются). Маркер-симлинк отвергается.
Перед `rm` prune заново считает sha256 файла и требует совпадения с
`SHA256SUMS` и маркером. В `SHA256SUMS` имя берётся целиком после разделителя
(пробелы в имени допустимы, префикс `./` и маркер `*` снимаются).

Варианты подтверждения (решение владельца). Эти три не требуют нового доступа
NAS и не меняют `rrsync -ro`:

| Вариант | Как | Оговорка |
|---|---|---|
| A. Ручное подтверждение | NAS-задача выводит `sha256sum` скачанной копии; владелец сверяет с `SHA256SUMS` и кладёт `<имя>.nas-confirmed` на сервер | ручной шаг, зато надёжный |
| B. Манифест NAS (будущий шаг, **не существует**) | NAS считает sha256 своей копии; владелец должен отдельно построить путь доставки манифеста на сервер и новый код, который сверит его с `SHA256SUMS` и запишет `.nas-confirmed` | требует определённого канала доставки и нового кода; манифест не от владельца не доверяется |
| C. Только ротация | prune не ставить в cron; место держит `KEEP_DAILY_DAYS` | проще всего, диск растёт до ротации |

**Гейты владельца (здесь не проектируются):** запись подтверждения самим NAS
назад (второй ключ с записью или смена `rrsync -ro`) — это новый доступ.

Установка (вручную на сервере, после деплоя — `deploy.sh` rsync-ит `vera3/` в `/var/www/vera3/`, git там нет; cron-строка prune
сейчас закомментирована, бэкап `/root/crontab.bak-20261013T234031Z`):

```
cp -a /usr/local/bin/vera-backup-prune.sh /usr/local/bin/vera-backup-prune.sh.bak-$(date +%F)
install -m 0755 /var/www/vera3/scripts/vera-backup-prune.sh /usr/local/bin/vera-backup-prune.sh
sha256sum /var/www/vera3/scripts/vera-backup-prune.sh /usr/local/bin/vera-backup-prune.sh   # хэши должны совпасть
```

Только после совпадения хэшей вернуть прежнюю строку cron
`20 * * * * /usr/local/bin/vera-backup-prune.sh >> /var/log/vera-backup-prune.log 2>&1`
(раскомментировать её в `crontab -e`; оригинал — в бэкапе выше).

#### Прогноз диска (замер 2026-10-14)

`/`: size 80307429376 Б, used 61075062784, avail 15916470272, reserved
3299119104. Процент как у `df`: used/(used+avail) = 76991533056 → 79.33%
(df показывает 80%, зарезервированные блоки не считаются). Рост бэкапов
~0.45 ГБ/сутки (aibroker 200 МБ + stepan2 59 МБ + vera 194 МБ + secrets).
`df` округляет вверх: он показывает p%, как только used/(used+avail) > (p−1)%.
Значит алерты `disk_warn`/`disk_critical` (они читают процент df) и
`disk_runway` целятся в **df-видимый** порог, то есть в (p−1)% сырой доли.
Дни = (доля × (used+avail) − used) / (0.45 ГиБ/сутки).

| Порог | Сырая доля: ГиБ / дней | df-видимый (ceil): ГиБ / дней |
|---|---|---|
| 85% | 4.07 / 9.0 | 3.35 / 7.4 |
| 90% | 7.65 / 17.0 | 6.94 / 15.4 |
| 92% | 9.09 / 20.2 | 8.37 / 18.6 |
| 100% | 14.82 / 32.9 | 14.11 / 31.3 |

Для алертов считается правый столбец.

Алерты `vera3-monitor.sh`:

- Уведомление о нехватке памяти показывает число подтверждённых остановок
  процессов за час и отличает остановки в группах с лимитом. Строки ядра
  с диагностикой и остановкой одного процесса больше не суммируются.
  Проверка формата без чтения журнала и отправки: `vera3-monitor.sh --check-oom`
  читает пример журнала из стандартного ввода. Если живой журнал недоступен,
  монитор сохраняет предыдущее состояние тревоги.
- диск >= 85% warn, >= 92% critical (были);
- `disk_runway`: прогноз дней до 92% < `DISK_RUNWAY_ALERT_DAYS` (7). Темп из
  `$STATE_DIR/disk_history` (замер раз в час, окно 14 суток: старейший замер
  против текущего при разбросе >= 1 суток и росте > 0), иначе фиксированный
  `DISK_GROWTH_GB_DAY` (0.45);
- `backup_pending`: диагностический объём `*.dump` + `*.tar.gz` под `BACKUP_ROOT`,
  без Telegram-алертов только из-за размера. `BACKUP_PENDING_ALERT_GB` сохранён
  для совместимости формата диагностического лога, но больше не управляет уведомлениями.
- `backup_manifest`: отсутствующий обязательный, нечитаемый или невалидный манифест.
  `backup_retained_changed` и `backup_retained_missing` остаются без изменений.
  Скрипты backup/prune/NAS, retention и проверки `disk_*` не меняются.

Изменение восстановлено поверх текущего master вместо конфликтующего PR60.
Тест `test_monitor_backup_noise.py` запускает только изолированную проверку с
подставными curl/logger/docker и синтетическим манифестом. Крон использует
`/var/www/vera3/scripts/vera3-monitor.sh` из развёрнутого дерева: изменение должно
пройти обычный Git/CI/review. Отдельная live-копия будет перезаписана штатным rsync;
текущий live SHA этой подготовкой не проверялся.

Ручной снапшот по-прежнему:

```
ssh hetzner-root "docker exec vera3-postgres pg_dump -U vera vera | gzip > /tmp/vera3-$(date +%F).sql.gz"
```

## Disaster recovery — Gmail token revoked

Most common incident. See `security.md` for full re-auth runbook.

Short version: the owner opens the pult, Office → Connectors → Gmail, and presses
«Переподключить» next to the mailbox. The ingestor uses the new token on its next poll.

## Живой остаток распознавания: накат 034

Что и почему — `media-worker.md`, шаг `measure`. Порядок как у 031: сначала
индекс, потом код. Запрос остатка без индекса — группировка со сканом всех
событий (1.7 с на 466 тыс. строк), а дашборд зовёт его раз в 30 секунд.

1. **Миграция:** `scripts/apply_migration.sh infra/migrations/034_events_media_unrecognized_index.sql`.
   `CONCURRENTLY`, запись в `events` не блокируется. Индекс частичный — только
   нераспознанные медиа, это тысячи строк, так что стройка идёт секунды и весит
   единицы мегабайт.
2. **Проверка плана** (только чтение): `BEGIN READ ONLY; EXPLAIN` того же
   запроса, что в `vera_shared/media_backlog.py` — ожидается
   `Bitmap Index Scan on ix_events_media_unrecognized`, не `Seq Scan`.
3. **Деплой кода** обычным мерджем. Рестарт не нужен сверх деплоя.
   Откат кода — revert; откат индекса — `DROP INDEX CONCURRENTLY
   ix_events_media_unrecognized` и `DELETE FROM schema_migrations WHERE
   version='034_events_media_unrecognized_index'`, **только после** отката кода.


## Связь как пара: накат 040 и задача pair_stats

Что и почему — `identity.md`, «Связь как пара». Кэш взаимодействий пар
(`pair_stats`) пересчитывается целиком, правды в нём нет: откатить можно в любой
момент, код без таблицы работает по записанным ролям.

1. **Миграция:** `scripts/apply_migration.sh infra/migrations/040_pair_stats.sql`.
   Таблица новая и пустая, транзакционный `CREATE TABLE`, блокировок на `events` нет.
2. **Деплой кода** обычным мерджем. В `docker-compose.yml` у `brain-triage` добавлены
   `OWNER_TELEGRAM_ID` (личка считается относительно владельца) и необязательный
   `TRIAGE_PAIR_STATS_INTERVAL_S` (по умолчанию 21600 с = 6 часов); пересоздайте
   сервис, чтобы переменные подхватились. Первый проход задача сделает через 5 минут
   после старта (`TRIAGE_PAIR_STATS_START_DELAY_S`).
3. **Первое заполнение не дожидаясь задачи:**
   `docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts brain-triage python /scripts/refresh_pair_stats.py`
   — печатает число пар (на проде ≈ 5,5 тыс., ≈ 10 с). Безопасно повторять; если
   пересборку уже ведёт другая реплика, скрипт скажет это и выйдет с кодом 1
   (advisory-замок).
4. **Проверка** (только чтение): `SELECT count(*), max(computed_at) FROM pair_stats` и
   карточка человека в «Люди» пульта — у владельца и коллег с общим рабочим доменом
   главная роль «работает с» с пометкой «выведено из общения», если фраз про них нет.
5. **Мониторинг:** в логе brain-triage строка `pair-stats: пересобрано N пар` раз в шесть
   часов; сбой пересборки — WARNING `pair-stats: пересборка не удалась`, старый кэш
   остаётся. Запрос тяжёлый один раз за период (последовательное чтение `events`, ≈ 10 с,
   на `mem_limit` приложения не влияет — всё считает Postgres).
6. **Откат:** `DROP TABLE pair_stats` и `DELETE FROM schema_migrations WHERE
   version='040_pair_stats'`; задача сама логирует ошибку и повторяет проверку через 10 минут.

## Разрыв связей из дашборда: накат 041

Кнопка «Это неверно» (выведенное «работает с») пишет в таблицу
`connection_suppressions`. Код деплоится раньше миграции безопасно: чтение при отсутствии
таблицы возвращает пусто (WARNING в логе), а запись отвечает 500 только на эту кнопку.

1. `scripts/apply_migration.sh infra/migrations/041_connection_suppressions.sql`.
2. Проверка: `\d connection_suppressions` в `docker exec vera3-postgres psql -U vera -d vera`;
   запись в `schema_migrations` с версией `041_connection_suppressions`.
3. Откат: `DROP TABLE connection_suppressions; DELETE FROM schema_migrations WHERE
   version='041_connection_suppressions'`. Правки «Разорвать связь» таблицы не касаются
   (они снимают `relationships.is_current` и идут через `mcp_audit`).

## Связи событий с людьми: накат 042–044

Что и почему — `links.md`. Таблицы производные (кроме решений владельца), код без них работает:
чтение возвращает пусто, фильтры по людям не сужают ничего лишнего, `timeline` идёт прежним путём.

1. **Миграции** по порядку: `scripts/apply_migration.sh infra/migrations/042_event_entities.sql`,
   затем `043_entity_nicknames.sql`, `044_voice_speaker_map.sql`. Все три — новые пустые таблицы,
   блокировок на `events` нет.
2. **Деплой кода** обычным мерджем. `brain-triage` стартует `links_loop`: через 2 минуты начинает
   строить связи НОВЫХ событий (`TRIAGE_LINKS_INTERVAL_S`=60, `TRIAGE_LINKS_BATCH`=200,
   `TRIAGE_LINKS_MAX_BATCHES`=5). Курсор `forward` при первом запуске ставится на конец:
   старые события не трогаются.
3. **Догон старых событий (ночью, резюмируемо):**
   `docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts brain-triage python /scripts/backfill_event_links.py --reset --batch 500 --max-batches 400`
   — идёт от новых к старым, пауза между пачками 0.5 с; остановить и продолжить без `--reset`;
   `--status` печатает курсоры и `max(id)`. Нагрузка — чтение `events` по первичному ключу и
   запись в `event_entities`; на 470 тыс. событий порядок десятков минут.
4. **Прозвища:** `python /scripts/manage_nicknames.py suggest --entity <id>` предлагает инициалы из
   переписки (ничего не применяет); `report --entity <id> --token ДА --scope work` печатает, сколько
   упоминаний в области и вне её (ничего не пишет); `decide --id N --approve` или `add` применяют.
   После смены прозвищ — `backfill_event_links.py --reset`.
5. **Чистка связей, ушедших к тёзке:** `python /scripts/clean_namesakes.py --plan /reports/namesake_plan.json --entity 1054`
   (БД не меняет) → просмотреть → `--apply … --report /reports/namesake_rollback.json` →
   при необходимости `--undo`. Отчёт на диск пишется до коммита; откат возвращает только
   неизменившиеся строки.
6. **Проверка:** `SELECT role, source_of_link, count(*) FROM event_entities GROUP BY 1, 2`;
   в MCP `event_participants(<id события-созвона>)`; в «Люди» пульта карточка человека — поле «Обсуждения».
7. **Откат:** `DROP TABLE event_entities, link_cursor, entity_nicknames, voice_speaker_map` и
   `DELETE FROM schema_migrations WHERE version IN ('042_event_entities', '043_entity_nicknames',
   '044_voice_speaker_map')`; `links_loop` пишет WARNING и ждёт.

## Роль по истории переписки: накат 045 и dry-run на проде

Что и почему — `identity.md`, «Роль по истории переписки». Таблицы производные: код без них
работает (чтение пусто), откат — `DROP TABLE pair_role_inferences, pair_role_runs` и
`DELETE FROM schema_migrations WHERE version='045_pair_role_inferences'`. Предпосылка: накачены
042–044 и построен индекс `event_entities` (см. «Связи событий с людьми»): пакет улик строится из него.

1. **Миграция:** `scripts/apply_migration.sh infra/migrations/045_pair_role_inferences.sql`.
2. **Деплой кода.** Цикл `pair_roles_loop` ВЫКЛЮЧЕН (`TRIAGE_PAIR_ROLES_ENABLED=0`): тратить бюджет брокера
   до просмотра результатов нельзя.
3. **Найти id пары** (только чтение):
   `SELECT id, name FROM entities WHERE type='person' AND name ILIKE '%<фамилия>%';` — id владельца:
   `SELECT entity_id FROM entity_aliases WHERE source='telegram' AND identifier='user:'||'<OWNER_TELEGRAM_ID>';`
4. **Пакет улик без вызова модели** (ничего не тратит и не пишет):
   `docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts brain-triage python /scripts/infer_pair_roles.py --pair <id_владельца>,<id_директора> --show-pack`
   — печатает пакет и `estimated_input_tokens`; глазами проверить, что в нём личка в обе стороны, письма
   с подписью и адресом, упоминания третьими лицами (в том числе по прозвищу) и что нет чужого.
5. **Вывод роли БЕЗ записи** (модель зовётся, цена печатается):
   `… python /scripts/infer_pair_roles.py --pair <id_владельца>,<id_директора> --dry-run`
   и то же для пары с сотрудницей: `--pair <id_владельца>,<id_сотрудницы> --dry-run`. Результат — рёбра вида
   `A -[boss_of]-> B` с уверенностью, обоснованием и цитатами; цитата, которой нет в пакете, роль не
   пропускает. Для директора ожидается `boss_of` от директора к владельцу; чтобы он был в карточке без
   ручной строки, ручную строку `relationships` (если заводилась как временная мера) снимают
   `relationship_retire` / `undo`, а затем запускают без `--dry-run`.
   **Почему роли пусты?** `… python /scripts/infer_pair_roles.py --pair <id>,<id> --dry-run --explain` (подразумевает
   `--force`) печатает в `explain` сырые роли модели (`model_returned`) и по каждой исход проверок: цитаты (найдена /
   не найдена / слишком короткая, нормализованный вид, авторы A / B / X или «структурная»), вердикт самоутверждения,
   уверенность против порога 0,6, пометку шутки и итоговую причину принятия или отказа.
6. **Запись** одной пары: тот же вызов без `--dry-run`; очередь целиком (пары владельца первыми):
   `… python /scripts/infer_pair_roles.py --limit 20`. Карточка человека в «Люди» пульта покажет роль с
   пометкой «выведено из переписки» и цитатами; «Это неверно» гасит её у этой пары.
7. **Включить фоновый цикл** после просмотра: `TRIAGE_PAIR_ROLES_ENABLED=1` в `infra/.env`,
   пересоздать `brain-triage`. В логе строка `pair-roles: пар N, ролей M, cost_usd=…` раз в 30 минут; один
   сбой брокера прекращает проход.
8. **Цена.** Пакет ≤ 24 000 знаков ≈ 7 тыс. входных токенов + до 900 выходных на пару. Реальную цену
   печатает `--dry-run` (`cost_usd` из ответа брокера; free-пул — 0). Очередь = число устоявшихся пар
   (`is_established`): `SELECT count(*) FROM pair_stats WHERE active_days + 0.5*least(shared_groups,4) >= 7.33;`.
   После первого прохода модель зовётся только при изменении пакета (не чаще раза в 3 дня на пару) и раз в 30 дней.

### Связи событий: после добавления прозвища и правил участников созвона

- Прозвище добавляется через MCP `entity_add_nickname` или `manage_nicknames.py add` / `decide --approve`: связи событий с токеном
  пересчитываются сразу (`reindexed_events`); вручную — `manage_nicknames.py reindex --token ДА`.
- Правило разбора участников созвона (`NameResolver.surname`, прозвище `global` в списке участников) к уже построенным созвонам
  применяется `backfill_event_links.py --reindex-source voice` (сотни событий, минуты — основное время уходит на поиск
  искажённых имён).
- Вопросы владельца на своих данных: `eval_owner_questions.py --sonya <id> --director <id> --oleg <id> --topic <тема>
  [--start ISO --end ISO]`; период по умолчанию — сентябрь 2026.

## Дозаполнение цепочек писем Gmail (`gmail_thread_backfill.py`, 18.12.2026)

Зачем: до 18.12.2026 приёмник Gmail не сохранял `threadId` и `Message-ID`, и
`/context/event` не мог собрать цепочку письма (T0). Живой поллер пишет ключи сам
(`sources.md` → gmail), скрипт дописывает их старым событиям.
Код: `ingestor_gmail/thread_backfill.py` (`run`, `Report`), `thread_store.py`
(`accounts_missing`, `load_missing`, `apply_fields`), CLI — `scripts/gmail_thread_backfill.py`.

Что делает: по каждому ящику с событиями без `metadata.thread_id` запрашивает у Gmail
`messages.get format=metadata` только `threadId`, `Message-ID`, `In-Reply-To` (5 единиц
квоты, 20 запросов/с на ящик), тело письма не скачивает. `--apply` дописывает ключи
(`CAST(:fields AS jsonb) || metadata` — существующие ключи сильнее) и только там, где
`thread_id` ещё нет: повторный запуск продолжает с недоделанного. Удалённое из Gmail
письмо считается в `not_found` и остаётся без ключей. LLM не вызывается. Откат не нужен:
меняется только добавление ключей, остальные поля не трогаются.

```bash
cd /var/www/vera3/infra
RUN="docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts ingestor-gmail \
  python /scripts/gmail_thread_backfill.py"
$RUN --dry-run --limit 20     # по 20 писем на ящик, БД не пишет
$RUN --apply                  # все ящики; ~18 тыс. писем ≈ 15–20 мин
```

Перед дозаполнением накатить миграцию 097 (индексы цепочки и чата WhatsApp).

## Денежные факты и текст вложений (миграция 098, V2, 19.12.2026)

Описание и код — `event-money.md`. Только личные события (`VERA_FINANCE_SOURCES`), LLM
не вызывается, кроме vision для картинок WhatsApp (через Брокер, пауза 1 с).

Порядок на проде, каждый шаг — после проверки предыдущего:

1. Резервная копия: `pg_dump` в буфер сервера, проверка `pg_restore --list` (бэкап забирает NAS).
2. Миграция: `scripts/apply_migration.sh infra/migrations/098_event_money.sql`
   (создаёт таблицу и индекс, данные не трогает). Откат — `DROP TABLE event_money`.
3. Выкат образов `ingestor-gmail`, `media-worker`, `brain-search`; в `media-worker` нужны
   `WA_SOCKET`, том `wa_control` и `VERA_FINANCE_SOURCES` (compose уже содержит).
4. Дозаполнение (одно за раз; второе вернёт «занято», код 2):

```bash
cd /var/www/vera3/infra
G="docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts ingestor-gmail python /scripts"
$G/gmail_attachment_backfill.py --dry-run --limit 20      # счётчики, БД не пишет
$G/gmail_attachment_backfill.py --apply                   # письма с вложениями за 12 мес
docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts media-worker \
  python -m media_worker.wa_media_run --apply             # документы и картинки WhatsApp
docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts ingestor-gmail \
  python /scripts/event_money_backfill.py --apply         # суммы по всему готовому тексту
```

Повтор безопасен: `attachments_done`/`media_text` и `ON CONFLICT DO NOTHING` не дают удвоить
текст или строки. Не запускать вместе с `gmail_thread_backfill.py` (общий лок). Проверка:
`SELECT origin, count(*) FROM event_money GROUP BY 1;` и запрос
`/context/transaction` по известной сумме.

## Переразбор старых писем Jira по diff-разметке (`reingest_jira_diff.py`)

Зачем: до 2026-10-09 письма об изменении описания задач Jira сохранялись из `text/plain`, где
удалённое и добавленное слиты (LAM-264, событие 510796). Живой поллер теперь размечает правки
(`sources.md`, «Jira diff markup»); этот скрипт применяет те же правила к старым событиям.
Код: `ingestor_gmail/reingest.py` (чистое ядро: `EventSnapshot`, `Candidate`, `sender_of`,
`is_jira_event`, `has_diff_markers`, `rebuild_content`, `classify`, `snippet_pair`),
`reingest_store.py` (`load_jira_events`, `embedded_ids`, `write_backup`, `apply_batch`, `rollback`),
`reingest_run.py` (`RunOptions`, `MessageFetcher`, `collect`, `run`), CLI — `scripts/reingest_jira_diff.py`.

Что делает: берёт `source='gmail'` события с отправителем jira@*.atlassian.net
(`metadata.from`, иначе строка `From:` в шапке `content_text`), заново скачивает письмо из Gmail тем
же клиентом, что и поллер (`refresh_access`, `fetch_full_messages`, без новой авторизации), собирает
текст тем же `_format_event`/`_extract_text` и сравнивает с сохранённым. Кандидат — только то событие,
где текст отличается И содержит `[удалено: …]`/`[добавлено: …]`; совпавшее («identical») и без маркеров
(«no_markers») пропускается, поэтому повторный запуск после `--apply` ничего не меняет. Новые события
не создаются, LLM не вызывается (`llm_calls: 0` в отчёте).

```bash
cd /var/www/vera3/infra
RUN="docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts \
  -v /var/lib/vera3-reports:/reports ingestor-gmail python /scripts/reingest_jira_diff.py"

$RUN --dry-run --limit 200            # по умолчанию; БД не пишет, отчёт в /reports
$RUN --dry-run --event-id 510796      # конкретное событие (можно несколько --event-id)
$RUN --dry-run --since 2026-01-01     # по occurred_at

# применение — только после просмотра отчёта dry-run и «да» владельца
$RUN --apply --limit 200
$RUN --rollback /reports/reingest-jira-backup-<ts>.jsonl
```

- Образ `ingestor-gmail` должен содержать код с `reingest*.py` (деплой ветки) — иначе смонтировать
  `-v <ветка>/services/ingestor-gmail/src:/app/src`.
- Отчёт `/reports/reingest-jira-dry-run-<ts>.json`: счётчики (`jira_events_selected`, `candidate`,
  `identical`, `no_markers`, `fetch_failed`), время на письмо, фрагменты «до/после» первых 30 кандидатов,
  `candidate_ids`, оценка эмбеддингов.
- `--apply`: перед каждой пачкой (`--batch`, 50) строки пишутся в `reingest-jira-backup-<ts>.jsonl`
  (id, старые `content_text` и `metadata`, fsync) и только потом UPDATE одной транзакцией;
  `WHERE content_text = <прочитанный>` не даст затереть событие, изменённое между чтением и записью.
  В `metadata` ставится `reingested_at`. `--rollback` возвращает старые `content_text` и `metadata`
  (идемпотентно).
- Полнотекст (GIN-индексы по `to_tsvector(..., content_text)`, миграция 031) пересобирается при UPDATE
  сам. Вектор события строится из `llm_excerpt(content_text)`; перестраивать его не обязательно: смысл
  письма тот же, добавились только маркеры. Если захочется: в отчёте `embeddings` — сколько кандидатов
  имеют вектор и оценка токенов; переэмбеддинг скрипт не запускает. Триаж-выжимка по старому тексту не
  пересчитывается.
- Письмо, удалённое из Gmail, или аккаунт с `needs_reauth` попадают в `fetch_failed` и не меняются.

## Миграция 073: индексы опроса media и ошибок триажа (2026-12-12)

`infra/migrations/073_events_poll_queue_indexes.sql` — два частичных индекса
(`ix_events_media_pending`, `ix_events_triage_error`). Без них media-worker каждые
10 с и повтор ошибок триажа каждые 2 мин делали полный проход по events (2–2,4 с,
114 тыс. буферов, 0 строк). Индексы строятся `CONCURRENTLY`, запись в events не
блокируется; накат: `scripts/apply_migration.sh infra/migrations/073_events_poll_queue_indexes.sql`
после бэкапа. Код не меняется — планировщик возьмёт индексы сам. Проверка: `EXPLAIN`
запроса `_claim_batch` media-worker показывает `Index Scan using ix_events_media_pending`.

Стенд: `tests/integration/test_poll_indexes_migration_pg.py` на CI Postgres. На 200 тыс. строк он
снимает `EXPLAIN ANALYZE` трёх опросов до и после миграции. Миграция катится настоящим
`apply_migration.sh`, сначала с прерыванием: открытая запись в events держит `CONCURRENTLY`,
пока его не оборвёт `lock_timeout`. Тест проверяет порядок восстановления после такого обрыва:
1. Повторный накат находит INVALID-индекс и не пишет миграцию в учёт.
2. Индекс удаляется (`DROP INDEX CONCURRENTLY`).
3. Третий накат проходит: оба индекса valid, миграция записана в учёт.

## Миграция 089: индексы по времени для сводки пульта (2026-12-17)

`infra/migrations/089_room_recent_indexes.sql` — `ix_room_task_events_at` и
`ix_room_messages_created_at`. Их читают `overview_repo.last_seen` и `writer_kinds`
(окно 7 дней без условия на `kind`). Индексы строятся `CONCURRENTLY`, как в 073:
запись в комнату не блокируется. Файл без `BEGIN`. Миграция только добавляет индексы
и идемпотентна. Накат: `scripts/apply_migration.sh infra/migrations/089_room_recent_indexes.sql`.

## Миграция 080: ожидания отправки Claude Duet (2026-12-13)

`infra/migrations/080_telegram_duet_pending.sql` создаёт новую пустую таблицу `telegram_duet_pending`: отправки в Telegram, которые ждут кнопки владельца в боте Веры (см. `telegram-duet.md`). Накатить до выкладки кода: `scripts/apply_migration.sh infra/migrations/080_telegram_duet_pending.sql`. В `.env` нужен `DUET_APPROVAL_SECRET`: случайная строка, создаётся на сервере, выводить её нельзя. Её получают только bot-telegram и ingestor-telegram. Пока секрета нет, бот превью не показывает, а ингестор отказывает в отправке.

## Миграция 082: правила реакции на новые сообщения Telegram (2026-12-13)

`082_telegram_react.sql` создаёт три пустые таблицы: `telegram_react_rules`, `telegram_react_log` и `telegram_react_cursor`. Роли `vera_ro` они не выданы и явно отозваны, включая последовательности. Применять через `scripts/apply_migration.sh` до выкладки кода. Проверка: `has_table_privilege('vera_ro','telegram_react_rules','SELECT') = false`. Код из PR-A ничего не запускает: цикл реакции появится в PR-B и включается только флагом `TELEGRAM_REACT_ENABLED=1`. Описание — в [telegram-react.md](telegram-react.md).

## Telegram. Переход к единому ключу диалога

Патч Astra поверх серии #179, #180, #183 и #184, перенесён на master 2026-12-14. Схема не меняется, поэтому SQL-миграции нет и номер 087 не занимается: старые строки переводит скрипт `scripts/normalize_telegram_chat_ids.py`. По умолчанию он только проверяет и считает, а `--apply` пишет пакетами. Порядок: выкатить код (живой путь сразу пишет маркированный ключ) → бэкап → пробный проход с отчётом (Dot #9337) → разбор исключений → `--apply` → повторный пробный проход с нулевым `would_update`. Подробности и откат — в [telegram-chat-ids.md](telegram-chat-ids.md).


### Гонка замены с ручным перезапуском

При ошибке удаления работающего контейнера выкладка останавливает и принудительно
удаляет контейнер затронутой службы, ждёт три секунды и повторяет её запуск один раз.
Другие ошибки и неудачный повтор остаются основанием для штатного отката.
Серверная приёмка требует пробной выкладки dashboard одновременно с
ручным `docker restart vera3-pult-worker`.


## Проверка медленных запросов PostgreSQL

Миграция 164 добавляет онлайн три индекса: незавершённый триаж по статусу,
журнал действий по агенту, сессии и времени, авторы Telegram-групп по типу
чата, чату и отправителю. Индекс Telegram ограничен источником; тип чата
остаётся ключом, чтобы работали параметризованные списки типов. Индекс
`ix_usage_created_at` уже создан миграцией 029: монитор использует полуоткрытый
диапазон от текущей даты до следующей в часовом поясе сессии базы вместо
приведения каждой строки к дате. Семантика суток сохраняется.

Очередь финансов сравнивает число и максимальный ID подходящих писем за
период, без суммы `xmin`. Добавление, удаление и выпадение письма из условий
меняют отпечаток сразу. Правка содержания, сохраняющая число и максимальный
ID, становится видна при следующей пересборке, не позднее 600 секунд при
следующем чтении. Документы и ответы владельца сохраняют прежнюю проверку.
Голосовой бот проверяет служебные уведомления и сопровождение помощи раз
в 10 секунд; получение новых поручений остаётся раз в 2 секунды в простое.
Пропущенные уведомления остаются в базе и проверяются повторно.

Перед накатом 164 сохранить `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` реальных
запросов из журнала: подсчёт pending, активность конкретной пары агент/сессия,
DISTINCT авторов Telegram-групп и суточный расход. После наката повторить на
тех же параметрах и данных. Планы, длительность и буферы сохранить отдельно
от документации. Синтетическая проверка планов и повторного наката находится
в `tests/integration/test_slow_query_indexes_pg.py`; она не заменяет продовый замер.
Откат индексов — `infra/migrations/rollback/164_slow_query_indexes.down.sql`.
Выполнять через штатный мигратор: он проверяет INVALID после прерывания.

Обслуживание выполняет координатор на действующем сервере: сначала
`ANALYZE events; ANALYZE event_embeddings;`, затем сверить
`pg_stat_user_tables.last_autoanalyze`, `n_mod_since_analyze`, `n_live_tup`,
`pg_class.reloptions` и текущие `autovacuum_analyze_threshold` /
`autovacuum_analyze_scale_factor`. Для больших events и event_embeddings
начальная рекомендация — порог 1000 плюс 0,02 от числа строк. Это предложение,
а не применённая настройка; менять таблицы только после сверки частоты записей
и длительности ANALYZE. Для 620 тысяч строк порог составит около 13,4 тысячи.

На сервере с 7,7 ГБ RAM и 2,6 ГБ занятой подкачки увеличивать память вслепую
нельзя. До согласованного перезапуска снять MemAvailable, swap-in/out,
пиковую память остальных контейнеров, соединения и параллельность запросов.
Условный первый шаг при устойчивом запасе памяти: контейнер PostgreSQL 2 ГБ,
`shared_buffers=512MB`, `effective_cache_size=1536MB`, `work_mem=4MB`,
`maintenance_work_mem=128MB`. После измерения при свободном бюджете возможны
контейнер 3 ГБ, `shared_buffers=768MB`, `effective_cache_size=2GB`.
`effective_cache_size` — оценка планировщика, память не резервирует;
`work_mem` расходуется каждым узлом и параллельным процессом, поэтому
глобально его не повышать из-за одного тяжёлого запроса. Для ОС и остальных
сервисов должен оставаться измеренный запас; если его нет, сначала уменьшить
нагрузку или увеличить память сервера. Compose в этой правке не меняется.

Для статистики сохранить текущий `shared_preload_libraries`, добавить к нему
`pg_stat_statements` (не заменять остальные библиотеки), согласовать окно
перезапуска с координатором и затем выполнить
`CREATE EXTENSION IF NOT EXISTS pg_stat_statements`. Сохранить
`log_min_duration_statement=300` и `track_io_timing=on`; проверить
`pg_settings.pending_restart`. Перезапуск и расширение не выполняются
автоматически миграцией 164.

Приёмка: сравнить равные часовые окна до и после выпуска при сопоставимой
нагрузке и пороге 300 мс. Число медленных запросов должно снизиться минимум
в пять раз, cache hit за окно превысить 95 %. Считать отношение по дельтам
`blks_hit` и `blks_read` из `pg_stat_database`, отдельно записать время снимков
и `stats_reset`; при нулевом знаменателе результата нет. Не подменять часовой
замер накопленными с запуска счётчиками и не сбрасывать общую статистику.
Фиксировать версию выпуска, планы, фактические настройки и результат в карточке.

Browser-only tests must import Playwright inside the test or browser fixture, so
unit collection remains available on runners without the browser dependency.
The names-late console test follows the same import boundary as stats-pause.

### Подготовка exact reuse при ready

Проверка метаданных source proof подготовлена отдельно от включения reuse.
Она требует собственный PR того же workflow, успешные завершённые run и его
текущий attempt, совпадение независимо полученных merge/base/head/tree и два
однозначных непросроченных artifact receipt, привязанных к source run.
Поздний красный или отменённый run, новый attempt и сдвиг master запрещают reuse.
Эта проверка ещё не подключена к workflow и сама не разрешает пропуск заданий:
потребителям предстоит проверить содержимое receipts, все обязательные jobs и
повторно получить source proof перед выпуском. Ready пока выполняет штатный CI.

### Смена версии во время CI исходного PR

При остановке на `Refresh exact PR checkout` журнал указывает ветку, ожидаемый и полученный SHA. Если изменилась вершина PR, проверьте CI новой версии. Если изменилась закреплённая база `master`, запустите весь CI для текущего PR, включая задание `docs`, которое заново определяет базу для последующих заданий.
