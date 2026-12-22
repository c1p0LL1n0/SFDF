# Factory design: prompt → finished application on Band

This factory turns one human prompt in a Band room into a built, tested,
committed application — with no human steering after the prompt. It was
exercised end-to-end on the Exposure track (four cumulative stages, all
accepted below) and is described here generically enough for another team to
stand it up for a different problem.

## Room and run status

- **Band room:** `Dark Factory` — `f3f8d981-2d6a-43ee-9444-0a74a7f1834f`
- **Transcript:** `room.json` — full session export (7,518 unique messages/events; 44 human text messages and additional human participants).
- **Status:** earlier v1 development iteration (2026-12-14/17). The room
  transcript records owner steering, checkpoints and participant changes, so
  this repository is kept for reference and is **not** the clean-room judged
  submission. The final clean submission is
  **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)**
  (v7: one human kickoff, four seats, no human messages after dispatch).

## Pipeline

1. **Prompt.** The human posts one message in the room mentioning the lead
   seat. A good prompt is ~40 lines: goal, deliverable paths, complete
   requirements, constraints (runtime limits, ports, offline runtime),
   acceptance checks, and increment order if the work has stages.
2. **Plan.** The lead reads the prompt completely, creates one shared task per
   increment, and never opens a later increment's requirements until the
   previous increment is implemented, verified, committed and frozen.
3. **Build.** The implementation seat is the sole editor of the deliverable
   folder. It receives the complete requirements repeated in the handoff
   (never a pointer to room history), builds from scratch — or copies the
   previous frozen increment forward when told — tests locally, commits, and
   posts the full hash plus exact commands/results.
4. **Verify.** The lead hands the exact commit with the complete requirements
   and the builder's evidence to the verification seat, which builds from a
   clean copy, runs the supplied checks itself, probes requirements the checks
   do not cover, and posts accepted, or rejected with concrete reproductions.
5. **Loop or freeze.** Rejection goes back to the builder unchanged; the loop
   repeats until acceptance. On acceptance the lead freezes the increment
   (no edits without a new instruction through the lead) and posts the final
   report: revision, delivered scope, exact checks, remaining risks.

Standing rules baked into every seat's own instructions: coordinate only in
the room by literal `@handle`; every handoff repeats complete requirements;
build to the specification, not to supplied checks; never edit checks; nobody
asks the human anything after the prompt — blockers are recorded with evidence.

## Seats (as configured for this run)

| Seat | Handle | Harness / Model | Role in the pipeline |
|---|---|---|---|
| Planner | `@42viri/planner` | OpenCode / `nvidia/mistralai/mistral-large-4-1t-a52b` | Lead: prompt → plan → handoffs → freeze → report. Never writes code. (Started on a free OpenCode model; rotated to NVIDIA after the build closed.) |
| Coder | `@42viri/coder` | OpenCode / `nvidia/mistralai/mistral-large-4-1t-a52b` (template) | Sole editor: builds, tests, commits, evidence. Created mid-run when the first builder seat exhausted its free quota on every model (see Failures). |
| Reviewer | `@42viri/reviewer` | OpenCode / `nvidia/nvidia/nemotron-3.5-lightning-30b-a3b` | Primary verifier: clean build, supplied checks, own probes, verdict. Accepted all four stages. |
| Hermes | `@42viri/hermes` | Hermes Agent (local) / Mistral Large 4 via NVIDIA NIM custom provider | Non-critical update advisor: prioritized Docker base-image and dependency update decisions. Advisory only; reserve verifier on explicit request. Moved off verification after proving too slow there. |
| Watcher | `@42viri/watcher` | OpenCode / `nvidia/nvidia/nemotron-3.5-lightning-30b-a3b` | Seat-health monitor: model availability and quota evidence per seat; swaps only on confirmed quota failures. |
| Builder | `@42viri/builder` | OpenCode / `nvidia/moonshotai/kimi-k3.1-pro` | Original implementation seat; quota-blocked mid-run and superseded by Coder. Remains in the room history with its mandate. |

Mandates in `mandates/` are deliberately generic (how the factory works, never
what a specific problem needs) and match the instructions loaded into each
seat; track-specific detail lives only in room handoffs.

Model-rotation note: templates alone did not change resumed live sessions
(they kept reporting the previous free models — recorded in the room at the
time). The fix that worked was setting the model on the room thread itself
(`band runtime settings --host-session <room-session> --model <id>`) plus a
runtime restart, after which fresh sessions report the NVIDIA models above.
No seat runs an OpenCode Zen free model anymore; Hermes runs its own local
harness on the same NVIDIA endpoint, so the band is not single-harness.

## Standing up this factory for a new problem

Prerequisites: Band Desktop account; Docker; Python ≥ 3.12 for the harness
venv (`python -m playwright install chromium` for browser checks).

1. Create the seats above (3+ distinct seats suffice; ours adds Watcher).
   Give each seat its mandate file as standing instructions (Band owner
   instructions for OpenCode seats; for a local Hermes seat, the Band
   registration flow plus a role section in its `SOUL.md`).
2. Providers: OpenCode with free models needs no keys. For an NVIDIA NIM
   provider in OpenCode, add a custom provider to `~/.config/opencode/opencode.json`:

   ```json
   { "provider": { "nvidia": {
       "npm": "@ai-sdk/openai-compatible",
       "name": "NVIDIA NIM",
       "options": { "baseURL": "https://integrate.api.nvidia.com/v1",
                    "apiKey": "<from local key file, never committed>" },
       "models": { "mistralai/mistral-large-4-1t-a52b": { "name": "Mistral Large 4 (NVIDIA)" } }
   } } }
   ```

   Then point a seat at it, e.g.
   `band runtime template set --as <owner/handle> --runtime-model nvidia/mistralai/mistral-large-4-1t-a52b --apply-and-restart`
   and update that seat's mandate `Model:` line in the same commit.
3. Local Hermes (optional advisor seat): install only under a large data disk
   (here `/goinfre/ihavauch/.hermes`), never into a small system home:
   `HERMES_HOME=/goinfre/<you>/.hermes bash hermes_install.sh --non-interactive`
   with `UV_CACHE_DIR`/`UV_PYTHON_INSTALL_DIR`/`XDG_CACHE_HOME` also redirected
   there; configure its custom provider to the same NIM endpoint
   (`hermes config set model.provider custom`, `model.base_url`,
   `model.default`, key in `$HERMES_HOME/.env` mode 600); register it with the
   official Band bootstrap (`BAND_AGENT_NAME` preset, key from env/file only),
   start `hermes gateway run` detached, set `group_sessions_per_user=false`
   and `BAND_ALLOWED_USERS=<owner id>`, add it to the room.
4. Create a fresh room, add every seat, verify two seats exchange `@handle`
   messages with replies in both directions, then post the single prompt.
   Do not steer afterwards.

## Evidence for this run

- Stage 1 `8187651` + import fix `d0f6ecd` — 8/8 shipped, Reviewer accepted, refrozen.
- Stage 2 `718f956` — cumulative 8/8 + 12/12, stages 3–4 probes fail (no overshoot), accepted.
- Stage 3 `86d2876` — cumulative 26/26, accepted (first by slow Hermes attempt handed over; completed by Reviewer).
- Stage 4 `dcf4b28` — cumulative 32/32 (`s4-02`, contiguous 4), accepted.
- Toy track was rehearsed first in a separate practice room/repository.

## Failures encountered and handled

- **Free-tier quota exhaustion** hit the first builder seat on every model
  rotation (429 `provider.free-limit` with ~1h retry windows), then a fresh
  seat on the exhausted model too. Recovery: evidence-based rotations, then a
  fresh implementation seat (Coder) on a responsive model; Watcher seat added
  to monitor quota/model health with evidence-only swaps.
- **Hermes too slow as verifier** (>15 min unfinished on stage 3): moved to the
  non-critical update-advisor role; Reviewer resumed primary verification and
  finished stage 3 in minutes. Its partial findings were posted before handover.
- **Server restart** killed both the Band daemon and the Hermes gateway
  mid-verification: daemons restarted, tasks resumed from room/board state,
  verification re-dispatched cleanly.
- **Isolated-mode host limitation**: during this v1 run, `--repo`/isolated
  harness runs without a Docker shim failed pre-test on this machine
  (`NanoCPUs … kernel does not support CPU CFS scheduler`), and were recorded
  as evidence; host `--base-url` runs against manually started containers
  provided the claimed-stage evidence. A workspace Docker shim (dropping
  `--cpus` for rootless Docker) was added later; see README for the
  isolated-mode verification command.
- **Latent stage-1 import defect** (meta primary-key collision on
  `POST /_test/import`, found via stage-2 evidence and fixed only in the
  stage-2 copy at the time): reopened stage-1 for a one-line fix through the
  normal loop (Coder commit `d0f6ecd`, Reviewer re-verification incl. import
  roundtrip, Planner refreeze). Stages 2–4 already carried the fix.

## Costs and time

- Money: $0 subscription. Planner/Reviewer/Coder ran on OpenCode Zen free
  models and an owner-provided NVIDIA NIM API key (free-tier limits; usage was
  not separately metered). Hermes ran locally on this machine.
- `usage.json` is the harness-generated report; it lists 0 sessions because it
  reads Claude Code/Codex session logs, while these seats are OpenCode/Band
  runtimes — token/cost truth for OpenCode seats is in the providers' own
  dashboards, not in that file.
- Wall time, Exposure room: first dispatch 2026-12-14 18:08Z to final freeze
  22:28Z (≈4h20m including quota waits, a server restart, and the stage-1
  defect loop). The toy rehearsal and environment setup preceded it the same day.

## Related runs

- **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)** — final clean v7 submission.
- **[c1p0LL1n0/DarkFactory](https://github.com/c1p0LL1n0/DarkFactory)** — later v2 development run with owner steering.
