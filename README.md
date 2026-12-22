# Exposure — Starfield x BAND Dark Factory submission (v1)

Four cumulative service stages for the Exposure track, built by an agent band
in a Band room (Planner → Coder → Reviewer), each stage folder a complete,
self-contained service that solves exactly its own stage.

- **Band room:** `Dark Factory` — `f3f8d981-2d6a-43ee-9444-0a74a7f1834f`
- **Full room transcript:** [`room.json`](room.json) (canonical Band full-session export schema)

> **Status — earlier development iteration.** This is the v1 run from
> 2026-12-14/17. Its room transcript contains owner steering messages and
> additional human participants, so it is kept as a reference and is **not**
> the clean-room judged submission. The final clean submission is
> **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)**
> (Dark Factory v7, one human kickoff and no human messages after dispatch).

| Folder | Commit | Shipped checks (host `--base-url` runs) |
|---|---|---|
| `stage-1/` | `d0f6ecd` (initial `8187651` + import fix) | 8/8 |
| `stage-2/` | `718f956` | 12/12 (stage-3/4 probes fail, as required) |
| `stage-3/` | `86d2876` | 6/6 cumulative stages 1–3 pass |
| `stage-4/` | `dcf4b28` | 6/6 cumulative stages 1–4 pass (`s4-02`: contiguous 4) |

**Fresh-clone verification:** `harness check` reports `ok`; an `--all --mode isolated` run against all four stage folders passes stage-1 8/8, stage-2 8/8 + 12/12, stage-3 8/8 + 12/12 + 6/6, and stage-4 8/8 + 12/12 + 6/6 + 6/6 (`highest_contiguous=4`, `overshoot=null`).

## Layout

```text
README.md            this file
FACTORY.md           factory design, seats, costs, failure handling, setup
mandates/            one generic mandate per configured seat
room.json            full-session Band room transcript (Band web export schema)
usage.json           harness usage report (see FACTORY.md for why it is empty)
stage-1/ … stage-4/  service source + Dockerfile + RUN.md per stage
```

## Build and run any stage

Use the stage folder's own `RUN.md` (canonical). In short, from this
repository root:

```sh
docker build -t exposure-stage-1 stage-1
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-1
curl -sS http://127.0.0.1:8080/health   # -> {"status":"ok"}
```

Replace `stage-1`/`exposure-stage-1` per stage. Requirements honoured by every
stage: reads `PORT` from the environment, all dependencies installed at image
build time, no outbound network needed at runtime, state persisted on the
container filesystem across hard restarts.

## Checks

From the kickoff checkout (`starfield-buildathon-2026`, venv activated):

```sh
python -m harness run --track exposure --repo <this-repo> --stage 4 \
  --out <fresh-out-dir>
python -m harness check <this-repo> --track exposure
```

Host run: on this development machine, isolated `--repo` runs without the
Docker shim fail pre-test with the kernel CFS/NanoCPUs limitation, so the band
used host `--base-url` runs against manually started containers during the run.
For isolated-mode verification, put the workspace Docker shim first in `PATH`:

```sh
export PATH=/goinfre/ihavauch/Hackathon_online/band-work/tools/docker-shim:$PATH
python -m harness run --track exposure --repo <this-repo> --all \
  --mode isolated --out <fresh-timestamped-out-dir>
```

Grading runs in isolated mode in the organizers' environment.

## Factory

See `FACTORY.md` and `mandates/`. The short version: a human prompt is dropped
in a Band room; Planner decomposes and hands complete requirements to Coder;
Coder builds, tests and commits; Reviewer independently verifies the exact
commit; Planner freezes accepted increments and reports. A local Hermes seat
advises on Docker/dependency updates off the critical path.

## Related runs

- **[c1p0LL1n0/dark-factory](https://github.com/c1p0LL1n0/dark-factory)** — Dark Factory v7, the final clean-room submission (single human kickoff, four seats, all four stages independently accepted).
- **[c1p0LL1n0/DarkFactory](https://github.com/c1p0LL1n0/DarkFactory)** — Dark Factory v2, a later four-seat development run with owner steering in its transcript.
