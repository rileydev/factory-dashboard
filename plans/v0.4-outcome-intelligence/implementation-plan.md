# Software Factory Outcome Intelligence Plan (`factory-outcomes.v1` / `v0.4.0+`)

**Status:** Implementation-Ready Master Plan (Read-Only Research & Architecture Synthesis)  
**Target Stack:** Gas City (`gc-factory-drain` v4.3+) · Coder (`personal-project` / `personal-coder`) · Beads (`bd` / Dolt) · GitHub + Mergify + AWS RunsOn · LiteLLM · `factory-dashboard` (`v0.4.0`–`v0.6.0` building strictly on `v0.3.0`)  
**Synthesized from:** Live codebase & production-telemetry audits across `harold/factory-dashboard`, `rileydev/factory-dashboard`, `coder-templates`, and 4 domain designs (`flow_lead` #25, `autonomy_lead` #26, `quality_lead` #27, `econ_lead` #28).

---

## 1. Executive Summary & Outcome Definition

### 1.1 Why Outcome Intelligence (and Why Not Duplicate `v0.3.0`)
`factory-dashboard` **`v0.3.0`** already ships foundational telemetry: `DiskMountMetrics`, `TelemetrySample` (360-sample ring buffer), `HostTelemetrySnapshot`, concurrency-weighted sweep-line LLM cost attribution (`analytics.py`), live Beads epic joins, per-task/per-epic/per-project/hourly-daily-monthly cost & wall-clock rollups, and formula-safe CSV exports.

However, raw activity and basic spend rollups cannot answer the executive question: **is our Software Factory reliably shipping sticky production outcomes faster, more autonomously, and more cheaply — without creating hidden rework or human babysitting?**

`v0.4.0+` adds an **Outcome Intelligence layer (`factory-outcomes.v1`)** strictly **on top of `v0.3.0`** with zero schema breakage and zero duplicated rollups.

### 1.2 Live Empirical Baseline (`rileydev/factory-dashboard`, v0.1.0–v0.3.0)
Our pre-design audit of live factory data (`21` shipped `factory-ready` beads, `77` drain runs, `145` `R_lean` review transcripts, `50` AWS RunsOn CI runs, `$138.08` LiteLLM spend) proved the immediate diagnostic value of this 7-dimension model before writing a single line of code:

| Dimension | Live Observed Baseline (`rileydev/factory-dashboard`) | Root Cause Immediately Diagnosed |
| --- | --- | --- |
| **Speed / Flow** | Bead E2E lead `p50=12.9m / p90=161.9m / p95=240.8m`; PR cycle `p50=27.4m / p90=93.9m`. **86–97% of slow PR time** spent in `open→ready_for_review` (Draft-hold), vs `53s` CI + `111–144s` Mergify. | Draft-hold + human `/retry` latency is the binding constraint — not builder speed or CI. |
| **Quality & Governance** | Dual-chair `R_lean` disagreement is **60.4% (32/53)** — **100% one-sided** (`32` `chair1-astra` `REQUEST_CHANGES` vs `chair2-opus` `APPROVE`; `[P1]` tags: `134` vs `14`). **81.0% (17/21)** draft-bounce rate. RunsOn CI = `100%` (`0.0` GH-hosted min). | Severe `chair1-astra` false-positive calibration skew + 5 `tempfile` harness crashes (`6.6%`) + 3 `.gc/visual-check.sh` fixture fixes. |
| **Autonomy** | Naive merge rate = `100%`, but **True Autonomy Rate (`L0+L1`) = 28.6% overall** (`22.2%` in v0.2.0 → `50.0%` in v0.3.0 so far); `8` L3 overrides (`4` gate, `4` pre-Mergify), `1` L4 takeover (`fd-csn`), `22` `/retry` commands (`HSPAO = 1.71`). | Factory is operating in the **"Over-Gated Grind"** quadrant (high test quality, low autonomy due to review-gate friction). |
| **Unit Economics** | Cash compute `C_direct = $6.77/bead` (`$6.74` LLM + `$0.01` CI + `$0.02` infra), **51.1% (`$69.71`) spent in Draft-Polish rework** (`Rework Multiplier = 2.13×`). Estimated human steering `~3.7h` (`~$27.75/bead` @ `$150/hr`) = **~80% of fully loaded cost (`$34.52/bead`)**. | Fixing `chair1-astra` convergence and Draft Polisher churn cuts *both* ~50% of LLM spend and ~80% of human steering tax. |

> [!IMPORTANT]
> **Two Live Dashboard Bugs Uncovered During Audit (Fixed in Phase 1 / `v0.4.0`):**
> 1. `src/factory_dashboard/analytics.py:437` sets `first_try_merged = merged and len(group) == 1 and not last.is_resume` where `merged = bool(merged_sha) or live == "closed"`. A PR drafted on attempt 1 and manually closed/promoted by a human falsely scores `first_try_merged=True`. **Fix:** Require `last.outcome == "merged"` and `merge_sha != ""` and no override signal.
> 2. `src/factory_dashboard/pr_reviews.py:29-30` only parses legacy `- Verdict:` lines, silently missing v4.3's line-1 `# R_lean <bid> r<n> <chair> (<ts>) APPROVE|REQUEST_CHANGES` header (`gc-factory-drain:686`). **Fix:** Support both formats.

---

### 1.3 Canonical Definition of a "Completed Outcome" (By Work Line)

Raw commits, opened PRs, LOC, and token spend are **inputs/activity**, never outcomes. An item counts as a **Completed Outcome** ONLY when it satisfies its work-line acceptance criteria AND enters a **matured survival window (`7d` / `30d`)** where reverts/escapes retroactively dock its Quality & Qualified Autonomy credit:

| Work Line | Canonical Unit | Exact "Completed Outcome" Criteria | Survival / Stickiness Verification | Explicitly Excluded (Not Outcomes) |
| --- | --- | --- | --- | --- |
| **1. Feature Delivery** | **Primary:** Shipped Convoy/Epic (user-visible capability)<br>**Execution:** Merged Feature Bead/PR (`invest:feature` / `feat:`) | Merged to `main` via Mergify/PR (`state=MERGED`, `merge_sha != ""`) **AND** linked Bead `status=closed` **AND** reached production/release boundary (GitHub Release tag for apps/libs, active Deployment for web/API, or merged `main` + green post-merge CI for continuous-CD repos). | `7d` & `30d` non-reverted, no P0/P1 escaped bug bead, `< 60%` unplanned line deletion (`git blame`). | Draft PRs, closed-unmerged PRs, planning wisps (`gc-wisp-*`), polish passes, zero-diff commits, trivial `< 15` LOC splits without parent convoy closure. |
| **2. Bug / Incident Fix** | Merged Bug Bead/PR (`issue_type=bug`, `invest:bug`, `fix:`/`hotfix:`) | Root-cause fix merged to `main` with regression test (or verified CI green), linked bug Bead `status=closed`, **AND** released/deployed to the affected environment. | **No reopen / no repeat regression** on the same module/bug within `14d` & `30d` (`Reopen_Rate = 0%`). | Superseded fix attempts, flaky-CI reruns without code fix, diagnostic-only commits. |
| **3. Infra / KTLO / Factory Ops** | Merged Ops/Infra/Debt Bead/PR (`invest:ktlo`, `invest:debt`, `chore:`/`ci:`/`refactor:`, `ops-manual`) | Merged to `main`, required policy gates green (`RunsOn 100%`, `shellcheck`/tests pass), **AND** for templates/host services: promoted via `scripts/push-template` / `scripts/install-fleet-dashboard` (GitHub Deployment / Coder template active version). | **No rollback / no main CI breakage / no harness exception spike** (`> 2%`) within `7d`/`14d`. | Routine bot lockfile bumps that fail CI, paused/aborted drain waves, manual hot-patching of workspace state not committed to git. |

**Anti-Bead-Splitting Rule (Global Invariant):**
Every bead-level throughput, cycle-time, autonomy, and unit-cost headline metric MUST be displayed alongside **Convoy/Epic-level rollups** AND **Complexity-Weighted Outcome Points** (`XS=0.5`, `S=1`, `M=2`, `L=4`, `XL=8`, derived from non-generated files + non-test net LOC + lane, with optional bead `effort_tier` override). Splitting 1 feature into 10 tiny beads automatically trips **`BEAD_FRAGMENTATION_WARNING`** (`beads_per_convoy > +40%` while `$/convoy` or `convoy_lead_time` stays flat/worsens, OR `XS` share `> 35%`).

---

### 1.4 The 1-Screen Executive Balanced Scorecard

No single metric is ever read in isolation. Every speed or cost metric sits beside its paired quality, autonomy, and governance counterweight:

| Pillar | Primary Executive KPI | Paired Anti-Gaming Counterweight | Target (Healthy) | Alert (Action Required) |
| --- | --- | --- | --- | --- |
| **1. Speed / Flow** | **E2E Lead Time (`p50 / p90`)** + **Flow Efficiency %** | **Convoy Lead Time** + **PR Survival (30d)** | Bead `p90 <= 180m`; Flow Eff `>= 35%` | `p90 > 240m` or Flow Eff `< 25%` or Draft-hold `> 40%` |
| **2. Quality & Stability** | **Change Failure Rate (`CFR 30d`, Agent vs Human)** & **30d Unplanned Line Survival** | **Test-Deletion / Skip-Marker Guard** + Matured sample `n` | `CFR < 8%` (`<= Human + 2pp`); Survival `>= 90%` PR / `>= 85%` Line | `CFR >= 10%` or Revert `>= 5%` or Main CI break `> 2%` |
| **3. Autonomy** | **Qualified Autonomy Rate (`QAR = (L0+L1) ∩ Survived ∩ FullGates`)** & **True Autonomy (`TAR`)** | **`GATE_RELAXED` Flag** + **Manual-Line Share (`ops-manual`)** + **Convoy Autonomy** | `TAR >= 60%`; `QAR >= 55%`; `HSPAO <= 0.5` | `TAR < 40%` ("Over-Gated Grind") OR `TAR >= 60% & Survival < 90%` ("Silent Defect Factory") |
| **4. Unit Economics** | **Direct Cash Cost / Shipped Outcome (`C_direct`)** + **Human Steering Min / Outcome (`H_proxy`)** | **$/Shipped Convoy** + **Rework Multiplier** + **Unattributed Spend Ratio** | Rework `<= 1.35×`; Net Yield `>= 85%`; Unattributed `<= 15%` | Rework `> 1.8×` or Unattributed `> 20%` or Fragmentation Warning |
| **5. Investment Balance** | **4-Bucket Combined Mix** (`Features / Bugs / Debt / KTLO`) | **Unclassified %** + **Maintenance-Erosion Treadmill Ratio** | Features `>= 55%`; Unclassified `<= 15%`; Erosion `< 45%` | Erosion `> 45%` (2 wks) OR Treadmill `ΔMaint/ΔOut >= 0.70` |
| **6. Predictability & Capacity** | **Convoy Say/Do Ratio** + **Binding-Constraint Badge** | **Scope Creep %** (frozen `created_at + 1h`) + **Descoped Count** | Say/Do `>= 80%`; Conflict/Mem Starvation `< 10%` | `HUMAN_BANDWIDTH_BOUND` (`needs-owner p90 > 4h`) or `MEM_BOUND > 15%` |
| **7. Governance** | **Policy Gate Compliance** (`RunsOn`, `Protected-Path`, `A4_GC_Optimal`, `Socket`, `Secrets`) | **Chair Disagreement & Skew** + **Flaky CI/Visual Rate** + **Override CFR** | `100%` policy gates (`0.0` GH-hosted min, `0` leaks); Skew `< 0.70` | ANY non-RunsOn min, secret hit, or protected-path touch; Skew `>= 0.70` |

---

## 2. Complete 7-Dimension Metrics Matrix & Shared Attribution Contracts

### 2.1 Cross-Cutting Contracts (Solved Once for All 7 Dimensions)

#### A. Actor & Provenance Disambiguation (Solves the `rileydev` / `harold` Identity-Aliasing Trap)
In personal Coder workspaces, `gc-factory-drain` authenticates with the owner's `GITHUB_TOKEN` (`rileydev`) and commits as workspace git user `harold`. **Never** segment Agent vs Human by `author.login` or `user.type` alone.
- **PR / Commit Cohort (`agent_gc`, `agent_bb`, `human`):**
  - `agent_gc`: PR `headRefName` matches `^hta/gc/`, OR merge subject matches `^Merge pull request #\d+ from [^/]+/hta/gc/`, OR PR body contains ``Bead ID: `<bid>` `` matching `drain-runs.jsonl.merge_sha`, OR (Phase 2) commit carries trailer `X-GC-Actor: factory-drain`.
  - `agent_bb`: PR `headRefName` matches `^bb/`.
  - `human`: all other first-parent commits/PRs on `main`.
- **PR Comment / Commit Author Disambiguation (within `hta/gc/*` PRs):**
  - **Phase 1 (heuristic, `[AVAILABLE_TODAY]`):** Bot comments match `_BOT_MARK_RE` (`### R_lean Feedback`, `### Draft Polish Pass`, `Draft polish pass.*zero diff`, `<!-- gc-visual-evidence -->`, `Gas City shepherd`, `user.type == "Bot"`). Factory commits match `^(?:feat\(factory\):|fix\(factory\): (?:polish|checkpoint) #\d+|fix\(ci\): resolve CI )` or `committer.login == "web-flow"` / `mergify[bot]`.
  - **Phase 2 (deterministic, `[SMALL_PLUMBING]` post-`ct-tnv`):** Unified hidden comment marker `<!-- gc-bot:v1 kind=<kind> bead=<bid> -->` on all drain PR comments, git trailers `X-GC-Actor: factory-drain` + `X-GC-Stage: build|polish|checkpoint|ci-fix`, and `pushed_shas[]` recorded in `drain-runs.jsonl`. Any untrailed / unattested commit pushed to `hta/gc/*` deterministically classifies as **Human Code Edit (`L4`)**.

#### B. Zero-Manual-Bookkeeping Failure Attribution (Solves the 48% File-Churn False Positive)
Naive same-file touch within 7d produced a **47.6% false-positive rate** on `factory-dashboard` due to planned sequential `feat` beads on hub files (`models.py`, `server.py`). All post-merge quality metrics therefore use a **3-tier automated attribution pipeline** on the Fleet host:
1. **Tier A — Revert:** Commit matches `^Revert "` or `This reverts commit ([0-9a-f]{7,40})`, OR a single commit deletes `>= 60%` of an originating PR's added non-blank lines within `30d`.
2. **Tier B — Hotfix:** Commit/PR merged within `72h` (sensitivity `7d`) with prefix `fix:`/`hotfix:` or label `hotfix`/`regression`/`incident` → `git blame -L` on deleted/replaced hunks at `C^` maps back to originating PRs merged within `14d` (`>= 50%` overlap = primary blame, else fractional).
3. **Tier C — Escaped Defect (Bug Bead):** Bead with `issue_type="bug"` or label `bug`/`regression`/`escaped-defect` created after originating `merged_at` → linked via Beads `dependencies` (`discovered-from`/`causes`) or explicit `#PR`/`<bead_id>`/`<sha>` ref, falling back to **SZZ-lite** (`git blame` on the bug's fix PR at `C^`).
4. **Planned vs Unplanned Filter:** Edits by a non-`fix:` PR whose bead shares a parent epic/convoy or `blocks` DAG edge with the originating bead are classified as **planned evolution**, excluded from unplanned rework and unplanned line survival.

---

### 2.2 Master 7-Dimension Metrics Matrix

*(Gap classes: `[AVAILABLE_TODAY]` = pure compute on existing local/API data, 0 drain edits; `[SMALL_PLUMBING]` = bounded schema/API addition or open bead `ct-tnv`/`ct-33h`/`ct-c29`; `[NEW_INSTRUMENTATION]` = Fleet SQLite warehouse, CI summary artifacts, or new deploy events.)*

#### Dimension 1 — Speed / Flow (End-to-End, p50 / p90 / p95 + sample `n`)

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **1.1 E2E Bead Lead Time** | `t_merged_or_closed - bead.created_at` (`p50/p90/p95`, closed `task`/`bug`) | `p90 <= 180m` / alert `> 360m` | `bd list --all --json` + `drain-runs.jsonl` + GH `PR.mergedAt` | `[AVAILABLE_TODAY]` (Beads); `[SMALL_PLUMBING]` (`PR.mergedAt` + `ct-c29`) | Always paired with **Convoy Lead Time** & median PR diff size (`files`, `LOC`). |
| **1.2 Ready-to-Claim Queue Wait** | `bead.started_at - max(bead.created_at, max(dep.closed_at for blocks deps))` | `p90 <= 30m` / alert `> 90m` | `bd list --all --json` (`created_at`, `started_at`, `dependencies[blocks]`) | `[AVAILABLE_TODAY]` | Separates true factory queue wait from intentional DAG dependency wait. |
| **1.3 Active Delivery Cycle & PR Cycle** | Active: `t_merged - started_at`; PR: `PR.mergedAt - PR.createdAt` (split `first_pass` vs `draft_polished`, `agent` vs `human`) | Active `p90 <= 90m`; PR `p50 <= 15m` | Beads + GH `pulls?state=closed` (`createdAt`, `mergedAt`, `headRefName`) | `[SMALL_PLUMBING]` (`pr_reviews.py` + Fleet GH collector) | Paired with `CFR(30d)` & `TAR` so teams cannot waive reviews to shorten PR cycle. |
| **1.4 8-Stage Time-in-Stage Breakdown** | `queue_wait_s` + `build_s` + `local_checks_s` + `visual_qa_s` + `r_lean_review_s` + `draft_hold_wait_s` (idle wait minus active polish `wall_s`) + `ci_wait_and_fix_s` + `merge_queue_s` (+ `merge_to_release_s`) | Draft-hold `< 25%` of PR cycle (alert `> 40%`); Mergify `p90 <= 20m` | `ct-33h` `phase_timings_s` + `ci_cycles` in `drain-runs.jsonl` + GH `issues/{n}/timeline` + GH Releases | `[SMALL_PLUMBING]` (`ct-33h` + Fleet GH timeline collector) | Sum of active + wait stages must reconcile to E2E lead time (no hidden dark time). |
| **1.5 Flow Efficiency (%)** | `sum(active_processing_s) / (t_merged - t_unblocked)` | Target `>= 35%` / alert `< 25%` | Derived from `1.2` + `1.4` (coarse today via `sum(wall_s)`) | `[AVAILABLE_TODAY]` (coarse); `[SMALL_PLUMBING]` (exact post-`ct-33h`) | Prevents claiming "fast builds" when PRs sit idle in Draft-hold for hours. |
| **1.6 Adapted DORA: Release/Deploy Freq & Lead Time** | Releases/Deployments per 7d/30d; Lead time `t_release_or_deploy - first_commit_ts` (`p50/p90/p95`, segmented `agent` vs `human`) | App: `>= 1/wk`; Infra/Web: on merge / track trend | GH `releases` + `git tag --contains` + GH Deployments (`push-template` / deploy workflows) | `[SMALL_PLUMBING]` (Releases); `[NEW_INSTRUMENTATION]` (Deployments) | Excludes draft/pre-releases & empty tag bumps; requires `>= 1` merged PR. |

#### Dimension 2 — Quality & Stability (Matured Cohorts, Agent vs Human)

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **2.1 Change Failure Rate (`CFR 7d/30d`)** | `\|{P in Matured(W) : >=1 attributed Revert, Hotfix, or EscapedBug within W}\| / \|Matured(W)\|` | `< 8%` & `<= Human + 2pp` / alert `>= 10%` | Fleet bare git mirror (`git blame`) + GH PRs + Beads `issue_type=bug` | `[AVAILABLE_TODAY]` (reverts/hotfixes); `[SMALL_PLUMBING]` (SZZ-lite bugs) | Matured denominator only (`merged_at <= now - W`) + show `n` beside `%`. |
| **2.2 Revert, Hotfix & Main CI Breakage Rates** | `reverted_PRs/merged`; `hotfix_triggering_PRs/merged`; `failed_main_push_CI / total_main_push_CI` | Revert `< 2%` (alert `>= 5%`); Hotfix `< 5%` (`>= 10%`); Main CI `0%` (`> 2%`) | Git history + GH Actions `runs?branch=main&event=push` | `[AVAILABLE_TODAY]` (Fleet auditor) | Manual-revert fallback (`>= 60%` added lines deleted in 1 commit) defeats disguised reverts. |
| **2.3 Escaped Defect Rate & Severity Density** | `attributed_bug_beads(W) / \|Matured(W)\|` (split `P0/P1` vs `P2/P3`) & `bugs / KLOC_added` | `P0/P1 = 0%`; Total `< 5%` | `bd list --all --json` (`issue_type=bug`, `priority`, `dependencies`) + SZZ-lite | `[SMALL_PLUMBING]` | SZZ-lite links bugs automatically even if operator forgets `discovered-from` edge. |
| **2.4 Pre-Merge Churn (`Draft_Bounce_Rate`)** | `\|{b in Attempted : >=1 outcome=="draft"}\| / \|Attempted\|` + `p50/p90` polish passes | `< 30%` / alert `> 40%` (live: `81%`) | `drain-runs.jsonl` + `draft-polish-state.json` | `[AVAILABLE_TODAY]` | Paired with `CFR(30d)` so lowering bounce rate by rubber-stamping triggers alert. |
| **2.5 Post-Merge Unplanned Rework (`7d/14d/30d`)** | `% added non-blank lines in PR P modified/deleted within T days by non-planned commits` (`Rework_Lines_Td`) + semantic fix churn (`Rework_PRs_Td`) | `Rework_PRs_7d < 10%`, `30d < 15%` | Fleet bare git mirror (`git blame`) + Beads epic/blocks DAG | `[AVAILABLE_TODAY]` (compute in Fleet warehouse) | Line-level `git blame` catches failures disguised as `chore:`/`feat:`; DAG filter kills 48% false positives. |
| **2.6 Code Survival (`PR_Survival` & `Line_Survival` 7d/30d)** | PR: `1 - (reverted or >=60% unplanned line del) / Matured(T)`; Line: `surviving_added_lines(t+T) / total_added_lines` (raw & unplanned-only) | PR `>= 95%` (7d) / `>= 90%` (30d); Unplanned Line `>= 85%` (30d) | Fleet bare git mirror (`git blame`) + SQLite matured cohorts | `[AVAILABLE_TODAY]` (on-demand); `[NEW_INSTRUMENTATION]` (90d SQLite history) | Paired with `test_lines_deleted_ratio` & `skip_marker_delta` scanner (`@pytest.mark.skip`, `# type: ignore`, `# noqa`). |

#### Dimension 3 — Autonomy & Human-in-the-Loop Steering

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **3.1 Autonomy Ladder (`L0–L4`) & True Autonomy Rate (`TAR`)** | Precedence `L4 > L3 > L2 > L1 > L0` over `N_factory_shipped` (all shipped `factory-ready`/`pursuits-code` tasks/bugs, incl. direct-to-`main` takeovers):<br>• **L0:** 1st-try drain+Mergify merge, 0 polish, 0 steering/edits<br>• **L1:** Auto-promoted by Draft Polisher, 0 `/retry`/steering/edits<br>• **L2:** Human-nudged (`/retry` or spec clarif), 0 code edits/overrides (`L2-spec` vs `L2-retry`)<br>• **L3:** Operator gate override (`L3-gate`) or manual merge click (`L3-merge`), 0 code edits<br>• **L4:** Human code commit on `hta/gc/*` OR direct-to-`main` takeover OR abandoned/rewritten PR<br>`TAR = (L0+L1)/N`, `FTAR = L0/N`, `DPRR = L1/(N-L0)` | `TAR >= 60%`; `FTAR >= 40%` / alert `TAR < 40%` | Local: `drain-runs.jsonl`, `draft-polish-state.json`, `bd` (`close_reason`, `assignee`)<br>Exact: Fleet GH Collector (`commits`, `comments`, `events`) + `ct-c29` + `X-GC-Actor` trailer | Provisional: `[AVAILABLE_TODAY]` (fix `analytics.py:437`!)<br>Exact: `[SMALL_PLUMBING]` (`ct-c29` + Fleet GH + drain trailer) | Paired with **Manual-Line Share** (`ops-manual` / all shipped, alert `+10pp`), **Convoy-Level Autonomy**, **LOC-Weighted Autonomy**, and **Abandoned Attempt Rate**. |
| **3.2 Qualified Autonomy Rate (`QAR 14d/30d`)** | `\|(L0 ∪ L1) ∩ Survived(W) ∩ FullGateCompliance\| / N_factory_shipped` | `QAR(30d) >= 55%` / alert `TAR >= 60% & Survival < 90%` | Join Dim 3 (`L0/L1`) × Dim 2 (`Survived`) × Dim 7 (`gate_flags`) in Fleet SQLite | `[NEW_INSTRUMENTATION]` (Phase 3 SQLite join) | Retroactively revokes autonomy credit on revert/escaped defect; triggers `GATE_RELAXED` if `gate_flags` softened while `TAR` rose `>= +15pp`. |
| **3.3 Intervention & Takeover Rates** | `Override_Takeover_Rate = (L3+L4)/N`; `Human_Branch_Commit_Rate`; `Mid_Flight_Bead_Edit_Rate` (Phase 3 Dolt) | `L3+L4 <= 10%`; `Human_Branch_Commit <= 5%` | GH `pulls/{n}/commits` + `pushed_shas[]` + `ct-c29` + optional `dolt_history_issues` | `[SMALL_PLUMBING]` (`L3/L4`); `[NEW_INSTRUMENTATION]` (Dolt diff) | `pushed_shas[]` attestation prevents hiding human pushes via spoofed commit subjects. |
| **3.4 Human Steering Actions / Outcome (`HSPAO`) & Spec-Clarity Debt** | `(N_retry + N_human_comments + N_bead_clarifs + N_blocker_resolutions + N_overrides) / N_factory_shipped`, strictly split into **`PRODUCTIVE_SPEC`** (`needs-owner`/`/clarify`/`Owner contract clarification:`) vs **`FRICTION_STEERING`** (bare `/retry`, `retry_infra_crash`, overrides) | `HSPAO <= 0.5`; `Friction <= 0.3` / alert `> 1.5` | GH `issues/{n}/comments` + `events` (filtered by `_BOT_MARK_RE` / `<!-- gc-bot:v1 -->`) | Coarse: `[AVAILABLE_TODAY]`; Exact multi-retry & split: `[SMALL_PLUMBING]` | Separates healthy product leadership (`Spec-Clarity Debt` → `/plan`) from agent/reviewer friction. |
| **3.5 Wave Operator Babysitting Index** | Per-wave counts of `drain.pause`, `budget_stop`, `circuit_breaker_stop`, and mid-wave human direct-to-`main` commits touching `.gc/*` or `.github/*` | `0` pauses / `0` mid-wave harness fixes | `drain.log` + `git log --first-parent origin/main -- .gc/ .github/` | `[AVAILABLE_TODAY]` | Catches hidden wave-level babysitting invisible in per-bead metrics. |

#### Dimension 4 — Efficiency / Unit Economics (Cash Compute vs Estimated Human Time)

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **4.1 Direct Cash Cost / Shipped Outcome (`C_direct`)** | `C_direct = C_llm + C_ci + C_infra_used` (plus transparent `C_infra_idle_tax` reported separately as Capacity Overhead):<br>• `C_llm`: `sum(exact_cost_usd)` post-`ct-33h` (fallback `v0.3.0` sweep-line `attributed_cost_usd`, reconciled within `<= 5%` of LiteLLM `/key/info`)<br>• `C_ci`: `sum(max(60, dur_s + 35) / 3600 * RUNSON_RATE[runner_label])`<br>• `C_infra_used`: `host_hr * ws_share * (active_wall_s/3600) / avg_concurrency` | Track 30d trend per work line (`$/feature`, `$/bug`, `$/convoy`); LiteLLM reconciliation `<= 5%` | `drain-runs.jsonl` (`ct-33h`), LiteLLM `/key/info`, GH Actions `jobs` (`labels`), Coder workspace specs + `HOST_MONTHLY_COST_USD` | `C_llm` (sweep) & `C_infra`: `[AVAILABLE_TODAY]`; Exact `C_llm` & `C_ci`: `[SMALL_PLUMBING]` | **Always pair `$/bead` with `$/convoy` & `$/Weighted Outcome Point`**; amortize 14d revert/bug-fix costs back onto originating convoy; alert if `Unattributed Spend Ratio > 20%`. |
| **4.2 Observable Human-Time Proxy (`H_proxy`) & Fully Loaded Cost (`C_total`)** | `H_proxy_min` = deduplicated observable events (zero timesheets): planning sessions (`25m` amortized/convoy), `/retry` or label nudge (`2m`), substantive non-bot PR comment/review/manual merge (`15m`), human direct fix commit sessions (`15m*(1+0.5*ln(1+LOC/50))`, cap `90m`), interactive unattributed spend (`8m/$1`, cap `120m/d`).<br>Primary display: **`H_proxy` in minutes/outcome**; secondary: `C_total = C_direct + H_proxy_hrs * RATE` (`[0.6×, 1.0×, 1.5×]` band, `[Estimate]` badge). | `H_proxy <= 15m/bead`; `C_human / C_total` trending down | `git log`, `bd`, `draft-polish-state.json`, `ct-c29`, `unattributed_spend_usd`, GH PR comments/reviews (bot-filtered!) | Coarse: `[AVAILABLE_TODAY]`; Full GH proxy: `[SMALL_PLUMBING]` | Never mix soft `$` estimates into hard cash `C_direct`; strict bot-comment filter prevents 5× PAT-aliasing inflation. |
| **4.3 Task / Session Spend Yield (5 Buckets) & Rework Multiplier** | Partition 100% of `C_llm` into `Y_first_pass`, `Y_rework`, `Y_zerodiff`, `Y_harness`, `Y_abandoned`.<br>`Net_Shipped_Yield = (Y_first_pass + Y_rework) / Total`<br>`Rework_Multiplier = (Y_first_pass + Y_rework) / Y_first_pass` | Net Yield `>= 85%` (`< 75%` alert); First-Pass Eff `>= 65%`; Rework `<= 1.35×` (`> 1.8×` alert) | `drain-runs.jsonl` + live Beads status + `ct-c29` | `[AVAILABLE_TODAY]` | Joins live merged status (`ct-c29`) so merged beads never misclassify as abandoned; includes failed/abandoned spend in denominator. |
| **4.4 Cost per Review Round (`$/review round`)** | Today: `attributed_cost_usd / total_review_rounds`; Post-`ct-33h`: `phase_costs_usd.review / total_review_rounds` | Track trend & outlier beads (`> 3` rounds) | `reviews/<bid>/round-*-chair*.md` (Phase 1); `ct-33h` `phase_costs_usd` (Phase 2) | Coarse: `[AVAILABLE_TODAY]`; Exact: `[SMALL_PLUMBING]` | Surfacing outlier rounds catches infinite review loops (`fd-k3t`: 10 rounds / `$22.95`). |
| **4.5 Estimated Human-Hours Saved (`[P20/P50/P80]`)** | `sum(Baseline_Manual_Hrs[tier]) - H_proxy_hrs` across 5 complexity tiers (`XS [0.5–1.5h]`, `S [1.5–4h]`, `M [3.5–9h]`, `L [7–18h]`, `XL [14–36h]`); `Compute_Leverage_ROI = (Net_Hrs_Saved * RATE) / C_direct` | Always displayed as `[P20 / P50 / P80]` range + assumptions drawer | Complexity classifier on PR diff + `H_proxy` + optional Phase 3 operator calibration priors | `[AVAILABLE_TODAY]` (priors); `[NEW_INSTRUMENTATION]` (repo-calibrated priors) | Explicit confidence bounds + zero single-number LOC claims; rejects unshipped/reverted outcomes from savings credit. |

#### Dimension 5 — What Ships & Investment Balance

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **5.1 4-Bucket Investment Mix (`Combined / Agent / Human`)** | Classify every shipped outcome & human session into `New Features`, `Bug Fixes`, `Tech Debt`, `KTLO/Ops`, or `Unclassified` via deterministic precedence: (1) `invest:*` label → (2) Bead `issue_type` & canonical labels → (3) Conventional PR/commit prefix → (4) Parent convoy + path rules → (5) `Unclassified` | Features `>= 55%`; `Unclassified <= 15%` (alert `> 15%`) | Beads (`issue_type`, `labels`, parent convoy) + PR titles/paths + `invest:*` planning skill tag | `[AVAILABLE_TODAY]` (multi-signal); `[SMALL_PLUMBING]` (`invest:*` label) | Never silently dump untagged work into `New Features`; re-classify `feat:` PRs touching only CI/config or fixing a `<7d` regression. |
| **5.2 Maintenance-Erosion & Treadmill Detector** | Split into:<br>• **Product Maintenance Share** `= (C_total[Bugs] + C_total[KTLO]) / C_total[All]`<br>• **Factory Internal Tax** `= (Y_rework + Y_zerodiff + Y_harness + Y_abandoned + C_human_steering) / C_total[All]`<br>• **Treadmill Ratio** `= Δ(Bugs + Rework + KTLO) / Δ(Total_Output)` | Warn: Prod Maint `> 45%` (2 wks) or `+10pp` WoW; Crit: Treadmill `>= 0.70` or Human Maint+Steering `> 60%` | Derived from Dim 4 + Dim 5 in Fleet SQLite (rolling 14d vs prior 14d) | Current snapshot: `[AVAILABLE_TODAY]`; 14d/90d erosion trend: `[NEW_INSTRUMENTATION]` | Separates product tech debt from internal factory friction so teams fix the right system. |
| **5.3 Generated Work Acceptance Yield (Count & Dollar-Weighted)** | Count: `merged_agent_prs / (merged + closed_unmerged + stale_draft_gt_7d)`; Dollar: `C_direct(merged) / C_direct(all_terminal)` (excl. `superseded`) | Both `>= 85%` / alert `< 75%` | GH PRs (`state`, `mergedAt`, `labels`) + `drain-runs.jsonl` | `[SMALL_PLUMBING]` (Fleet GH collector) | Dollar-weighting stops cheap trivial merges from hiding expensive abandoned work. |

#### Dimension 6 — Predictability & Capacity Constraints

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **6.1 Convoy / Epic Say/Do Ratio & Scope Creep** | `Committed_Say_Do = shipped_original / planned_original` (frozen at `convoy.created_at + 1h` via `dependencies[tracks].created_at`); `Scope_Creep = added_after_freeze / planned_original`; plus complexity-weighted Say/Do | Say/Do `>= 80%`; Scope Creep `<= 20%` | `bd list --all --json` (`convoy`/`epic`, `dependencies[tracks].created_at`) | `[AVAILABLE_TODAY]` | Unlinking/deleting beads post-freeze counts as **`descoped` (denominator preserved)** — never silently dropped. |
| **6.2 Convoy ETA & Forecast Error (MAPE)** | `ETA = max(remaining_pts / rolling_7d_pts_per_day, critical_path_open_blocks * p50_bead_cycle_s)`; `MAPE = \|actual - forecast_at_25pct\| / actual` | `MAPE <= 25%` | Beads `blocks` DAG + daily Fleet SQLite forecast snapshots | ETA: `[SMALL_PLUMBING]`; MAPE: `[NEW_INSTRUMENTATION]` | Critical-path DAG floor stops parallel-worker math from giving impossible serial ETAs. |
| **6.3 4-Queue Depth, Aging & Binding-Constraint Classifier** | Live depth + oldest/p90 age across: (1) Ready Backlog, (2) Draft-Hold (`auto_polishing` vs `exhausted_or_blocked`), (3) Human Review / `needs-owner`, (4) CI/Merge Queue (`active_shepherd_prs`).<br>Classifies: `HUMAN_BANDWIDTH_BOUND` (`human_age_p90 > 4h` or `exhausted >= workers`), `CAPACITY_BOUND` (`util > 85% & ready > 2*workers`), `MEM_BOUND` (`mem_throttled > 15%`), `CI_MERGIFY_BOUND` (`shepherd >= cap` or `merge_queue p90 > 20m`). | Balanced (`HEALTHY`); alert on any persistent bound `> 2h` | `drain-status.json`, `draft-polish-state.json`, `pr_reviews.py` (**add `createdAt`**), Beads | Depth: `[AVAILABLE_TODAY]`; Aging + Classifier: `[SMALL_PLUMBING]` | Directly exposes whether adding more AI workers will help or just pile up human review debt. |
| **6.4 Fleet Utilization & Conflict/Throttle Starvation** | `Busy_Util = active_builder_slot_s / (workers_configured * uptime_s)`; **`Starvation_Pct`** = `% time idle_waiting or mem_throttled WHILE ready_backlog > 0` | Target Busy `55–80%` (Little's Law: `>85%` explodes wait!); Starvation `< 10%` | Extend `telemetry.py` `TelemetrySample` (10s ring) + Fleet SQLite 60s sampler (**0 B in drain!**) | `[SMALL_PLUMBING]` (1h ring); `[NEW_INSTRUMENTATION]` (30d SQLite) | Explicitly bans raw `100%` utilization as a goal; distinguishes "backlog-empty idle" (good) from "conflict/RAM starvation" (bad). |
| **6.5 Human `/retry` & `needs-owner` Response Latency** | Human→Factory: `t_retry - t_held_or_blocker_comment` (`p50/p90/p95`); `needs-owner` dwell: `t_unlabeled_or_retry - t_labeled`; Factory pickup: `t_polish_start - last_retry_ts_utc` | Human response `p50 <= 30m` (working hrs); Pickup `p90 <= 5m` | `draft-polish-state.json` + Fleet GH `issues/{n}/timeline` | Pickup: `[AVAILABLE_TODAY]`; Human latency/dwell: `[SMALL_PLUMBING]` | Quantifies human-bandwidth bottleneck directly without timesheets. |

#### Dimension 7 — Governance at Scale & Drift Signals

| Metric | Exact Formula | Target / Alert | Data Source | Gap Class | Anti-Gaming Guardrail |
| --- | --- | --- | --- | --- | --- |
| **7.1 AWS RunsOn Compliance & GH-Hosted Minutes** | Static: `repos passing check-runson-workflows.sh / repos`; Runtime: `jobs with runner_name^="runs-on--" & label^="runs-on=" / completed_jobs`; `GH_Hosted_Min = sum(non_RunsOn_job_min)` | `100%` / **`0.0 min`** (alert on ANY `> 0`) | `check-runson-workflows.sh` + Fleet GH `actions/runs/{id}/jobs` | `[AVAILABLE_TODAY]` (Fleet auditor) | Runtime job-label check defeats YAML matrix/expression bypasses of static regex. |
| **7.2 Secret-Scrub & Protected-Path Compliance** | `0` secret regex hits (`_SCRUB_RE`/`TOKEN_PREFIX_RE`/`JWT_RE`) in state logs/reviews/PRs/B2 bundles + `0` GH Secret Scanning alerts; `100%` merged agent PRs zero touches to `PROTECTED_PREFIXES \| CONFIG_PATTERNS` | `100%` / `0` violations (hard P0 alert) | `drain-skipped.jsonl`, Fleet GH `pulls/{n}/files`, GH Secret Scanning, state scanner | Protected-path: `[AVAILABLE_TODAY]`; Continuous artifact scanner: `[NEW_INSTRUMENTATION]` | Independent post-merge audit on GH `files[]` verifies drain's pre-merge gate was not bypassed. |
| **7.3 Quality Gate, Visual/Axe & Socket Security Compliance** | `CI_FirstPass_Rate`, `Coverage_Floor_Compliance` (`>= 80%` + numeric `cov_pct` Phase 3), `Visual_Deterministic_Pass`, `Visual_VLM_Pass`, `Visual_SelfHeal`, `Axe_Blocking_Rate (0% on merged)`, `Socket_Clean_Rate` (`app.slug=="socket-security"`) | Coverage/Axe/Socket `100%` clean on merged; Visual Det `>= 90%` | `reviews/<bid>/visual-round-*.json` (→ `visual-history.jsonl`), GH `commits/{sha}/check-runs`, CI coverage JSON | Check-runs & current visual: `[AVAILABLE_TODAY]`; History & numeric cov: `[SMALL_PLUMBING]` / `[NEW_INSTRUMENTATION]` | Append-only `visual-history.jsonl` stops `gc-factory-drain:1085` overwrites; `test_lines_deleted` scanner blocks coverage gaming. |
| **7.4 `A4_GC_Optimal` Roster & Isolation Compliance** | `% workspaces matching locked A4_GC_Optimal providers + HINDSIGHT_DISABLED="1" + HTA_JEV_GATES_ENABLED="off"` AND `0` invocations of retired models (`claude-haiku-5-5`, `gpt-6.1-sol`, `gpt-6.3-astra`, `claude-fable-5-2`) | `100%` config / `0` retired-model calls | Workspace `~/gc-city/city.toml` + systemd unit + `drain-runs.jsonl.models_used` | `[SMALL_PLUMBING]` | Workspace `/api/snapshot` exposes `config_compliance` automatically; Fleet alerts on any drift. |
| **7.5 Harness & Reviewer Drift Signals** | `Chair_Disagreement_Rate` & `Directional_Skew` + `[P0..P2]/KLOC`; `Flaky_CI_Rate` & `Flaky_Visual_Rate` (same `tree_sha` flip); `Harness_Exception_Rate`; `Override_CFR` vs `Clean_Merge_CFR`; `effective_config_sha` fleet skew | Disagreement `<= 35%`, Skew `< 0.70`; Flake `< 2%` (`>= 5%` alert); Harness Exc `<= 2%` | `reviews/<bid>/round-*.md` (→ `review-history.jsonl`), `drain-runs.jsonl`, GH `actions/runs`, Fleet SQLite | Chair/Harness: `[AVAILABLE_TODAY]` (fix `pr_reviews.py`!); Flake/Override CFR: `[SMALL_PLUMBING]` / `[NEW_INSTRUMENTATION]` | Rubber-stamp collapse alert (`Chair1_R1_Approve > 92%` or median body `< 150` chars with rising CFR) blocks over-softening chairs. |

---

## 3. Unified Architecture & Data Model (`factory-outcomes.v1`)

### 3.1 Architectural Placement & Hard Constraints

| Constraint | Verified Live Measurement | Architectural Mandate |
| --- | --- | --- |
| **`gascity_script` byte budget** | `gascity_bundle = 96,592 B` (`< 100,000 B` test cap); total rendered `~98,350–99,089 B` (`< 115,000 B` cap, `< 120,000 B` TF precondition); `gc-factory-drain = 115,934 B` raw. Open P0 bead `ct-tnv` moves drain to `/opt/gascity-runtime/` (`~67 KiB`). | **Phase 1 (`v0.4.0`): STRICTLY 0 bytes added to `gc-factory-drain`.**<br>**Phase 2+:** Keep `gc-factory-drain` a **thin append-only event emitter** only (~40 LOC post-`ct-tnv`). Zero GitHub analytics, zero `git blame`, zero cohort math inside drain. |
| **Always-On Fleet Host security (`personal-coder`)** | `scripts/install-fleet-dashboard` hardens `factory-fleet-dashboard.service` (`User=fleet-dashboard`, `127.0.0.1:8375`, `ProtectSystem=strict`, `ProtectHome=true`, `ReadOnlyPaths`, `UMask=0077`, `0600` read-only Coder token, zero workspace secrets). | Preserve **zero workspace secrets** and `ProtectSystem=strict`. Add `StateDirectory=factory-fleet-dashboard` (`/var/lib/factory-fleet-dashboard`, `0700`) for SQLite WAL + bare read-only git mirrors, plus a strictly **read-only** `0600 /etc/factory-fleet-dashboard/github-token` (`Contents:ro, Pull requests:ro, Actions:ro, Checks:ro, Deployments:ro`). |
| **Workspace sleep / ephemerality** | Individual Coder workspaces stop/sleep or are recreated; 30d/90d survival, reverts, and A/B ROI cannot depend on a workspace staying online. | All longitudinal state (30d/90d survival, reverts/hotfixes, GH timelines, Releases/Deployments, fleet cohorts, ROI Engine) lives on the **Always-On Fleet host** (`outcomes.sqlite3` + bare mirrors). |
| **Zero external deps / build step** | `factory-dashboard` is pure Python 3.12+ stdlib (`sqlite3`, `urllib`, `http.server`) + vanilla HTML/CSS/JS + inline SVG. | Zero new PyPI/npm packages! Python stdlib `sqlite3` (WAL mode) + stdlib `subprocess` (`git`) + stdlib `urllib` (ETag-cached GitHub REST). |

### 3.2 Three-Tier Responsibility Split

```mermaid
flowchart LR
    subgraph WS["Per-Workspace (Coder VM)"]
        DRAIN["gc-factory-drain<br/>(Thin Event Emitter)<br/>drain-runs.jsonl · review-history.jsonl<br/>visual-history.jsonl · draft-polish-state.json"]
        LOCAL_FD["factory-dashboard (v0.4.0+)<br/>Local Beads + drain + reviews + telemetry<br/>GET /api/snapshot · /api/analytics · /api/outcomes"]
        DRAIN --> LOCAL_FD
    end

    subgraph GH["External Read-Only Sources"]
        GHAPI["GitHub REST API<br/>PRs · Timelines · Commits · Files<br/>Jobs · Check-Runs · Releases · Deploys"]
        LITELLM["LiteLLM /key/info"]
    end

    subgraph FLEET["Always-On Fleet Host (personal-coder · /opt/factory-fleet-dashboard)"]
        AGG["Fleet Aggregator (v0.3.0+)<br/>Polls workspace snapshots via Coder token"]
        GHC["Shared ETag GitHub Collector<br/>(0600 Read-Only GH Token)<br/>Zero duplicate API calls"]
        MIRROR["Bare Read-Only Git Mirrors<br/>/var/lib/factory-fleet-dashboard/mirrors/<br/>24/7 git blame Survival & SZZ-lite"]
        DB[("SQLite WAL Warehouse<br/>/var/lib/factory-fleet-dashboard/outcomes.sqlite3<br/>30d/90d Cohorts · Erosion · Insights · ROI Engine")]
        FSRV["Fleet Mission Control UI (/fleet/)<br/>GET /api/fleet/outcomes · /outcomes.csv<br/>GET /api/fleet/insights · /interventions"]

        AGG --> DB
        GHC --> DB
        GHC --> MIRROR
        MIRROR --> DB
        DB --> FSRV
    end

    LOCAL_FD -->|"Coder proxy (read-only)"| AGG
    LITELLM --> LOCAL_FD
    GHAPI --> GHC
```

#### Layer 1: `gc-factory-drain` (Thin Event Emitter — 0 B in Phase 1; Post-`ct-tnv` in Phase 2)
- Land **`ct-tnv`** (offload to `/opt/gascity-runtime/`), **`ct-33h`** (`ci_cycles`, `exact_cost_usd`, `phase_costs_usd`, `model_costs_usd`, `phase_timings_s`, scrubbed B2 failure bundles), and **`ct-c29`** (idempotent `outcome="merged"`, `docs_sync="reconciled"`, `draft_status="merged_external"`).
- Add ~40 LOC of tiny structured emissions:
  - Append to `drain-runs.jsonl`: `models_used[]`, `review_rounds`, `visual_rounds`, `pack_sha`, `effective_config_sha`, `gate_flags` (e.g. `"rlean2,vis1,cov80,runson1"`), `pushed_shas[]`, `promotion_source` (`"builder"|"polisher"|"external"`).
  - Append-only `review-history.jsonl` and `visual-history.jsonl` (eliminating `_rev_loop:1028` unlink and `visual-round-*.json:1085` overwrites).
  - Deterministic provenance markers: git trailers `X-GC-Actor: factory-drain` + `X-GC-Stage: ...` on drain commits, and `<!-- gc-bot:v1 kind=<kind> bead=<bid> -->` on all drain PR comments.

#### Layer 2: Per-Workspace `factory-dashboard` (`v0.4.0+`, Additive on `v0.3.0`)
- Extends `models.py`, `analytics.py`, `pr_reviews.py`, `telemetry.py`, `drain_reader.py`, `server.py`:
  - Fixes `analytics.py:437` (`first_try_merged`) and `pr_reviews.py:29-30` (v4.3 `# R_lean` header parsing).
  - Adds `createdAt` to `pr_reviews.py` `_GH_FIELDS` for live Draft-Hold & `needs-owner` queue aging.
  - Extends `TelemetrySample` (360-sample ring buffer) with `workers_busy`, `workers_throttled`, `workers_idle`, `shepherd_active`, `ready_backlog`, `draft_hold_count`.
  - Adds `config_compliance` audit block (`city.toml` `A4_GC_Optimal` + `HINDSIGHT_DISABLED=1` + `HTA_JEV_GATES_ENABLED=off`) and `drain.log` wave-babysitting counters (`pauses`, `budget_stops`, `circuit_breakers`).
  - Serves `GET /api/outcomes` & `GET /api/outcomes.csv` (schema `factory-outcomes.v1`) with provisional local Flow quantiles, Say/Do, Autonomy Ladder (`L0–L4`), Chair Disagreement/Skew, 5-Bucket Spend Yield, Multi-Signal Investment Balance, and `[P20/P50/P80]` Hours Saved.

#### Layer 3: Always-On Fleet Host (`personal-coder`, `v0.5.0`–`v0.6.0`)
- **Single Shared GitHub Collector (`fleet_github.py`):** Polls tracked repos on a 5-minute cadence using `ETag` / `If-None-Match` and `PR.updatedAt` watermarks (typical steady-state cost: `< 40` API calls/hr across 10 repos vs 5,000/hr limit). Collects merged/closed PRs, `issues/{n}/timeline`, `issues/{n}/comments`, `pulls/{n}/commits`, `pulls/{n}/files`, `actions/runs/{id}/jobs`, `commits/{sha}/check-runs`, `releases`, and `deployments`.
- **Bare Read-Only Git Mirror & Survival Engine (`fleet_git_audit.py`):** Runs `git fetch --prune` hourly into `/var/lib/factory-fleet-dashboard/mirrors/<repo>.git` to compute 7d/14d/30d/90d `PR_Survival`, `Line_Survival` (raw + unplanned-only), Tier A/B/C Revert/Hotfix/SZZ-lite attribution, and `test_lines_deleted` / `skip_marker_delta` anti-gaming checks — **even when workspaces are stopped**.
- **Lightweight SQLite WAL Warehouse (`fleet_store.py`):** `/var/lib/factory-fleet-dashboard/outcomes.sqlite3` (stdlib `sqlite3`, `PRAGMA journal_mode=WAL`, bounded 365-day retention + `VACUUM` hygiene) powering 30d/90d matured cohorts, Maintenance-Erosion trends, Forecast MAPE, Automated Ranked Bottleneck Insights, and the **Stratified Continuous-Improvement ROI Engine**.

---

### 3.3 Unified Schema (`factory-outcomes.v1`)

#### A. Additive HTTP/JSON Contract (`GET /api/outcomes` & `GET /api/fleet/outcomes`)
All DTOs are `@dataclass(frozen=True)` with safe defaults (backwards-compatible with `v0.2.0`/`v0.3.0` workspaces):

```json
{
  "schema_version": "factory-outcomes.v1",
  "generated_utc": "2026-12-16T18:30:00Z",
  "window_days": 30,
  "scorecard": {
    "speed": { "bead_lead_p50_s": 774, "bead_lead_p90_s": 9714, "bead_lead_p95_s": 14448, "flow_efficiency_pct": 28.4, "dora_releases_30d": 3, "n": 21 },
    "quality": { "cfr_30d_agent_pct": 0.0, "cfr_30d_human_pct": 0.0, "pr_survival_30d_pct": 100.0, "line_survival_30d_unplanned_pct": 94.2, "draft_bounce_pct": 81.0, "matured_n": 12 },
    "autonomy": { "tar_pct": 28.6, "ftar_pct": 19.0, "qar_30d_pct": 28.6, "hspao": 1.71, "spec_clarity_debt_pct": 4.8, "manual_line_share_pct": 8.7, "gate_relaxed": false, "ladder": { "L0": 4, "L1": 2, "L2": 6, "L3": 8, "L4": 1 } },
    "economics": { "c_direct_per_outcome_usd": 6.77, "c_direct_per_convoy_usd": 49.42, "h_proxy_min_per_outcome": 11.1, "c_total_est_per_outcome_usd": 34.52, "net_shipped_yield_pct": 96.2, "rework_multiplier": 2.13, "unattributed_spend_pct": 2.45, "fragmentation_warning": false, "hours_saved_band": { "p20": 48.0, "p50": 82.5, "p80": 124.0 } },
    "investment": { "features_pct": 71.0, "bugs_pct": 12.0, "debt_pct": 9.0, "ktlo_pct": 8.0, "unclassified_pct": 0.0, "prod_maint_pct": 20.0, "factory_tax_pct": 54.9, "treadmill_alert": false },
    "capacity": { "convoy_say_do_pct": 88.9, "scope_creep_pct": 12.5, "binding_constraint": "HUMAN_BANDWIDTH_BOUND", "busy_util_pct": 42.0, "starvation_pct": 6.5, "human_retry_p50_s": 1140 },
    "governance": { "runson_runtime_pct": 100.0, "gh_hosted_minutes": 0.0, "protected_path_pct": 100.0, "secret_leaks": 0, "a4_config_pct": 100.0, "retired_model_calls": 0, "socket_clean_pct": 100.0, "chair_disagreement_pct": 60.4, "chair_skew": 1.0, "harness_exception_pct": 6.6 }
  },
  "stage_funnel": [ /* queue_wait, build, local_checks, visual_qa, r_lean, draft_hold_wait, ci_wait_fix, merge_queue, merge_to_release */ ],
  "outcomes": [ /* per-bead / per-PR unified OutcomeRecord with complexity_tier, autonomy_level, survival_7d/30d, C_direct, H_proxy, invest_bucket */ ],
  "convoys": [ /* per-convoy/epic rollups: say_do, scope_creep, descoped, convoy_autonomy, c_direct_convoy, eta_utc */ ],
  "insights": [ /* ranked recoverable-waste clusters with monthly_recoverable_usd, b2_uris, linked_beads */ ],
  "interventions": [ /* registered pack_sha/effective_config_sha changes with stratified before/after ROI & non-regression verdict */ ]
}
```

#### B. Core SQLite Tables on Always-On Fleet Host (`outcomes.sqlite3`, Phase 3)
1. **`outcomes`** `(repo_slug, outcome_id PRIMARY KEY, bead_id, pr_number, convoy_id, work_line, invest_bucket, cohort ['agent_gc'|'agent_bb'|'human'], lane, complexity_tier, outcome_points, created_ts, unblocked_ts, started_ts, pr_created_ts, merged_ts, released_ts, merge_sha, autonomy_level ['L0'..'L4'], l2_subtype, l3_subtype, h_proxy_min, c_llm_usd, c_ci_usd, c_infra_usd, rework_passes, review_rounds, ci_cycles, pack_sha, effective_config_sha, gate_flags, survived_7d, survived_30d, unplanned_line_survival_30d, cfr_flag_30d, test_del_warning)`
2. **`stage_timings`** `(outcome_id, stage_name, duration_s, cost_usd, source ['exact'|'timeline'|'coarse'])`
3. **`failure_attributions`** `(id, repo_slug, failure_type ['revert'|'hotfix'|'escaped_bug'|'main_ci_break'], failure_ref, originating_outcome_id, weight, attribution_tier ['A'|'B'|'C_explicit'|'C_szz'], detected_ts)`
4. **`capacity_samples`** `(ts_utc, workspace_slug, workers_configured, workers_busy, workers_throttled, workers_idle, shepherd_active, ready_backlog, draft_hold_auto, draft_hold_exhausted, human_queue_depth, mem_pct, disk_pct)` *(60s cadence, 90d retention)*
5. **`convoy_forecasts`** `(snapshot_date, repo_slug, convoy_id, planned_original, descoped, added_creep, shipped, remaining_pts, predicted_completion_utc, actual_completion_utc)`
6. **`governance_audits`** `(ts_utc, repo_slug, runson_jobs_ok, runson_jobs_bad, gh_hosted_min, protected_violations, secret_hits, socket_alerts, a4_config_ok, chair_disagreement_pct, chair_skew, flaky_ci_rate, flaky_visual_rate, override_cfr, clean_cfr)`
7. **`interventions`** `(intervention_id, deployed_ts, repo_scope, category, pack_sha, effective_config_sha, linked_bead_id, hypothesis, verdict ['PENDING'|'ACCEPTED'|'FALSE_ECONOMY_REJECT'|'INCONCLUSIVE'], delta_c_direct_pct, delta_h_proxy_pct, delta_rework_mult, quality_non_regression_ok, verified_savings_usd_mo)`
8. **`effort_calibrations`** `(repo_slug, bead_id, predicted_tier, operator_hours, calibrated_ts)` *(tightens `[P20/P50/P80]` priors over time)*

---

## 4. UI/UX Blueprint for Fleet Mission Control (`v0.4.0+`)

Built strictly inside `factory-dashboard`'s existing pure-stdlib + vanilla HTML/CSS/JS + inline SVG architecture (zero external CDNs, zero build step, subpath-safe under `/fleet/` and Coder app proxies, responsive dark-mode mission-control styling extending `v0.3.0`'s tabs).

### 4.1 Screen Topology (5 Integrated Mission-Control Views)

```text
+---------------------------------------------------------------------------------------------------+
| FLEET MISSION CONTROL · [All Projects v] [30d v] [Agent vs Human: All v]  Constraint: [HUMAN_BOUND]|
+---------------------------------------------------------------------------------------------------+
| 1. EXECUTIVE OUTCOME SCORECARD (7 Paired KPI Cards — 1 screen, zero vanity metrics)               |
| [Speed: 12.9m/162m] [Quality: 0% CFR] [QAR: 28.6%] [Cost: $6.77 + 11m] [Mix: 71% Feat] [Say/Do 89%]|
| [Governance Strip: RunsOn 100% (0.0m GH) · Protected 100% · Secrets 0 · A4 100% · Chair Skew 1.0!] |
+---------------------------------------------------------------------------------------------------+
| [Overview (v0.3)] [Outcomes & Flow] [Autonomy × Quality] [Economics & Mix] [Insights & ROI] [Gov] |
+---------------------------------------------------------------------------------------------------+
```

1. **Top Strip — Executive Outcome Scorecard (Always Visible on Outcomes Tab):**
   - 6 paired KPI tiles + 1 compact **Governance Traffic-Light Bar** + **Binding-Constraint Pill** (`HEALTHY` / `HUMAN_BANDWIDTH_BOUND` / `CAPACITY_BOUND` / `MEM_BOUND` / `CI_MERGIFY_BOUND`).
   - Every KPI tile prints its **anti-gaming counterweight** directly in its subtitle (e.g., `E2E p50 12.9m / p90 162m` paired with `Convoy p50 4.4h · Flow Eff 28%`; `TAR 28.6%` paired with `Manual-Line 8.7% · Gate Integrity OK`).
   - Any active guardrail breach (`GATE_RELAXED`, `BEAD_FRAGMENTATION_WARNING`, `TREADMILL_ALERT`, `GH_HOSTED_MIN > 0`, `CHAIR_SKEW >= 0.70`) renders as a high-contrast banner with drill-down link.

2. **Tab 1 — End-to-End Bottleneck Funnel & Capacity (`Outcomes & Flow`):**
   - **8-Stage Horizontal Stacked Bar (inline SVG):** Shows `p50` and `p90` share across `Queue Wait → Build → Local Checks → Visual QA → R_lean Review → Draft-Hold Wait → CI → Merge Queue → Release`. Visually pops the exact dominant bottleneck (e.g., Draft-Hold Wait highlighted in amber).
   - **4-Queue Live Aging Table:** Ready Backlog, Draft-Hold (`auto_polishing` vs `exhausted/blocked`), Human Review / `needs-owner`, and CI/Mergify — showing depth, oldest item age, and direct PR links.
   - **Convoy Say/Do & Forecast Table:** Planned (frozen `+1h`), Shipped, Descoped, Scope Creep %, Critical-Path ETA, and Convoy Lead Time.
   - **Fleet Utilization vs Starvation Sparkline:** Multi-series SVG showing `Busy %`, `Conflict/RAM Starvation %`, and `Ready Backlog` side by side.

3. **Tab 2 — Autonomy × Quality Matrix (`Autonomy × Quality`):**
   - **2D Quadrant Scatter Chart (inline SVG):** X-axis = `True Autonomy Rate (L0+L1 %)`, Y-axis = `30d PR/Line Survival %`, bubble size = shipped outcome points, color = `HSPAO` (green→red). Shaded quadrants clearly label *True Autonomous Factory* (top-right), *Over-Gated Grind* (top-left), *Silent Defect Factory* (bottom-right RED), and *Broken Pipeline* (bottom-left). Plots each repo and each recent convoy/wave so trajectory (e.g., `v0.2.0 → v0.3.0`) is visible at a glance!
   - **Autonomy Ladder Stacked Bar (`L0 / L1 / L2-spec / L2-retry / L3-gate / L3-merge / L4`):** Click any band to filter the underlying Outcome Audit Table.
   - **Steering Diagnostic Split:** Side-by-side bar separating **`Spec-Clarity Debt` (`PRODUCTIVE_SPEC`)** from **`Agent/Reviewer Friction` (`FRICTION_RETRY` / `L3-gate` / `L4`)** + **Wave Babysitting Counter**.
   - **Quality & Survival Cohort Table:** Agent vs Human segmented `CFR (7d/30d)`, Revert/Hotfix/Escaped Defect counts, `PR_Survival`, `Unplanned Line Survival`, and mature sample sizes `n`.

4. **Tab 3 — Unit Economics & Investment Balance (`Economics & Mix`):**
   - **Cash vs Fully-Loaded Cost Waterfall:** Hard cash `C_direct` (`C_llm` + `C_ci` + `C_infra_used`) strictly separated from `C_infra_idle_tax` and `[Estimate] C_human` (with interactive hourly-rate slider and `[P20 / P50 / P80]` Human-Hours Saved badge + collapsible Assumptions Drawer).
   - **5-Bucket Spend Yield Bar:** `First-Pass` · `Draft-Polish Rework` · `Zero-Diff Waste` · `Harness Crashes` · `Abandoned`, plus `Rework Multiplier` and `Unattributed Spend %`.
   - **4-Bucket Investment Balance (Combined / Agent / Human toggle):** `New Features` · `Bug Fixes` · `Tech Debt` · `KTLO/Ops` (+ explicit `Unclassified %` pill).
   - **Maintenance-Erosion Trendline (inline SVG):** Dual line tracking **Product Maintenance Share** vs **Factory Internal Tax Share** over rolling 14d windows with the `45%` warning line and `Treadmill Alert` badge.

5. **Tab 4 — Governance & Continuous Improvement ROI (`Insights & Governance`):**
   - **Governance Policy Matrix:** Per-repo pass/fail badges for RunsOn (`0.0m` GH-hosted), Protected Paths, Secret Scrubbing, `A4_GC_Optimal` + `HINDSIGHT_DISABLED=1`, Socket Security, Visual/Axe, and `Test-Deletion / Skip-Marker` flags.
   - **Reviewer & Harness Health Panel:** Chair-1 vs Chair-2 Disagreement & Directional Skew bar (`Astra` vs `Opus` `[P0/P1/P2]` rates), Flaky CI/Visual rate, Harness Exception rate, and `Override CFR` vs `Clean Merge CFR`.
   - **Ranked Recoverable-Waste Insights List:** Auto-sorted by `Monthly_Recoverable_USD` (cash + human time), showing root-cause cluster, top 3 example PRs/beads, clickable `EXP-01` B2 transcript URI, and linked open Bead ID (`ct-33h`, `ct-qgy`, `ct-2zz`).
   - **Intervention & Stratified ROI Ledger (AutoLoop / `EXP-01` Loop):** Lists every deployed `pack_sha` / `effective_config_sha` change, sample size (`n_pre / n_post`), stratified `ΔC_direct`, `ΔH_proxy`, `ΔRework`, Quality/Autonomy Non-Regression Gate status, and verdict (`ACCEPTED` / `FALSE_ECONOMY_REJECT` / `PENDING`), plus aggregate `Verified Monthly Savings`.

---

## 5. Phased Delivery Roadmap & Proposed Factory Beads

All work is sequenced to respect `v0.3.0` completion, the `115 KiB` `gascity_script` budget (`ct-tnv`), and zero-duplication boundaries.

### Phase 1 — Zero-New-Infra Quick Wins (`factory-dashboard v0.4.0`)
- **Drain byte impact:** **`0 B`** (zero edits to `gc-factory-drain`).
- **Infra impact:** Zero new tokens, zero disk writes on Fleet host.
- **Unlocks immediately:** Fixes 2 live bugs (`analytics.py:437`, `pr_reviews.py:29-30`); ships Flow quantiles (`p50/p90/p95`), Queue Wait (`t_unblocked`), Convoy Say/Do + Scope Creep, 4-Queue Aging + Binding-Constraint Badge, 1h Utilization/Starvation sparklines, Provisional Autonomy Ladder (`L0–L4`) + Manual-Line Share + Wave Babysitting, Chair Disagreement/Skew + Visual Pass/Axe + `A4_GC_Optimal` Config Compliance, 5-Bucket Spend Yield + Rework Multiplier + `$/review round`, Infra Amortization, Multi-Signal Investment Balance (`Unclassified %`), Complexity-Tier Hours Saved `[P20/P50/P80]`, and `v0.4.0` Outcomes UI tabs + CSV export.

### Phase 2 — Drain & GitHub Outcome Plumbing (`coder-templates` + `factory-dashboard v0.5.0`)
- **Sequencing prerequisite:** Open beads **`ct-tnv`** (P0, IN_PROGRESS — offloads drain to `/opt/gascity-runtime/`), **`ct-33h`** (P1 — `ci_cycles`, exact per-request/per-phase/per-model cost, `phase_timings_s`, B2 failure bundles), and **`ct-c29`** (P2 — idempotent `merged_external` reconciliation).
- **Unlocks:** Thin drain telemetry extensions (~40 LOC: `X-GC-Actor` trailer, `<!-- gc-bot:v1 -->` marker, `pushed_shas[]`, `pack_sha`, `effective_config_sha`, `gate_flags`, `promotion_source`, append-only `review-history.jsonl` & `visual-history.jsonl`); Fleet-host single shared ETag GitHub Collector (`0600` read-only GH token) unlocking exact 8-Stage Bottleneck Funnel, Human `/retry` & `needs-owner` Latency, Exact Autonomy Ladder (`L2-spec` vs `L2-retry`, `L3-gate` vs `L3-merge`, `L4` commits), AWS RunsOn Runtime Job Compliance (`0.0m` GH-hosted) & exact `C_ci`, Post-Merge Protected-Path & Socket Security audits, DORA Releases, and `invest:*` taxonomy convention in the planning skill.

### Phase 3 — Persistent Fleet Warehouse & Continuous Improvement Loop (`factory-dashboard v0.6.0` + `coder-templates`)
- **Infra update:** `scripts/install-fleet-dashboard` adds `StateDirectory=factory-fleet-dashboard` (`/var/lib/factory-fleet-dashboard`, `0700`) while keeping `ProtectSystem=strict` & zero workspace secrets.
- **Unlocks:** SQLite WAL warehouse (`outcomes.sqlite3`) + hourly bare read-only git mirrors on `personal-coder` powering 7d/14d/30d/90d `PR_Survival`, `Unplanned Line Survival`, Tier A/B/C Revert/Hotfix/SZZ-lite Escaped Defect Attribution, `CFR` (Agent vs Human & Override vs Clean), **Qualified Autonomy Rate (`QAR`)** + `GATE_RELAXED` auto-alerts, 2D Autonomy × Quality Matrix with historical trajectories, Test-Deletion / Skip-Marker anti-gaming scanner, 30d/90d Maintenance-Erosion Treadmill Detector, Convoy Forecast MAPE, Continuous Secret-Scrub scanner, GitHub Deployment emissions (`push-template` / deploy workflows), CI numeric coverage/test-count JSON, and the **Automated Ranked Bottleneck Insight + Stratified Before/After ROI Engine** feeding AutoLoop / `EXP-01`.

---

### 5.1 Proposed Factory-Ready Beads (Ready to Create via `bd create` on Approval)

#### Repo A: `rileydev/factory-dashboard` (`v0.4.0` → `v0.6.0`)

| Proposed ID | Phase / Wave | Title | Lane | Depends On | Proposed Paths | Key Acceptance Criteria |
| --- | --- | --- | --- | --- | --- | --- |
| `V04-0` | P1 · W0 | Define `factory-outcomes.v1` DTO contracts & fix `analytics.py:437` + `pr_reviews.py:29` bugs | `thorough` | `v0.3.0` | `src/factory_dashboard/models.py`, `src/factory_dashboard/analytics.py`, `src/factory_dashboard/pr_reviews.py`, `tests/unit/test_{models,analytics,pr_reviews}.py` | Additive frozen DTOs; `first_try_merged` requires `outcome=="merged"` & `merge_sha!=""`; `pr_reviews.py` parses both legacy `- Verdict:` and v4.3 `# R_lean` headers; `createdAt` added to `_GH_FIELDS`; 100% unit tests pass. |
| `V04-1` | P1 · W1 | Flow quantiles, DAG `t_unblocked` queue wait, Convoy Say/Do & 4-Queue Binding-Constraint engine | `thorough` | `V04-0` | `src/factory_dashboard/outcomes_flow.py`, `src/factory_dashboard/telemetry.py`, `tests/unit/test_{outcomes_flow,telemetry}.py` | Computes `p50/p90/p95` lead/wait/cycle, coarse Flow Efficiency, frozen (`+1h`) Convoy Say/Do + Scope Creep + descoped count, 4-queue aging + Binding-Constraint classifier; extends `TelemetrySample` ring buffer with worker/backlog counts. |
| `V04-2` | P1 · W1 | Provisional Autonomy Ladder (`L0–L4`), Chair Disagreement/Skew, Visual & `A4_GC_Optimal` Config auditor | `thorough` | `V04-0` | `src/factory_dashboard/outcomes_quality.py`, `src/factory_dashboard/drain_reader.py`, `tests/unit/test_outcomes_quality.py` | Classifies `L0–L4` from local state + `bd` (`close_reason`, `assignee`), computes Manual-Line Share & Convoy Autonomy, parses `drain.log` wave babysitting, computes Chair Disagreement/Skew & `[P0..P2]`, Visual/Axe pass rates, and `city.toml` `A4_GC_Optimal` / `HINDSIGHT_DISABLED=1` compliance. |
| `V04-3` | P1 · W1 | 5-Bucket Spend Yield, Infra Amortization, Multi-Signal Investment Balance & `[P20/P50/P80]` Hours Saved | `thorough` | `V04-0` | `src/factory_dashboard/outcomes_econ.py`, `tests/unit/test_outcomes_econ.py` | 100% spend partitioned into 5 yield buckets + `Rework Multiplier`; `$/review round`; `C_infra_used` vs `idle_tax`; multi-signal 4-bucket taxonomy with `Unclassified %`; complexity-tier `[P20/P50/P80]` hours saved; `BEAD_FRAGMENTATION_WARNING`. |
| `V04-4` | P1 · W2 | Wire `/api/outcomes`, `/api/outcomes.csv`, Fleet aggregation & Outcomes Mission Control UI tabs | `thorough` | `V04-1, V04-2, V04-3` | `src/factory_dashboard/{server,fleet_aggregator,fleet_server}.py`, `src/factory_dashboard/static/{fleet.html,fleet.css,fleet.js,index.html,app.js}`, `tests/unit/test_{server,fleet_server,fleet_ui}.py` | Strictly read-only `GET/HEAD/OPTIONS`, formula-safe CSV, subpath-safe `/fleet/api/fleet/outcomes`; renders Balanced Scorecard, Bottleneck Bar, Autonomy Ladder, Economics/Mix & Governance Strip with inline SVG + Playwright/axe visual check green. |
| `V05-1` | P2 · W1 | Fleet shared ETag-cached GitHub Collector (`fleet_github.py`) for timelines, jobs, check-runs, commits & releases | `thorough` | `V04-4` | `src/factory_dashboard/fleet_github.py`, `src/factory_dashboard/cli.py`, `tests/unit/test_fleet_github.py` | Reads `0600` `--github-token-file`; ETag + `PR.updatedAt` caching; collects merged/closed PRs, timelines, bot-filtered comments, commits, `files[]`, Actions `jobs` (`runner_name`/`labels`), `check-runs` (`socket-security`), and `releases`; scrubs token everywhere. |
| `V05-2` | P2 · W2 | Integrate exact Phase-2 metrics (8-Stage Funnel, `C_ci`, exact `H_proxy` & `L0–L4`, RunsOn runtime `0.0m`, DORA) | `thorough` | `V05-1` | `src/factory_dashboard/{fleet_aggregator,outcomes_flow,outcomes_quality,outcomes_econ}.py`, `tests/unit/test_outcomes_v05.py` | Consumes `ct-33h`/`ct-c29`/drain v4.4 fields + `fleet_github.py` to upgrade provisional metrics to exact 8-stage funnel, RunsOn `GH_Hosted_Min`, `C_ci`, `L2-spec`/`L2-retry`/`L3-gate`/`L4`, Post-Merge Protected-Path & Socket audits, and DORA Release Frequency/Lead Time. |
| `V06-1` | P3 · W1 | Persistent Fleet SQLite WAL Warehouse (`fleet_store.py`) & 60s Capacity/Forecast Sampler | `thorough` | `V05-2` | `src/factory_dashboard/fleet_store.py`, `src/factory_dashboard/fleet_server.py`, `tests/unit/test_fleet_store.py` | Stdlib `sqlite3` WAL DB in `--state-dir` (`/var/lib/factory-fleet-dashboard/outcomes.sqlite3`), schema migrations, 365d retention, 60s capacity sampler, daily convoy forecast snapshots + MAPE. |
| `V06-2` | P3 · W1 | Bare Read-Only Git Mirror & 7d/30d/90d Survival, Revert/Hotfix/SZZ-lite & Test-Deletion Auditor (`fleet_git_audit.py`) | `thorough` | `V06-1` | `src/factory_dashboard/fleet_git_audit.py`, `tests/unit/test_fleet_git_audit.py` | Hourly read-only bare mirror fetch; computes matured `CFR`, `PR_Survival`, raw & unplanned `Line_Survival` (DAG-filtered), Tier A/B/C attribution, `QAR` + `GATE_RELAXED` alerts, `Override_CFR`, and `test_lines_deleted`/`skip_marker_delta` flags. |
| `V06-3` | P3 · W2 | Maintenance-Erosion Detector, Ranked Bottleneck Insights & Stratified Before/After ROI Engine + UI | `thorough` | `V06-1, V06-2` | `src/factory_dashboard/outcomes_roi.py`, `src/factory_dashboard/fleet_server.py`, `src/factory_dashboard/static/{fleet.html,fleet.js,fleet.css}`, `tests/unit/test_outcomes_roi.py` | Rolling 14d Product Maintenance vs Factory Tax + Treadmill alert; Ranked Recoverable-Waste clusters linked to `EXP-01` B2 URIs; Intervention Registry (`pack_sha`/`effective_config_sha`) with `(repo,lane,tier)` stratified bootstrap CI + Quality/Autonomy non-regression gate (`FALSE_ECONOMY_REJECT`); 2D Autonomy × Quality Matrix + Insights/ROI tab. |

#### Repo B: `coder-templates` (`personal-project` + Fleet Installer)

| Proposed ID | Phase | Title | Lane | Depends On | Proposed Paths | Key Acceptance Criteria |
| --- | --- | --- | --- | --- | --- | --- |
| *(existing)* `ct-tnv`, `ct-33h`, `ct-c29` | P2 Prereq | Offload drain to `/opt/gascity-runtime/` (`ct-tnv`), close telemetry blind spots (`ct-33h`), reconcile external merges (`ct-c29`) | `thorough` | *(open)* | `personal-project/gascity/*`, `personal-project/main.tf` | Already tracked in Beads; `gascity_script < 75 KiB`; `ct-33h` `cost_usd` within `±5%` of invoices; `ct-c29` idempotent `merged_external`. |
| `ct-out1` | P2 | Thin `gc-factory-drain` outcome emitters: `X-GC-Actor` trailer, `gc-bot:v1` marker, `pushed_shas[]`, `gate_flags` & append-only review/visual JSONL | `thorough` | `ct-tnv, ct-33h, ct-c29` | `personal-project/gascity/gc-factory-drain` (or `/opt/gascity-runtime/` modules), `tests/gascity-runson/test_factory_drain.py` | Emits `models_used`, `review_rounds`, `visual_rounds`, `pack_sha`, `effective_config_sha`, `gate_flags`, `pushed_shas[]`, `promotion_source` in `drain-runs.jsonl`; appends `review-history.jsonl` & `visual-history.jsonl` without overwriting prior rounds; stamps `X-GC-Actor` trailer & `<!-- gc-bot:v1 -->` marker; `tests/gascity-runson/run.sh` passes under byte budget. |
| `ct-out2` | P2 | Add `invest:{feature,bug,debt,ktlo}` label guidance & `discovered-from` bug-linking to factory planning skill + Fleet installer `--github-token-file` | `quick` | `ct-out1` | `scripts/install-fleet-dashboard`, `docs/runbooks/software-factory.md`, `personal-project/gascity/skills/*` | `install-fleet-dashboard` supports optional `0600` read-only `/etc/factory-fleet-dashboard/github-token` (zero write scopes) and `--dry-run` tests pass; planning skill documents `invest:*` labels. |
| `ct-out3` | P3 | Harden `install-fleet-dashboard` with `StateDirectory=factory-fleet-dashboard` (SQLite + bare mirrors) & emit GH Deployment events from `push-template` | `thorough` | `ct-out2` | `scripts/install-fleet-dashboard`, `scripts/push-template`, `docs/runbooks/software-factory.md`, `tests/` | Systemd unit keeps `ProtectSystem=strict`, `ProtectHome=true`, `NoNewPrivileges=true` while granting `0700 /var/lib/factory-fleet-dashboard`; `push-template` optionally records a GitHub Deployment for DORA infra lead-time; CI workflows emit `coverage-summary.json` step summary. |

---

### 5.2 Immediate Recommended Execution Order
1. **Finish `v0.3.0`** (already merging on `harold/factory-dashboard`) and **land `ct-tnv` → `ct-33h` → `ct-c29`** in `coder-templates`.
2. **Immediately run an `A/B` calibration intervention on `chair1-astra` (`R_lean`)** — our audit already proved its `60.4%` one-sided disagreement is burning `51.1%` of LLM spend and `~80%` of human steering time.
3. **Approve & seed Phase 1 beads (`V04-0` → `V04-4`)** in `rileydev/factory-dashboard` for zero-new-infra Outcome Intelligence (`v0.4.0`), followed by Phase 2 (`V05-1/2`, `ct-out1/2`) and Phase 3 (`V06-1/2/3`, `ct-out3`).
