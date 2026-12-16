---
schema: gc.build.review.v1
workflow:
  id: v0.2-fleet-and-polish
  formula: plan-review-loop
methodology:
  pack: gc
  name: factory-v4
producer:
  formula: plan-review-loop
  stage: finalize-plan-review
  attempt: 2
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

# Plan Review Report — v0.2-fleet-and-polish

## Verdict

**approved** (Gas City `plan-review-loop` workflow `fd-d6i`, 2 iterations completed).

Both parallel review lanes (`gc.design-implementation-reviewer` feasibility/risk and `gc.gap-analyst` completeness/testability) converged on `verdict: approved` in Iteration 2 with zero blocking findings after `gc.design-author` applied all 9 Iteration 1 fixes.

### Requirements Review Coverage

| ID | Status | Review Result |
|---|---|---|
| `REQ-UX-01` | covered | Approved in Iteration 2 (slug_provider + CLI inference) |
| `REQ-UX-02` | covered | Approved in Iteration 2 (CLI/env/base_path precedence & unit flags) |
| `REQ-UX-03` | covered | Approved in Iteration 2 (warm_prime + sampling… UI fallback) |
| `REQ-FL-01` | covered | Approved in Iteration 2 (BASE-0 frozen DTOs + validators) |
| `REQ-FL-02` | covered | Approved in Iteration 2 (default query "" + collision/reserved slug rules) |
| `REQ-FL-03` | covered | Approved in Iteration 2 (counting invariant + 1/1/1 isolation + key_alias dedup) |
| `REQ-FL-04` | covered | Approved in Iteration 2 (ProxyError + 3xx/404/4xx/5xx/timeout status mapping) |
| `REQ-FL-05` | covered | Approved in Iteration 2 (disjoint zero-CDN XSS-safe Fleet SPA) |
| `REQ-FL-06` | covered | Approved in Iteration 2 (fixed-route precedence + bare slug 404 + problem+json) |
| `REQ-FL-07` | covered | Approved in Iteration 2 (--fleet port 8375 + secret-free systemd unit) |
| `REQ-OPS-01` | covered | Approved in Iteration 2 (non-blocking downstream ops-manual bead) |

## Findings

### Iteration 1 (`verdict: iterate`, all 9 blocking findings resolved in `plan-revisions.md`)
1. **FLEET-3 `ProxyError`**: Defined `ProxyError(status, problem_type, detail)` with pre-scrubbed `detail`, mapped by `FLEET-5` to `application/problem+json`.
2. **FLEET-1 default Coder query**: Changed default query to `""` (no `q` param) so stopped workspaces are discovered and classified client-side per `REQ-FL-03`.
3. **UX-2 `repo_slug` fallback**: Selected `slug_provider` callable on `PRReviewsService` (adding `pr_reviews.py` + `test_pr_reviews.py` to `UX-2`'s disjoint paths).
4. **FLEET-3 status mapping**: Specified `3xx -> 502 upstream_redirect_refused` (no `Location` forwarded), `404 -> 404` scrubbed passthrough, other `4xx/5xx -> 502`, `TimeoutError/socket.timeout -> 504`, applied to both `fetch` and `stream_sse` pre-body.
5. **FLEET-1 / FLEET-5 slug collisions & reserved routes**: Added `<owner>-<name>` disambiguation, >64-char/unresolvable skip with `discovery_error`, reserved `overview`/`events` slugs, fixed-route-first matching, and bare `/api/fleet/<ws> -> 404`.
6. **FLEET-2 counting invariant**: Counted reachable `status="error"` workspaces as unavailable so `running + paused + stopped + unavailable == total_factories`.
7. **Wave 0 `BASE-0`**: Scheduled `BASE-0` (`models.py` + `test_models.py`) explicitly as Wave 0 dependency of `FLEET-*`, `UX-2`, and `CLI-1`.
8. **Concrete edge-case tests**: Enumerated explicit test cases per work item (`BASE-0`, `UX-1`, `FLEET-1..5`, `UX-2`, `CLI-1`).
9. **`LITELLM_API_KEY` non-leakage tests**: Added explicit sentinel non-leakage tests to `FLEET-2`, `FLEET-5`, and `CLI-1`.

### Iteration 2 (`verdict: approved`, 0 blocking findings; non-blocking notes for bead authors)
- `FLEET-5`: import `__version__` from `factory_dashboard`; add a `HEAD` test on a proxied route.
- `UX-2`: route all four `self._repo_slug` uses in `pr_reviews.py` through `slug_provider`.
- Coder targets with `status="starting"` reported as `stopped` (acceptable for v0.2).
- `CLI-1`: include tests for `install_fleet_systemd_unit` (`0644` atomic write, no token) and `--print-fleet-systemd-unit`.

## Verification

- `python3 .gc/scripts/validate_build_artifact.py --schema gc.build.requirements.v1 --path plans/v0.2-fleet-and-polish/requirements.md` — PASS
- `python3 .gc/scripts/validate_build_artifact.py --schema gc.build.plan.v1 --path plans/v0.2-fleet-and-polish/implementation-plan.md` — PASS
- `python3 .gc/scripts/validate_build_artifact.py --schema gc.build.review.v1 --path plans/v0.2-fleet-and-polish/plan-review.md` — PASS
- Gas City `plan-review-loop` (`fd-d6i`) Iteration 2 feasibility (`plan-review-feasibility-iter-2.md`) and completeness (`plan-review-completeness-iter-2.md`) both approved.
