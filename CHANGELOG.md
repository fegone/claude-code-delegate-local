# Changelog

All notable changes to `delegate-local` are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed (2026-12-28. slow dsh launches)
- **`submit_dsh` no longer marks a slow launch `lost` after 30 s.** The wait for `launcher.pid` is now 120 s and set by `DELEGATE_DSH_LAUNCH_TIMEOUT_S` (10 to 600). A launcher that exits with an error before that is reported at once. Cancelling a job that has not written the file can take up to the same wait.

### Fixed (2026-12-28. dispatch log, rejected dsh runs, unloaded GLM variant)
- **The dispatch log records every finished job.** One line per job for HTTP, Codex, Antigravity, dsh and Claude, including failures and refused tasks, with `status` and `failure_kind`. The `error_kind` field (a prefix of the error text) is gone.
- **New default log path.** `~/.local/state/claude-delegate-local/dispatches.jsonl` (folder 0700, file 0600). `DELEGATE_LOG_PATH` still wins. The old file is not moved.
- **dsh `status="rejected"`** (blocked patch export) is now `failed` with `failure_kind="export_rejected"` and keeps the reason, tokens and summary.
- **`DELEGATE_DSH_GLM_VARIANT_FILE`** (no default) makes `submit_dsh` refuse the `m5-glm-*` alias of the variant that is not loaded.

### Added (2026-12-19)
- **Mac mini suite guard.** Set `DELEGATE_MINI_SUITE_GUARD=1` to refuse local test runners in delegated jobs and direct suites to `suite-dispatch` or CI.
- **Gemini (agy) `family="helium"`.** `delegate_to_gemini` and `submit_gemini` accept helium with `gemini-helium-{low|medium|high|xhigh}`.

### Changed (2026-12-12. agy jail: clipboard and signals denied, shell stays opt-in)

The agy jail now denies the clipboard (`pbpaste`) and signals to other processes. agy keeps its own `--sandbox` by default (its shell fails, rc 71, nested Seatbelt); `DELEGATE_GEMINI_AGY_SANDBOX_FLAG=0` makes the shell work but exposes login keychain items via `/usr/bin/security`, which agy needs to sign in. `_build_cmd` refuses flag-off without a jail. Measurements in `docs/CODEX-HOST.md`.

### Changed (2026-12-11. Codex `astra` alias now resolves to `gpt-6.3-astra`)

Added `gpt-6.3-astra` to the plan catalog with alias `6.3-astra`; `astra` moves to it and `gpt-6.2-astra` stays as `6.2-astra`. `gpt-6.3-*` requires codex-cli >= 0.177 (0.172.0 did not list it). Tested through the ChatGPT plan with codex-cli 0.177.1, including the three `-c` keys the server passes, after 0.175 restricted `-c` to legacy keys.

- Added the opt-in `DELEGATE_TOOL_PROFILE=async` catalog for CLI job tools and gateway status. Shortened tool documentation in both profiles.
- Monitor completion previews flag recorded truncation with `[trunc]`. Poll with `full=True` for extra diagnostics. Batch results include telemetry and nudge replies on the same opt-in.
- HTTP agent commands always rerun and invalidate cached reads, as do file writes. Private protocol metadata stays out of provider requests.
- Removed unused server code and made the backend probe safe to import. Corrected the documented batch and turn limits.

- HTTP shell and file tools share checkout, job-state, and Git protections. Native file operations use descriptor-relative opens that reject symlinks and hardlinks. Removed the `DELEGATE_ALLOW_PATH_ESCAPE` override. Review agents can only read the checkout.
- Agent definitions must be single-link regular files and are capped at 64 KiB.
- Explicit HTTP model selections stay pinned. Omitting the model enables configured coding defaults and opt-in queue failover.
- HTTP shell scripts use private 0600 files with closed stdin, and Gemini receives prompts on stdin. A live supervisor cleans up subprocess groups. Gemini grants read access to its configured launcher and keeps temp storage private.
- Codex, Gemini, and DSH require the session owner lock before accepting queued jobs.
- Codex receives its prompt on stdin, including context files up to 64 KiB. Empty output files fall back to typed final messages, and verified read-only Codex jobs can share a checkout.
- Submit returns ID-based watcher commands for tagged and untagged jobs. The watcher expires jobs after consecutive missing scans.
- HTTP and Codex deadlines cover admission and execution. Retries stop after progress, and HTTP provider failover requires explicit opt-in.
- Codex bounds version-probe output and refreshes the cached version when the launcher changes.
- Persist adopted jobs before removing the old snapshot and only rewrite snapshots when state changes. DSH releases retained slots after confirming the launcher and its processes exited.
- Suppressed raw provider error bodies and CLI diagnostics in tool errors. Bounded shell output and HTTP read pages, pruned tool history by byte budget, and cached quota log parsing by file modification time.

## [0.8.0] - 2026-11-29

### Added (2026-11-24)
- **Gemini (agy) `family="carbon"`.** `delegate_to_gemini` and `submit_gemini` accept carbon with `gemini-4-carbon-{low|medium|high}`.

### Changed (2026-11-20)
- **Codex defaults to `gpt-6.2-sol` low.** Any effort other than low needs a nonblank `why` (1 to 300 characters), checked after the workdir guards. Above `DELEGATE_CODEX_QUOTA_DOWNGRADE_PCT` (default 70) effort other than low runs as low unless `allow_over_quota`. The quota warning appears above 65%.
- **Shorter results.** `poll_codex` 120 words / 900 chars (`full=True` for 300 / 4000). Failed jobs keep their error up to 4000 chars. `delegate_batch` caps each final response at 900 characters by default. Pass `full=True` to remove that cap. `submit_*` no longer return `watch_hint`.
- **delegate-wait.** Completion lines carry a 450-char preview with `[trunc]` when shortened. With `--all`, `--fail-fast` exits on the first detected failure. `--tag T --expect N` finds jobs by tag so the watcher starts in the same turn as `submit_*` (10-minute lookback, `DELEGATE_WAIT_TAG_LOOKBACK_S`).

### Added (2026-11-20)
- Per-task `tag` in `submit_codex`, `submit_gemini` and `submit_dsh`, with reuse across submissions checked against recent snapshots.
- Codex `context_file` (relative to the workdir, regular file, no symlinks or hardlinks, 64 KiB, UTF-8) and a standard sockets instruction unless `preset="none"` or the task already mentions sockets.

### Added (2026-11-19)
- **Gemini (agy) `family="neon"`.** `delegate_to_gemini` and `submit_gemini` accept `gemini-4-neon-{low|medium|high}`, defaulting to medium. The `xhigh` effort remains unexposed.

### Changed
- Codex alias `sol` now resolves to `gpt-6.2-sol`. Added `gpt-6.2-sol` and `gpt-6.2-astra` to the plan catalog with aliases `6.2-sol` and `6.2-astra`. `gpt-6.2-*` requires codex-cli >= 0.169. `astra` now resolves to `gpt-6.2-astra` too (`gpt-6-astra` stays available by full id).

### Added (2026-11-16)
- **Gemini (agy) `family="hydrogen"`.** Alongside gemini, sonnet, and argon, `delegate_to_gemini` and `submit_gemini` accept hydrogen with `gemini-4-hydrogen-{low|medium|high}`. The `xhigh` effort remains unexposed. Unknown-family errors list hydrogen.

### Added (2026-10-15)
- **Gemini (agy) `family="argon"`.** `delegate_to_gemini` and `submit_gemini` accept `family="argon"`, which maps to `gemini-4-argon-{low|medium|high}` (agy 1.3.5). Same sandbox-exec jail, same quota/failover marker as the other families. Google AI Pro consumer plan: no BAA, never PHI or secrets. Unknown families are still rejected.

### Fixed (2026-10-14)
- **Gemini (agy) with a workdir under HOME (#61).** The jail denied file metadata for the whole HOME, so `stat` and `git` failed in any project under the home directory. Each job now runs agy with a private HOME under `~/Library/Caches/delegate-agy/<pid>-<random>` (0700, swept when the owner pid is dead). The jail can write nothing in the real `~/.gemini` and nothing under `<workdir>/.git`. A 5 s pre-flight refuses a workdir the jail cannot stat, and the job is refused when the repo config carries credentials (remote URL, extraheader, credential.helper, include, insteadOf) or uses git-crypt. Git run by the delegate outside the jail uses `core.hooksPath=/dev/null`, `core.fsmonitor=false` and `GIT_CONFIG_NOSYSTEM=1`. Security vetoed it twice (a writable `agentapi` that ran outside the jail, private homes shared in tmp, `.git` hooks and fsmonitor). Both are closed.
- **dsh jobs with an ok result marked failed (#59).** The runner killed `dsh-herdr.sh` while it waited for `result.json`. It now waits up to 15 s, treats ok/rc 0 as done, and reports the launcher stderr when `launcher.pid` never appears (e.g. "herdr server not reachable").

### Changed (2026-10-14)
- **Gemini default effort is medium (#60)** (`gemini-3.8-flash-medium`). Low and high still work when asked for.

### Added (2026-10-13, Bifrost support)

- `DELEGATE_GATEWAY_FILE` selector file and `scripts/reload-delegate.sh` (#49).
- `DELEGATE_BIFROST_LOCAL_URL`: local models (`local-*`, `ornith*`) can use their own Bifrost base URL (#55).
- `DELEGATE_BIFROST_API=openai`: both Bifrost lanes in OpenAI format to `<base>/v1/chat/completions`, for gateways that publish only that route. Default `litellm` unchanged (#56).
- Gemini 3.8 Flash through the Antigravity CLI (`agy`): `delegate_to_gemini`, `submit_gemini`, `poll_gemini`, `cancel_gemini`, run under a deny-by-default `sandbox-exec` profile and gated by `DELEGATE_GEMINI_ALLOW_DANGER=1` (#53).

### Fixed (2026-10-13)

- Local-lane `max_tokens` is clamped to `DELEGATE_BIFROST_LOCAL_MAX_TOKENS` (default 16384) on Bifrost, so the gateway no longer answers `params_limit` (#57).

### Fixed (2026-10-13)

`delegate_batch` heartbeats every round and survives a cancelled subtask. `DELEGATE_BATCH_TASK_TIMEOUT=0`
means no limit. `delegate_to_provider` defaults to loopback-only hosts. Dsh tools need
`DELEGATE_DSH_LAUNCHER`. New `DELEGATE_FAILOVER=0` switch, and failed-over results carry
`requested_model` / `failover_note`.

### Changed (2026-10-02. Codex job manager, review round 2)

Project identity is the canonical git common dir (linked worktrees share the per-project cap) and
exclusion is per checkout root. Lock-storage failures and invalid caps fail closed. The queue bound
counts slots really free (other servers included). Cancelling before the runner starts finalizes the
job. `returncode=None` is never success. Failures are classified (auth / quota / throttle / infra).
429s trigger a shared account cooldown, up to 3 retries, and an adaptive halving of admission.
`refresh_token_reused` marks `auth_failed` and pauses admission. `poll_codex` reports other live
servers' jobs read-only. Each job gets its own `sqlite_home`, `forced_login_method="chatgpt"` and
staggered launches. Defaults are now 8 global / 6 per project.

### Changed (2026-10-26. Codex default is `gpt-6.1-terra` at effort `low`, #68)

Bench of 24 runs (same four hidden-test tasks, 3 reps, both at low): Terra 6.1 matched Sol 6.1
(17/17, 25/25, 33/34, 58/59 median) in 244 s against 785 s and with 31 % fewer output tokens.
`gpt-6.1-terra` joins the plan models and the `terra` alias points to it. Escalation by hand:
terra low, then sol low, then sol medium. Luna is no longer the default.

### Changed (2026-09-30. Codex default is `gpt-6-luna` at effort `low`)

Bench of 48 runs (4 coding tasks with hidden tests, from a one-file bugfix to a DST-aware cron
parser, 3 reps each): luna-low scored the same as sol-low and sol-medium (94-100%), was 3.2x
faster than sol-low and 5.6x faster than sol-medium, and used the fewest tokens. `medium` never
beat `low` for either model. Defaults are overridable with `DELEGATE_CODEX_MODEL` and
`DELEGATE_CODEX_EFFORT`. Escalation (by hand, visible): luna low, then sol low, then sol medium.

### Added (2026-09-30. `effort` parameter for `delegate_to_codex`)

New `effort` argument (`low`, `medium`, `high`, `xhigh`, `max`. Empty = `~/.codex/config.toml`
default) passed to Codex as `-c model_reasoning_effort="..."` before the `--` terminator. Invalid
values fail before launching. Command construction moved to the pure helper `_codex_cmd`. Result
dicts report `effort`. Docstring fixed: `terra` → `gpt-6-sol`, quota is weekly.
Sol at low does not reason on trivial tasks (measured 2026-09-30).

### Changed (2026-09-30. Codex catalog: gpt-6.1-sol is the new default)

Codex model list synced with the live ChatGPT Plus catalog (codex-cli 0.159.2). Default is now
`gpt-6.1-sol`. Added `gpt-6-sol` and `gpt-6-luna`. Aliases: `sol` → 6.1-sol, `luna` → 6-luna,
`astra`, `6-sol`, `6.1-sol`. `terra` stays on 5.6. `gpt-6.1-*` needs codex-cli >= 0.159: an older
CLI now gets a clear upgrade error instead of an opaque failure (no auto-upgrade).

### Fixed (2026-08-28. El backoff ahora sobrevive a un reinicio del proxy)

Reiniciar LiteLLM (`launchctl kickstart -k`) lo deja **rechazando conexiones nuevas 55-65 s**
medido en un proxy: 65,3 s en un reinicio y 55,4 s en otro, contando el hueco entre
la última petición servida y la primera de después. Uvicorn hace apagado ordenado
(`Waiting for connections to close`), así que deja terminar lo que ya iba a mitad de stream y
rechaza **solo lo nuevo**.

La escalera transitoria sumaba 1+2+4 = 7 s de base, con equal-jitter **hacia abajo**: en la
práctica se rendía entre los 3,5 y los 7 s. Un minuto caído contra siete segundos de
paciencia. Tres despachos de 10-15 turnos murieron por esto en una sola noche, con
`ConnectError: All connection attempts failed`, y el turno en que morían parecía aleatorio
porque marcaba el instante del reinicio, no un punto de ruptura del modelo. Se le echó la
culpa al modelo que tocara estar corriendo.

- **Escalera propia para los fallos de conexión** (`httpx.ConnectError` / `ConnectTimeout`):
  8 intentos con 1+2+4+8+16+32+32 = **95 s** de espera base. No poder abrir el socket casi
  siempre significa "el backend está levantando", no "el backend está roto", y reintentarlo no
  gasta tokens ni pierde trabajo. Mientras que rendirse tira el despacho entero.
- **El jitter de ese caso va hacia ARRIBA**, nunca por debajo de la base: volver antes de
  tiempo es justo el fallo que se quiere evitar.
- **El resto de transitorios no cambian.** Un 429, un 5xx o un corte a mitad de stream siguen
  con la escalera corta. Un test lo fija para que nadie los alargue sin querer.
- **La rama transitoria ahora respeta el deadline del despacho** antes de dormir, como ya hacía
  la de errores HTTP. Con esperas de 32 s eso pasó de detalle a necesario.

`tests/test_connect_backoff.py` fija las dos decisiones. El primer intento fue de 63 s y **el
test lo rechazó**: quedaba 2,3 s por debajo del peor reinicio medido.


### Changed (2026-08-28. Every GLM alias shares one pool of six)

The previous change gave `glm-coding-plan` its own pool of six. When `glm-5-3-flash` was
registered the next day it did not match that entry, so it fell through to the `glm-` family
entry and got a **second** pool of six: twelve concurrent against z.ai, which measured clean
at 6 and rate-limited at 9 (2026-08-18). Both aliases also bill the same flat coding plan, so
two pools only meant spending one quota twice as fast.

- **The `glm-coding-plan` entry is gone, on purpose.** Every `glm-*` alias now resolves to the
  `glm-` family pool, so `glm-coding-plan`, `-think`, `-max` and `glm-5-3-flash` queue against
  the same six slots. `tests/test_provider_pools.py` fails if that entry comes back.
- **`glm-5-3-flash` gained a failover chain** (Qwen 3.8 → DeepSeek Flash → Pro). No GLM appears
  in it: a hop inside the shared pool would queue for the slot that is already full.
- **`glm-5-3-flash` gained an explicit token budget** (65,536). Thinking cannot be disabled on
  this model. z.ai only accepts `thinking.type: "enabled"`. So on the bare default it can
  spend its whole allowance reasoning and return an empty response with no error.

Note for operators: this is a delegate-side pool, not a LiteLLM one. A new alias in
`config.yaml` is only half the job. The proxy key carries its own explicit model allowlist,
and anything missing from it returns `key_model_access_denied` even though the model loaded.


### Changed (2026-08-27. One pool per provider became one pool per model, and a full pool now hops)

Six slots were held **per provider**, so `deepseek-v4-flash` and `deepseek-v4-pro` shared a
single pool of six, as did every GLM variant. A dispatch that found the pool full waited out
the grace period and then failed. Which, from outside, is indistinguishable from a hung
agent.

- **A pool of six per MODEL.** `_provider_key` already picks the longest matching prefix, so
  adding specific entries (`deepseek-v4-flash`, `deepseek-v4-pro`, `qwen-3-8-max`,
  `glm-coding-plan`, `ornith`) makes each one carry its own six while the family entries stay
  as the fallback. Variants of one model still share a pool. `glm-coding-plan`, `-think` and
  `-max` sit behind the same flat plan, so they should queue together.
  The pools remain **global across every open session**: six real files under
  `~/.cache/claude-delegate-local/slots/<bucket>/`, each needing an exclusive `flock`.

- **Failover when a pool is full.** Instead of returning `provider_queue`, the dispatch walks
  a chain of equivalent models: GLM → Qwen 3.8 → DeepSeek Flash → Pro, and Flash **straight to
  Pro**. Flash already bills per token, so hopping to Pro does not turn a flat plan into an
  invoice. For the same reason DeepSeek sits last in every other chain: GLM and Qwen bill $0.
  Fallbacks wait only `DELEGATE_FAILOVER_GRACE` (10s) for their own slot, and wait **outside**
  the first model's semaphore so queuing does not hold a slot others could use.

- **A result that failed over says so**, in `failed_over_from` and `model_used`. A result that
  silently came from another model is how you end up comparing two models and measuring one.

### Security (2026-08-27. Local models and Codex are pinned to themselves)

`NO_FAILOVER_PREFIXES = ("local-", "ornith", "codex", "gpt-")`.

The exclusion keeps local workloads on their configured backend and preserves Codex routing.

The guard filters **the chain itself**, not just the origin, so a table edited later still
cannot route a local model outward. Tested by deliberately putting `ornith` in GLM's chain
and watching it get dropped. The protection does not depend on the table being right.

### Fixed (2026-08-27. The no-failover path crashed instead of returning its error)

Testing the case that must *not* hop (a full `ornith` pool) surfaced an `UnboundLocalError`:
Python deletes the `except ... As X` target when the block ends, so the variable was gone by
the `return` below. It would have fired exactly when the local GPU was saturated. The moment
the delegate most needs to report cleanly.

Caught by taking every `flock` of a bucket for real and exercising all three paths: GLM full
hops to Qwen, GLM and Qwen full reaches DeepSeek, and `ornith` full fails without leaving the
machine.


### Added (2026-08-21. The agent could not see its turn budget running out)

The turn budget was announced **once**, in the system prompt (`Turn budget: N tool-calling
turns`), and never again. An agent does not keep count: it burns turns on slow suites. One
2-minute test run costs a whole turn. And finds out it is out of room when it can no longer
write anything. The result is `turn_limit_pending_tools` with real, uncommitted work lost.

Measured in a sibling session against a 3,085-test project, 10 dispatches across GLM and
qwen at `max_turns` 30–40: **6 of 10 died on the turn limit**. The dispatch that followed a
"commit before verifying" instruction left its work on the branch. The one that interpreted
it loosely **lost 20 minutes without a single line**.

- **A countdown now rides inside the last `tool_result`.** At 3 turns left it says to stop
  and names the command (`git add -A && git commit -m "wip: …"`). On the final turn it says
  no further tools will run and asks the agent to declare what is unfinished. Below the
  threshold it stays silent, so it does not add noise to every result.
  The warning goes **inside the `tool_result` and not as a separate text block**: mixed
  content survives the Anthropic-native path but can be dropped when translating to OpenAI
  format, and this is precisely the message that cannot be lost.
  Re-measured on the same real tasks: **`turn_limit_pending_tools` 6/10 → 0/2**, with one
  dispatch reaching 40/40 turns and still closing `end_turn`, stating which step it left out.
  ⭐ The gain came from **warning at all**, not from the wording. The jump was measured with
  the first, vaguer phrasing.
- **The result now carries the commands' real exit codes**: `bash_calls`, `bash_failures`,
  `last_bash_exit`. The runtime already read `proc.returncode` to show the model and then
  discarded it, so a caller only had the model's word. This is the counterweight to a failure
  measured twice. July with Ornith (self-reported success over red tests) and 2026-08-20 with
  qwen (claimed it could not run `tsc`. a human ran it clean, 3,092 tests green). If a
  dispatch says "tests green" and `last_bash_exit` is not 0, it is reporting something that
  did not happen.
  `incomplete` is **deliberately not** set automatically: a non-zero exit is not always a
  failure (`grep` with no matches exits 1), and a flag with false positives stops being read.

⚠️ **The MCP loads this code once, not per dispatch.** A sibling session ran three rounds on
the old version after the merge without noticing. Restart Claude Code for any change here to
take effect. a cheap check is to ask an agent to quote the warning verbatim and look for
`git add -A`.


### Fixed (2026-08-08, second pass. Why strong models looked weak)

Two bugs that made capable models appear to stall or produce sloppy work on agentic coding
tasks. Both were in this server, not in the models.

- **The loop treated an announced intention as finished work.** It ended on the first turn
  that returned no tool calls: `if not tool_uses: break`. A model that says *"I'll run the
  tests to verify everything works correctly"* and stops was taken at its word. And since
  `final_text` was non-empty and `stop_reason` was `end_turn`, the run reported
  **`success: True`**. Verified on a real dispatch: it closed exactly that way with a parsed
  `to_date` variable never wired into the query it belonged to, and 4 of its own tests
  failing. The loop now prods a tool-less turn up to `MAX_COMPLETION_NUDGES` times
  (default 2, `DELEGATE_MAX_NUDGES`) before believing it, and the result carries `nudges`
  and `resumed_after_nudge`. The latter meaning the agent was demonstrably *not* done when
  it first stopped, so that result deserves suspicion.
- **Anthropic-format backends were never caching anything.** Prompt caching in that format
  is not automatic. It only happens where an explicit `cache_control` breakpoint is set, and
  neither this server nor the LiteLLM config set one anywhere. Every turn of every GLM
  dispatch reprocessed the entire, growing conversation. Three breakpoints are now marked
  `system`, the last tool definition, and the final message. Measured against `api.z.ai`:

  | call | `input_tokens` | `cache_read_input_tokens` |
  |---|---:|---:|
  | first | 3,652 | 0 |
  | second | 4 | 3,648 |

  Deliberately an **allowlist** (`_supports_prompt_caching`: `glm-`, `bedrock-`, `claude-`,
  `anthropic/`). The Anthropic branch also serves `local-*` aliases that LiteLLM forwards to
  an OpenAI-format server. Marking those would drop the marker or 400 the request. Kill
  switch: `DELEGATE_PROMPT_CACHING=0`.

### Investigated and ruled out (2026-08-08)

- **The 30-second idle timeout on `api.z.ai` that cuts long tool calls.** Reported for
  GLM-4.7/5.1 in other harnesses (including opencode), with `tool_stream=True` as the documented remedy. **It does not reproduce here.**
  Tested with streaming and a prompt that makes the model write a large file in a single
  `write_file` call: largest gap between chunks was **5.4 s**, with **zero** gaps above 30 s,
  with and without `tool_stream`. The Anthropic-compatible endpoint already emits tool-call
  arguments incrementally. No change made. a fix for a problem you do not have is just a new
  thing that can break.

### Fixed (2026-08-08)
- **Aliases that reason by default now get the larger token budget, without needing a `-max` suffix.** The auto-bump introduced for deep-reasoning tiers matched only on the `-max` suffix, which left the exact same starvation open for models that reason at high effort out of the box. Measured 2026-08-04: `deepseek-v4-flash` at the 65536 default spent ~16k tokens reasoning and returned an **empty** response on open-ended prompts, reproducibly. The failure the suffix rule existed to prevent, on a model the rule never covered. `deepseek-v4-pro` defaults to high effort too. Both now qualify via the new `HIGH_REASONING_PREFIXES`. Add a prefix there when onboarding a provider whose model reasons by default. Regression test: `tests/test_hardening.py::test_resolve_max_tokens_high_reasoning_defaults`.
- **Test suite is green again (was 9 failing).** Two unrelated causes, both pre-existing:
  - The 8 stream-accumulator tests are `async def` but there was no pytest-asyncio configuration, so pytest collected them and never awaited the coroutines. They passed when the file was run standalone (`python tests/test_streaming.py`) and failed under `pytest`, which is the worst possible split. Added `asyncio_mode = "auto"` to `pyproject.toml`.
  - `run_coro` in `tests/test_hardening.py` calls `asyncio.run`, which clears the current event loop on exit. Since those sync tests run first, they left the async tests in the next file with no loop. So the streaming tests passed alone and failed as part of the suite. `run_coro` now restores the previous loop.
- **`test_local_turns_floor_and_batch` asserted a stale `MAX_BATCH_SIZE == 2`.** The per-provider concurrency change raised the cap to 12 (it is now only a typo guard, not the concurrency limiter) and the assertion was not updated with it.

### Docs (2026-08-08)
- `TROUBLESHOOTING.md`: the empty-response section now explains that the model name often does not signal heavy reasoning, and documents the auto-bump.
- `TROUBLESHOOTING.md`: new LiteLLM gotcha. An alias registered through `/model/new` with an `os.environ/...` api_key is stored **unresolved**, so it lists fine in `/v1/models` and 401s on every real request with an error naming the provider rather than LiteLLM. Define aliases in `config.yaml`.
- `README.md`: guidance on choosing between the DeepSeek tiers (flash as the default for coding/agentic, pro for long reasoning chains), flagged as vendor self-reported benchmarks worth validating locally. Added GLM Coding Plan to the tested-with table.

### Security (audit hardening 2026-07-13)
- **P0. Cross-request key↔URL leak in `delegate_to_provider` fixed.** It used to route to another provider by mutating module globals (`LITELLM_URL`/`LITELLM_KEY`/`DEFAULT_MODEL`/`MODE_TAG`) around an `await`. Under concurrency (`delegate_batch`, two `delegate_to_provider` calls) the coroutines interleaved and one request could send its API key to another request's endpoint. The backend override now travels as **explicit per-dispatch parameters** (`url`/`key`/`mode_tag`) threaded through `_delegate_one_impl` → `_call_backend`. No global is ever mutated. Regression test: `tests/test_hardening.py::test_provider_no_global_race`.
- **Path traversal in `read_file`/`write_file` closed.** Paths are now confined to the agent's `workdir` via realpath (`_safe_resolve`), blocking `../` traversal, absolute-path escape and symlink escape. `DELEGATE_ALLOW_PATH_ESCAPE=1` restores the old unconfined behaviour. `agent_name` is also validated (`^[A-Za-z0-9_-]+$`) so it can't be used to load a `.md` outside the agents dirs.
- **`run_bash` no longer blocks the event loop.** Was `subprocess.run(shell=True)` (synchronous, up to 120 s freezing MCP/batch/progress). Now `asyncio.create_subprocess_shell` with its own process group, bounded concurrency (`DELEGATE_RUN_BASH_CONCURRENCY`), and a timeout that **kills the whole process tree** (was leaving children alive). Kill-switch `DELEGATE_RUN_BASH=0`.
- **SSRF guard on `delegate_to_provider`.** `provider_url` must be http/https. Cloud-metadata and link-local hosts are blocked. Set `DELEGATE_PROVIDER_ALLOWED_HOSTS` for a strict allowlist (localhost/Tailscale remain allowed by default so existing setups keep working).
- **Codex hardening.** `danger-full-access` is gated behind `DELEGATE_CODEX_ALLOW_DANGER=1`. The subprocess runs in its own process group and is killed as a group on timeout/cancellation (no orphaned children). Stdout is drained through a bounded ring buffer (`DELEGATE_CODEX_STDOUT_CAP`, was buffering an unbounded 30-min stream in RAM). Any non-zero exit is now a failure even if a partial message was written.

### Fixed (audit hardening 2026-07-13)
- **Truncated/incomplete streams no longer report `success: True`.** A dispatch that hit the turn limit still wanting tools, was cut off at `max_tokens`, or ended with no text and an `unknown` stop_reason now returns `success: False` (+ an `incomplete` flag). The partial output is still included for diagnosis.
- **Per-turn wall-clock deadline (`DELEGATE_TURN_TIMEOUT`, default 1800 s).** httpx `read=` only bounds the gap between chunks, so a backend dribbling one chunk every few minutes could keep a turn alive forever. Each backend call per turn is now wrapped in `asyncio.wait_for`. a hit is treated as transient (retried).
- **Non-retryable SSE errors fail fast.** Mid-stream `error` events of type `authentication_error`/`invalid_request_error`/`not_found_error`/etc. Are no longer retried 3× (only overload/rate-limit/transport are).
- **Routing prefix match is case-insensitive** (`Grok-4.5` now routes like `grok-4.5`). Base-URL derivation (`_derive_base`) is robust to endpoints not ending exactly in `/v1/messages`.
- **`max_tokens` input is guarded**. Non-int or `<= 0` falls back to the model-aware default instead of crashing the clamp math or sending nonsense to the backend.
- **Shared httpx client is closed on shutdown** via a FastMCP `lifespan` (was leaked).
- **`Retry-After` HTTP-date form is honored** (was seconds-only).
- **`delegate_batch` validates task fields** (string `agent_name`/`task`) instead of assuming and calling `.strip()`. `MAX_BATCH_SIZE` is now env-configurable (`DELEGATE_MAX_BATCH_SIZE`, default 2).
- **`main.py` is a real entrypoint** (`from server import mcp. Mcp.run()`), matching `docs/ARCHITECTURE.md`, instead of a stub print.

### Docs
- Corrected the misleading `max_turns` guidance (local auto = **25**, not 15. The 2026-07-03 benchmark showed 15 breaks iterative coding) and the batch cap (**2**, not 4) in docstrings.

### Added
- **Three-tier reasoning ladder for GLM, DeepSeek V4, and MiniMax M3** in `examples/litellm.example.yaml`, so you can dispatch by difficulty instead of defaulting everything to one setting: `glm-coding-plan` / `-think` (16K budget) / `-max` (32K budget). All on the same flat-rate plan endpoint, thinking costs $0 extra. `deepseek-v4-pro` (reasoning_effort: high, explicit) / `-max` (effort: max). `minimax-m3` (thinking: enabled, explicit. M3 has no high/max tiers, just enabled/adaptive/disabled). New "Reasoning tiers" section in `docs/CONFIGURATION.md` documents the pattern and every gotcha found getting it working end-to-end.

### Fixed
- **`glm-*` aliases were silently routed through the wrong format, killing thinking with no error.** `_OPENAI_FORMAT_PREFIXES` included `"glm-"`, forcing every GLM alias through `/v1/chat/completions`. But the GLM Coding Plan alias in `litellm_params` points at Z.ai's **Anthropic-native** endpoint (`api.z.ai/api/anthropic`), not an OpenAI-compatible one. Routing it through the OpenAI-format path made LiteLLM translate OpenAI→Anthropic with `drop_params:true`, which silently strips the alias's configured `thinking` param. Verified live: `glm-coding-plan-think` vs plain `glm-coding-plan` produced near-identical output (211 vs 196 tokens) through `/v1/chat/completions`. Vs. a real multi-thousand-character thinking block through `/v1/messages` with the *exact same alias*. This means every `glm-coding-plan-think`/`-max` dispatch through this MCP up to now was quietly running with **no real extended thinking**, despite the config looking correct and Testing it manually via `/v1/messages` (which showed thinking working). Because that manual test bypassed the MCP's own routing table. Fixed by removing `"glm-"` from the prefix list. **Requires an MCP server restart to take effect.**
- **`deepseek-v4-pro-max` (and any `-max`-tier alias) could return a completely empty response** if the caller didn't pass a big enough `max_tokens`. The model spends its whole budget on reasoning with nothing left for the answer (verified: default 65536 → 0 tool calls, empty `final_response`). `max_tokens` now defaults to `None` (was `65536`) across `delegate_to_local_agent`/`delegate_batch`/`delegate_to_provider`, and `_delegate_one_impl` auto-bumps the default to 150000 for any model alias ending in `-max`. An explicit `max_tokens` from the caller always wins.
- **DeepSeek routing was silently broken for anyone testing/using it over `/v1/messages`** (the Anthropic-format route this MCP actually uses). With the `openai/` provider prefix, LiteLLM 1.83.9 bridges that route through the Responses API, which DeepSeek's endpoint doesn't implement. a silent 404 that looked like a config problem. Fixed by switching to the native `deepseek/` provider prefix. Also updated the deprecated `deepseek-chat`/`deepseek-reasoner` model ids (removed 2026-07-24) to `deepseek-v4-flash`/`deepseek-v4-pro`.
- **Coding agents no longer fail with "model not found" on backends that don't serve a hardcoded coding alias.** The coding-agent auto-route previously defaulted to a fixed alias, which was sent to any backend (e.g. GLM/Z.ai via `/v1/messages`) and rejected.

### Notes (gotchas worth knowing, no code change)
- **DeepSeek's `reasoning_effort` (`high` vs `max`) is silently discarded by LiteLLM 1.83.9** (`DeepSeekChatConfig.map_openai_params`. Confirmed by reading the installed source) and collapsed to a single generic `thinking: {"type": "enabled"}`. Right now, `deepseek-v4-pro` and `deepseek-v4-pro-max` behave **identically** on the wire. There is no real effort differentiation for DeepSeek until LiteLLM ships a fix. GLM's tiers are unaffected. GLM uses a numeric `budget_tokens`, a different mechanism entirely, and that one genuinely works (once routed correctly, see the Fixed entry above).
- **Test GLM/DeepSeek thinking via `/v1/messages`, never `/v1/chat/completions`, when probing LiteLLM directly** (bypassing this MCP). `drop_params: true` silently strips the `thinking` param when a request comes in OpenAI-format and gets translated to an Anthropic-native endpoint. You'll see zero reasoning tokens and wrongly conclude thinking is broken, when really you tested the wrong route. This exact confusion is what hid the `glm-*` routing bug above for one full session before it was caught.
- **Don't apply the DeepSeek `deepseek/`-provider fix to MiniMax.** Switching `minimax-m3` to the native `minimax/` prefix (instead of `openai/`) breaks `/v1/messages` entirely for M3 (hard 404). Tried and reverted live, 2026-07-06.

### Changed
- **Coding-agent auto-route is now opt-in and provider-agnostic.** `DELEGATE_LOCAL_CODING_MODEL` defaults to `DELEGATE_LOCAL_MODEL` (no rewrite). Set it to a coder-tuned alias **that your backend actually serves** to split coding onto a different model. Removed vendor-specific defaults from `server.py`.

## [0.7.1] - 2026-10-17

### Added
- `delegate-wait`: stdlib read-only completion watcher with streaming, `--all`, `--json`, timeout and dead-owner detection. Submit tools return a ready-to-run `watch` command for Monitor/background Bash notifications.
- Gemini atomic per-server snapshots and owner locks in `~/.gemini-jobs`, cross-server polling, and dead-session `killed_on_restart` recovery.

### Security
- Sanitize and bound every watcher text field and nested JSON string. Strip terminal controls, bidi/format controls and line separators.
- Reject workdirs overlapping any provider's default/overridden state directory after realpath resolution (`workdir_forbidden`). Explicitly deny state-directory writes in Gemini profiles.
- Make the real-HOME guard attribute new state/cache entries to pytest and descendant PIDs, ignoring live foreign delegate writers. Retain child PIDs at spawn and check the process tree at session end. PID-less entries require recent mtime and a test-process open-file owner. Add foreign/self/child PID regressions and two guard mutations.
- Isolate test HOME/state/locks/sessions/caches before collection imports providers, with a real-HOME collection-only regression covering `Library/Caches/delegate-agy`.
- Redact persistence and job-runner exceptions to class, errno and canonical OS description, omitting filenames and arguments. Offline guard-removal coverage: **41 mutations**.

### Fixed
- All job pollers expose persistence errors (also stderr), truncation flags/full character lengths and `very_short_run` warnings. Empty Codex completions warn `empty_response`.
- Codex jobs queued over 120 seconds under account auth failure terminate with `failure_kind=auth`.
- DSH rejects `status=ok` with a nonzero result rc. Gemini jail git-config refusals carry `failure_kind=jail_git_config` and a remediation hint without weakening the jail.

## [0.6.1] - 2026-06-17

### Added
- **GLM Coding Plan (Z.ai) preconfigurado** en `examples/litellm.example.yaml` como alias `glm-coding-plan` (modelo `glm-5.2`) vía el endpoint Anthropic-compatible `https://api.z.ai/api/anthropic`. Tarifa plana, **prompt-caching automático server-side** (igual que MiniMax M3 / DeepSeek, sin configurar nada). El alias no lleva prefijo `openai/gpt/deepseek/qwen`, así que el MCP lo rutea por `/v1/messages` (formato Anthropic), que es lo que ese endpoint espera. ⚠️ En LiteLLM se usa `glm-5.2` plano. El sufijo `[1m]` da error contra este endpoint (verificado en vivo).
- **Nueva sección "Activating the GLM Coding Plan (Z.ai)"** en `docs/CONFIGURATION.md`: pasos exactos para activarlo (solo `export ZAI_API_KEY` + reiniciar LiteLLM), nota sobre el routing por prefijo, y la variante de 200K (`glm-5.2` sin `[1m]`).
- `ZAI_API_KEY` añadida a la lista de env vars del config de ejemplo.

## [0.6.0] - 2026-06-17

### Fixed
- **`read_file` ya no atrapa a los agentes en un loop de truncado.** Antes cortaba a 8.000 chars sin forma de leer el resto → archivos grandes (controllers de 600-900 líneas) eran ilegibles y el agente quemaba turnos re-leyendo lo mismo (caso real: 538K tok IN / 1.8K OUT en una tarea multi-archivo con MiniMax M3). Ahora `read_file` acepta `offset`/`limit` (rangos de línea), devuelve contenido **con números de línea** y un encabezado `[líneas N-M de TOTAL]`. Al cortar (~50KB, `MAX_READ_CHARS`) indica `read_file(path, offset=…)` para continuar sin re-leer.

### Changed
- **`max_turns` por defecto ahora es AUTO según el backend.** `max_turns=0` (nuevo default) resuelve a **15 para modelos locales** (`local-*`, MoE-A3B con techo de ctx ~262K) y **25 para cloud** (MiniMax M3 512K, DeepSeek, Sonnet/Opus). Un valor explícito sigue mandando. Reemplaza el viejo default fijo de 15 que era muy bajo para review multi-archivo en cloud.
- **`run_bash`**: tope de stdout 4.000→12.000 y stderr 2.000→4.000 chars (para que `grep -n` sobre archivos grandes no se corte).
- **`CONTEXT_SCOPE_HINT`** ampliado: regla anti-loop. Leer archivos grandes por rangos dirigidos con `offset/limit`, preferir `grep` para localizar, NUNCA re-leer un rango, y **sintetizar temprano** antes de agotar el presupuesto de turnos.

### Notes
- El problema NO era prompt caching (lo que el agente pidió como #1): `minimax-m3` es cloud (`api.minimax.io`), no hay KV-reuse local que activar, y el caching solo habría abaratado un loop que de todos modos no convergía. La causa raíz era el truncado sin rangos de `read_file`.

## [0.5.0] - 2026-05-24

### Added
- **New tool `delegate_batch(tasks)`**. Dispatch up to 4 agent tasks in parallel via `asyncio.gather`. Each task is a dict with the same fields as `delegate_to_local_agent`'s parameters: `{agent_name, task, workdir?, max_turns?, model?, max_tokens?}`. Returns per-task results in input order with aggregate `success`, `batch_size`, `successes`, `failures`, and `elapsed_s` (close to time of slowest task, not sum). Hard cap matches typical local backend parallel slot count (4). For more, split into multiple calls. When the same `agent_name` is reused across tasks, the call benefits from KV-cache prefix reuse on shared system prompt (~30-50% prompt-processing savings on llama.cpp local backends).
- Documentation: new "Parallel batch dispatch" section in `docs/BEST-PRACTICES.md` covering the new tool, the limitation with Claude Code sub-agents, and the direct-HTTP `asyncio.gather` workaround for sub-agents that can't use MCP.
- README + README.es: tools table includes `delegate_batch` with rationale. New "Note on `delegate_batch` and sub-agents" subsection clarifies the Claude Code architectural constraint.

### Changed
- Internal refactor: extracted the single-agent dispatch loop from `delegate_to_local_agent` into `_delegate_one_impl`, shared by both `delegate_to_local_agent` (public tool, unchanged signature/behavior) and `delegate_batch` (new tool). No behavior change for existing callers.

### Notes
- `delegate_batch` is only callable from the **main orchestrator session** that has the MCP registered. Claude Code sub-agents launched via the native `Agent`/`Task` tool do not inherit parent MCP servers. Sub-agents needing parallel local dispatch should use `httpx.AsyncClient` + `asyncio.gather` directly against the LiteLLM endpoint (example in `docs/BEST-PRACTICES.md`).
- All other v0.4.x defaults preserved: HTTP timeout 1800s, `DEFAULT_MAX_TURNS = 15`, `CONTEXT_SCOPE_HINT` auto-injected, `max_tokens` default 65536.
- Failed tasks within a batch do not abort the batch. Each task is isolated with `try/except`, and the failed result dict lands in `results[i]` with `success: False` and an `error` field so the caller can decide what to do.

## [0.4.1] - 2026-05-24

### Changed
- `DEFAULT_MAX_TURNS` lowered back from **25 → 15** based on a same-day follow-up validation. v0.4.0 raised this to 25 reasoning that "multi-step sprints commonly need >15 turns". That reasoning is correct for cloud backends, but **MoE-A3B local backends** (e.g., Qwen3.6 35B-A3B) with strict per-slot context (~262K) hit context saturation around turn 25 with realistic ~10K-token-per-turn accumulation. The original v0.4.0 incident (real-world: 6-task sprint with 5 TS files + 355-line SQL migration) timed out **exactly at turn 25**. 15 is the validated sweet spot for MoE-A3B local backends and protects new users with default backends. Cloud users should pass `max_turns=25` (or higher, up to 40) explicitly when calling.
- Docstring on `delegate_to_local_agent.max_turns` updated with per-backend guidance (MoE local = 15, cloud = 25-30, short tasks = 5-10).
- Inline comment above `DEFAULT_MAX_TURNS` documents the rationale of the change for future maintainers.

### Notes
- `HARD_MAX_TURNS = 40` unchanged. Callers can still request up to 40 turns.
- Other v0.4.0 features (1800s timeout, `CONTEXT_SCOPE_HINT` in system prompt, `docs/BEST-PRACTICES.md`) are unchanged and continue applying.
- If you adopted v0.4.0 and want to preserve the higher default for your cloud usage, pass `max_turns=25` (or whatever you prefer) in your delegate calls.

## [0.4.0] - 2026-05-24

### Added
- `docs/BEST-PRACTICES.md`. New guide for orchestrators dispatching multi-file sprints. Covers empirical thresholds for when to split work (>25K tokens initial prompt, >3 files, >300 LOC, >20 projected turns), KV-cache prefix reuse for parallel dispatches (~30-50% prompt processing savings when the same agent name is reused across parallel workers), scope-bounded prompts (~15-25% context savings), and an estimated-savings table from a real incident.
- Built-in **context-scope hint** automatically injected into every delegated agent's system prompt (`CONTEXT_SCOPE_HINT` constant in `server.py`). Tells the agent: "if your task references more than 3 files or more than 300 lines, split mentally into sub-steps of ≤3 files each. Don't keep accumulating files in context across turns." Mitigates the symptom that triggered this release.
- README.md / README.es.md: new "Best practices" / "Buenas prácticas" section linking to the new doc.

### Changed
- `httpx.AsyncClient(timeout=...)` raised from **240s → 1800s** (4 min → 30 min). Real-world incident: a 6-task sprint with 1 SQL migration (355 LOC) + 5 TypeScript files dispatched to a 35B-A3B MoE local backend hit ReadTimeout at turn 25 as the slot's 262K-token ceiling approached. The HTTP client cut the request before the model finished generating. A higher default gives breathing room for legitimate large tasks. The real fix is splitting work (see BEST-PRACTICES.md).
- `DEFAULT_MAX_TURNS` raised from **15 → 25**. Hard cap unchanged at 40. Multi-step sprints with tool calling commonly need >15 turns. 25 is a more honest default. Lower it explicitly for known-short tasks.
- `pyproject.toml` version field corrected from `0.1.0` (which had been stale since initial bootstrap) to `0.4.0`. Matches the CHANGELOG.

### Fixed
- Removed personal/proprietary references from `server.py` comments and docstrings (project-specific names, vendor-specific hardware mentions). Replaced with generic descriptions. No functional change.

## [0.3.1] - 2026-05-23

### Changed
- `docs/CONFIGURATION.md` example frontmatter now uses `model: claude-sonnet-4-6` (explicit) instead of `model: sonnet` (alias), with an inline explainer about why. Avoids accidentally guiding users into the Claude Code alias inheritance bug.

### Added
- `docs/TROUBLESHOOTING.md` new section: **"Sub-agent fails with `Usage credits required for 1M context`"**. Documents the upstream bug where Claude Code sub-agents inherit the parent's `[1m]` tier through `model: sonnet` alias, resulting in `claude-sonnet-4-6[1m]` which is not included in Max plans. Includes a one-liner bulk-fix bash command. Note: this is a Claude Code issue, not a `delegate-local` issue, but documented here because most users of this MCP also use Claude Code's native `Agent` tool.

## [0.3.0] - 2026-05-23

### Added
- `max_tokens` is now a parameter of `delegate_to_local_agent` and `delegate_to_provider`. Default raised to **65536** (doubled from 32768). Pass a higher value for very large outputs. Lower if your backend has a stricter cap.
- `examples/litellm.example.yaml`. Ready-to-use LiteLLM config with 9 providers (local llama.cpp, Ollama, DeepSeek Pro/Flash, OpenAI, OpenRouter, Bedrock Sonnet/Llama, Anthropic direct). Copy, replace `sk-CHANGE-ME` and required env vars, run.
- `docs/TROUBLESHOOTING.md`. Common errors and fixes, lessons learned from real bugs we hit during development, and a dedicated **"For AI agents"** section with setup checklist for AI assistants helping users configure this MCP cold on a new machine.

### Changed
- Internal `_call_backend` default `max_tokens` raised from 32768 to 65536 to match the new public default.
- `docs/CONFIGURATION.md` expanded with "Setting up LiteLLM from scratch" walkthrough and "Adding a new provider" step-by-step.

## [0.2.0] - 2026-05-23

First public release.

### Added
- MIT LICENSE.
- Bilingual README (English + Spanish).
- `docs/ARCHITECTURE.md`, `docs/CONFIGURATION.md`, `docs/EXAMPLES.md`.
- CONTRIBUTING and CHANGELOG.
- Thinking-mode support: `reasoning_content` from DeepSeek V4 and OpenAI o1-style models is preserved as a `{"type": "thinking", "thinking": "..."}` content block between turns. Required for multi-turn dispatches against thinking-enabled models. LiteLLM rejects requests where `reasoning_content` is dropped from the assistant message history.

### Changed
- `max_tokens` default raised from 4096 to **32768**. Necessary to accommodate both reasoning and content output for thinking-mode models, and to support large monolithic outputs (validated with 884 LOC Pac-Man, 775 LOC calculator, single-shot).
- Sanitized docstrings and default URL for public release. No more project-specific references in code.

### Validated with
- `local-qwen-3-6-35b` (Qwen3.6 35B-A3B via LiteLLM + llama.cpp). Single and multi-turn ✅
- `deepseek-v4-pro` (via LiteLLM + DeepSeek API). Single and multi-turn ✅
- `deepseek-v4-flash` (via LiteLLM + DeepSeek API). Single and multi-turn ✅
- `bedrock-sonnet-4-6`, `bedrock-llama4-maverick` (via LiteLLM + AWS Bedrock). Single and multi-turn ✅

## [0.1.0] - 2026-05-22

Initial implementation. Not yet published.

### Added
- MCP server with stdio transport via FastMCP.
- Three tools: `delegate_to_local_agent`, `list_local_agents`, `local_backend_status`.
- 3-tier agent lookup: project `.claude/agents/` → project `.claude/skills/<name>/SKILL.md` → global `~/.claude/agents/`.
- Dual-format HTTP layer: routes `deepseek-*` / `openai-*` / `gpt-*` / `qwen-*` to `/v1/chat/completions`, everything else to `/v1/messages`.
- Internal Anthropic-style content block normalization for uniform agent loop.
- `delegate_to_provider` for ad-hoc routing to non-default backends.
- Agent tool calling: `read_file`, `write_file`, `run_bash` with size/timeout caps.

## Gateway selector (mock tests)

- **Nuevo** `DELEGATE_GATEWAY=litellm|bifrost` (default `litellm`, hoy sin cambios. Valor
  desconocido = error de arranque) + `DELEGATE_BIFROST_URL`, `DELEGATE_BIFROST_VK_LOCAL` y
  `DELEGATE_BIFROST_VK_CODE` (virtual key por carril: local/ornith → LOCAL, resto → CODE).
  Ruta siempre `/litellm/...`. Volver a litellm = un env var.
- **`response_model` ya no va vacío**: los dos lectores SSE capturan el
  `model` del `message_start`/primer chunk, se leen las cabeceras `x-bifrost-routing-info-*`
  y el tool devuelve `response_model` + `fallback_note` (`answered_by: X (requested Y)`)
  cuando contesta otro modelo, además de `routing_info` y el campo en el dispatch log.
- **`DELEGATE_RESEND_REASONING` pasa a `auto`**: replay del reasoning del
  assistant previo solo para `deepseek-*`. `1` lo fuerza a todos y `0` lo apaga. A los
  providers que rechazan esos campos nunca se les envían.
- Las pruebas con mocks cubren el selector.

### Fixed (revisión de seguridad del selector)

- **Tests restaurados**: el cambio del selector borró 10 tests de `tests/test_context_pruning.py`
  (dedup de args, json truncado, `read_file`, la que protege la API key del backend…). Vuelven
  todos, idénticos a `main` salvo la expectativa de
  `test_reasoning_de_turnos_pasados_no_se_reenvia_por_default`, que codificaba el default viejo
  y ahora espera el replay de `auto` para `deepseek-*` (se conserva el nombre por historia).
- **Suite independiente del orden**: las pruebas del selector usan un loop propio por prueba (y
  `run_coro` ya no lee el loop global que otros ficheros dejan cerrado). En orden inverso
  también se restauran los parches de `test_hardening.py`, que fugaban `_load_agent`.
- **El replay del reasoning lo decide el modelo que RESPONDIÓ, no el pedido**:
  cada turno del historial se marca con su `response_model`. Si el gateway hizo fallback
  (pedimos `deepseek-*` y contestó `glm`), el reasoning no viaja. Ruteo desconocido => no se
  envía nada (fail-safe).
