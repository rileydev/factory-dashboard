---
schema: gc.build.decomposition.v1
workflow:
  id: v0.2-fleet-and-polish
  formula: build-full-factory
methodology:
  pack: gc
  name: factory-v4
producer:
  formula: decomposition-base
  stage: decompose
  attempt: 1
status: approved
trace:
  upstream:
    - path: plans/v0.2-fleet-and-polish/implementation-plan.md
      hash: sha256:bf3de1abf8264d05cbebea4fe000c8f29a69e498257975a32f0f2281f38f791c
      ids:
        - REQ-UX-01
        - REQ-UX-02
        - REQ-UX-03
        - REQ-FL-01
        - REQ-FL-02
        - REQ-FL-03
        - REQ-FL-04
        - REQ-FL-05
        - REQ-FL-06
        - REQ-FL-07
        - REQ-OPS-01
  coverage:
    - id: REQ-UX-01
      status: covered
    - id: REQ-UX-02
      status: covered
    - id: REQ-UX-03
      status: covered
    - id: REQ-FL-01
      status: covered
    - id: REQ-FL-02
      status: covered
    - id: REQ-FL-03
      status: covered
    - id: REQ-FL-04
      status: covered
    - id: REQ-FL-05
      status: covered
    - id: REQ-FL-06
      status: covered
    - id: REQ-FL-07
      status: covered
    - id: REQ-OPS-01
      status: covered
---

# v0.2-fleet-and-polish Decomposition

## Summary

The approved implementation plan is decomposed into 9 runnable code beads (implementation convoy `fd-10m`) plus 1 non-blocking `ops-manual` bead kept outside the convoy. Every code bead has disjoint `proposed_paths`, verifies 100% offline, and is labeled `factory-ready`. Dependencies mirror the plan's wave schedule. No new implementation choices were introduced; each bead points at its plan section as the source of truth.

Requirement coverage (all covered):

| ID | Status | Work items |
|---|---|---|
| `REQ-UX-01` | covered | UX-2, CLI-1 (fd-reo, fd-xy8) |
| `REQ-UX-02` | covered | BASE-0, UX-2, CLI-1 (fd-csn, fd-reo, fd-xy8) |
| `REQ-UX-03` | covered | UX-1, UX-2 (fd-nkw, fd-reo) |
| `REQ-FL-01` | covered | BASE-0 (fd-csn) |
| `REQ-FL-02` | covered | FLEET-1 (fd-yuf) |
| `REQ-FL-03` | covered | FLEET-2 (fd-oz3) |
| `REQ-FL-04` | covered | FLEET-3 (fd-k3t) |
| `REQ-FL-05` | covered | FLEET-4 (fd-809) |
| `REQ-FL-06` | covered | FLEET-5 (fd-4k9) |
| `REQ-FL-07` | covered | CLI-1 (fd-xy8) |
| `REQ-OPS-01` | covered | OPS-1 (fd-nbg, non-blocking ops-manual, outside convoy) |

## Selected Downstream Formulas

- Code beads (`factory-ready`): drained by the standard implementation formulas via `gc.input_convoy_id` / `gc.build.implementation_convoy_id` = `fd-10m`. Risk `high` items (FLEET-3, FLEET-5) map to the `thorough` lane; `low` items to `quick`.
- `OPS-1` (`ops-manual`): manual, not drained by any formula.

## Implementation Convoy

- Convoy ID: `fd-10m` ("v0.2-fleet-and-polish implementation"), created fresh for this workflow (not the source/launch convoy).
- Members: `fd-csn`, `fd-nkw`, `fd-yuf`, `fd-oz3`, `fd-k3t`, `fd-809`, `fd-reo`, `fd-4k9`, `fd-xy8`.
- Waves: Wave 0 `BASE-0`; Wave 1 `UX-1`, `FLEET-1..4` (FLEET-* after BASE-0); Wave 2 `UX-2`, `FLEET-5`; Wave 3 `CLI-1`.

## Work Items

Work item | Bead | Wave | Risk | Depends on | Proposed paths | Verification
--- | --- | --- | --- | --- | --- | ---
BASE-0 | `fd-csn` | 0 | low | none | `src/factory_dashboard/models.py`, `tests/unit/test_models.py` | `pytest -q tests/unit/test_models.py`
UX-1 | `fd-nkw` | 1 | low | none | `telemetry.py`, `static/app.js`, `tests/unit/test_telemetry.py`, `tests/unit/test_static_ui.py` | `pytest -q tests/unit/test_telemetry.py tests/unit/test_static_ui.py`
FLEET-1 | `fd-yuf` | 1 | low | BASE-0 | `fleet_discovery.py`, `tests/unit/test_fleet_discovery.py` | `pytest -q tests/unit/test_fleet_discovery.py`
FLEET-2 | `fd-oz3` | 1 | low | BASE-0 | `fleet_aggregator.py`, `tests/unit/test_fleet_aggregator.py` | `pytest -q tests/unit/test_fleet_aggregator.py`
FLEET-3 | `fd-k3t` | 1 | high | BASE-0 | `fleet_proxy.py`, `tests/unit/test_fleet_proxy.py` | `pytest -q tests/unit/test_fleet_proxy.py`
FLEET-4 | `fd-809` | 1 | low | BASE-0 | `static/fleet.html`, `static/fleet.css`, `static/fleet.js`, `tests/unit/test_fleet_ui.py` | `pytest -q tests/unit/test_fleet_ui.py`
UX-2 | `fd-reo` | 2 | low | BASE-0, UX-1 | `server.py`, `pr_reviews.py`, `tests/unit/test_server.py`, `tests/unit/test_pr_reviews.py` | `pytest -q tests/unit/test_server.py tests/unit/test_pr_reviews.py`
FLEET-5 | `fd-4k9` | 2 | high | BASE-0, FLEET-1, FLEET-2, FLEET-3, FLEET-4 | `fleet_server.py`, `tests/unit/test_fleet_server.py` | `pytest -q tests/unit/test_fleet_server.py`
CLI-1 | `fd-xy8` | 3 | low | BASE-0, UX-2, FLEET-5 | `cli.py`, `tests/unit/test_cli.py` | `pytest -q tests/unit/test_cli.py`
OPS-1 | `fd-nbg` | post | ops-manual | CLI-1 (non-blocking) | none (manual host deployment) | manual live verification

All source paths above are under `src/factory_dashboard/` unless prefixed with `tests/`. Every code bead additionally runs `ruff check`, `ruff format --check`, `pyright`, and the full `pytest --cov-fail-under=80` suite.

### Skipped Work

None. All plan work items are represented.

### Blocked Work

- `OPS-1` (`fd-nbg`) requires live `personal-coder` VM access and a host-local `0600` `CODER_API_TOKEN`; it is labeled `ops-manual`, excluded from the convoy, and blocks no code bead. Any code bead that finds acceptance blocked solely by external environment must emit `EXTERNAL_BLOCKER: <reason>`.

### Ambiguities

None recorded.
