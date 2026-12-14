# Exposure — Starfield x BAND Dark Factory submission

Four cumulative service stages for the Exposure track, built by an agent band
in a Band room (Planner → Coder → Reviewer), each stage folder a complete,
self-contained service that solves exactly its own stage.

| Folder | Commit | Shipped checks (host `--base-url` runs) |
|---|---|---|
| `stage-1/` | `d0f6ecd` (initial `8187651` + import fix) | 8/8 |
| `stage-2/` | `718f956` | 12/12 (stage-3/4 probes fail, as required) |
| `stage-3/` | `86d2876` | 6/6 cumulative stages 1–3 pass |
| `stage-4/` | `dcf4b28` | 6/6 cumulative stages 1–4 pass (`s4-02`: contiguous 4) |

## Layout

```text
README.md            this file
FACTORY.md           factory design, seats, costs, failure handling, setup
mandates/            one generic mandate per configured seat
room.json            unchanged full-session Band room download (added at submission)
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

Host note: on this development machine, `--repo`/isolated runs fail before any
test with the kernel CFS/NanoCPUs limitation; the band therefore used host
`--base-url` runs against a manually started container (still the shipped
suites, still claimed-stage results above) and recorded the isolated failure
as evidence. Grading runs in isolated mode in the organizers' environment.

## Factory

See `FACTORY.md` and `mandates/`. The short version: a human prompt is dropped
in a Band room; Planner decomposes and hands complete requirements to Coder;
Coder builds, tests and commits; Reviewer independently verifies the exact
commit; Planner freezes accepted increments and reports. A local Hermes seat
advises on Docker/dependency updates off the critical path.
