# DECISIONS
- D1 (2026-12-12) Deterministic engine owns all numbers; LLM emits directives + prose only. Reason: 37/37 allocations and 270/270 metrics reproduce deterministically; LLM arithmetic is a risk on twin-flip cases.
- D2 as_of is inclusive for reported_on and effective_on (confirmed by case_01: secondary-report_04 and ad-limit_01 dated == as_of are used).
- D3 Funded candidates require secondary confirmed AND meets_limit; equality passes; exact fraction comparison.
- D4 net_value / max_confirmed ranking is per dollar (sample case_12).
- D5 (user, 2026-12-12 21:15) Budget: total ceiling $45 — dev $10, full 500 run $25, evaluator LLM $5, buffer $5. Enforced by `code/agent/llm.py` (aborts before a call that would exceed its label cap or the total). Cost-efficiency is a scored feature.
- D6 (user) Models: Haiku 5.5 default; Sonnet 5.5 only on hard-judgment routes (A/B validity/pooling, conditional limits, test feasibility, conflicting reports, creative inspection); no Opus. Vision uses Haiku 5.5 (cached per ad_id); revisit only if insufficient on samples.
- D7 (user) Credentials: SDK uses the `ant auth login` profile (verified with one Haiku call; SDK refreshes tokens via refresh_token). `.env` (empty) is loaded with python-dotenv if present, gitignored, excluded from code.zip; `scripts/package.sh` greps the zip for sk-ant / tokens. Nothing under ~/.config/anthropic is ever read by our code. Auth errors write a line to PROGRESS.md and abort the run.
- D8 One main structured call per case (+ cheap intent call cached by question text, + vision cached per ad). The LLM changes decisions only via validated directives; quotes for numeric directives must appear in the request or ad-limit text. A revise call happens only when directives changed the allocation; one repair call (Sonnet) only on validator failure.
- D9 Structured-output constraints: max 16 nullable params and bounded grammar size → main schema uses sentinels ("" / -1) and string-encoded JSON for comparisons and creative recs, parsed and validated in code.
- D10 (RECON §5 defaults) Evidence refs: deterministic template-style refs (case, scope, outcome/secondary reports, ad limits, funded deliveries, one contrast delivery) + LLM-added refs for A/B tests, segments, ads, peers. Statuses: `unavailable` = no report / zero outcomes for CPO; `pending` = row with settles_on and null count; `partial_window` = definition says partial export; `projected` reserved for floor-projected block outcomes. Twin pairs solved independently; evaluator reports twin consistency.
- D11 v0 safety net output.csv is not committed to git (AGENTS.md: keep generated submission files out of VCS); a copy is kept in `safety_net/` (gitignored) together with the v0 code.zip.

## Rule register (each general rule with its motivating case)
| Rule | Where | Motivating case |
|---|---|---|
| Evidence visible iff reported_on ≤ as_of (inclusive); limits need effective_on ≤ as_of | engine.gather / effective_limit | case_01: secondary-report_04 (= as_of) used, secondary-report_05 (06-08) hidden; ad-limit_01 effective = as_of applied |
| Latest qualifying row per delivery; skip dashboard / placeholder / planning-deck / provisional definitions | engine.NON_QUALIFYING_DEF | case_164 (dashboard 27 vs signed 23), case_37 (deck credits ad_97 with ad_98's 154) |
| Null count/numerator + settles_on ⇒ pending; never funded | engine.build_pairs / gate | case_01 ad_12 Seattle; case_13 holds all $200 |
| Only eligible=1, cap>0, campaign-source pairs; cap-0 pairs still reported | engine.build_pairs / gate | case_02 (ineligible Chicago audience), case_03 (Twin Cities $0) |
| Exact-fraction operator check, equality passes | engine.meets_limit | case_25 (94.0 ≥ 94), case_38 vs twin case_360 |
| Rank: CPO asc; net_value & max_confirmed per dollar; greedy fill min(scope left, ad limit, shared cap, budget), floor to $ | engine.allocate | case_12 ($5.39 vs $4.70 per dollar), case_16 (ad limit binds → next ad fills scope) |
| LLM may only steer via directives; numeric directives need a verbatim quote whose number is in the request or an ad-limit reason | llm_layer.clean_directives | design (D8); sample case_12/27 dropped `outcome_value_usd=…` pseudo-quotes harmlessly |
| Exclusions that re-litigate the secondary limit are dropped | llm_layer.clean_directives | case_25: Haiku excluded a 94.0% result "exactly on the floor" |
| Segment references are rewritten to the recorded window bounds; unknown/after-cutoff evidence ids dropped | llm_layer.normalize_prose | sample r2: '00:05.0–00:07.8' for a 4000–7800 ms segment; refs 'delivery', 'ad-limit' |
| Proposed test required only if the question explicitly asks for one | llm_layer.asks_for_test | sample r1: 10/37 false "test requested" flags from the intent parser |
| Route to Sonnet on data flags (A/B present, multi-delivery arm, conditional limit text, priced/dated test), not on parser hard_flags | llm_layer.route | sample r1: parser tagged 36/37 as hard |
| Few-shot style example anonymized | prompts/system.md | overfitting audit: one brand's scored cases share ad_12/ad_13 with sample case_01 |
| Context states the played footage length per delivery (last segment end) | llm_layer.build_context | dev case_249: limit "maximum 4-second slot … footage that actually played"; ad_193 played 10.0 s. Sonnet caught it, forced-Haiku missed it |
| Evaluator: a "test proposal" is required only for "propose … test/experiment", "follow-up test", "test next", "what to test" — not "the proposed creative edit/comparison" | evaluation/main.py | v0: 36/68 WARNs were this false positive (e.g. case_128 "Can the team apply the proposed creative edit…") |
| Kept a single contrast delivery in evidence_refs (negative result) | writer._contrast_delivery | O4: golden contrast choice is not reproducible by any structural rule; each extra contrast recovered ~1 gold ref per 28 extra citations |

## D13 Overnight error analysis (O4)
Pilot-arm flips (dev case_157/171/391/397/455) checked against the evidence: each excludes the arm that fails an in-force *conditional* ad limit (flavor label in the opening second, Telugu body copy, shared-meal-table scene, app-browsing visual, weekend-availability copy). Shared-cap trims (case_207/332/375) apply a published shared cap quoted from the limit text. case_346 (code funds nothing) is a net_value case whose value per outcome and fixed booking come from the request; Claude supplied both with verbatim quotes. All are kept. The one self-consistency disagreement (case_212: second draw dropped a $35 second pair) is flagged for the judge, not overridden.
| Partial-export denominators (final day incomplete / partial / only the first N hours) are marked partial, not final | engine.PARTIAL_DEF | 20 distinct definition texts / 39 rows dataset-wide, e.g. "Session denominator for this dashboard. The final day is incomplete." |
| Indivisible blocks with a one-block (max_pairs) limit: count/net objectives choose the block with the largest *projected total* (block / historical spend × outcomes, floored; net = projection × net-per-outcome − block), not the best per-dollar ratio | engine.allocate | v1 self-consistency disagreements case_477/520 + judge: "picks the lower-yield block"; hand check case_197: ad_75 → 20, ad_76 → 32 |

## D14 Fixed-block selection bug (found in v1, fixed before packaging)
- **Detection.** In the first v1 run, the evaluator flagged self-consistency disagreements on case_477 and case_520: draw 1 booked one block, draw 2 the other. The Haiku judge failed both: "picks the lower-yield block".
- **Diagnosis.** The disagreement was not Claude's. Both draws passed the same fixed_blocks and max_pairs=1 directives (draw 2 also added a redundant exclusion). `engine.allocate` ranked blocks by outcomes per dollar, so it picked the cheaper, more efficient block. The requests ask for "the block expected to support the most" outcomes, using their own projection formula.
- **Hand check (case_197).** ad_75 gives floor(69 / 432.6 × 130) = 20; ad_76 gives floor(142 / 432.6 × 100) = 32. The budget is $155, so ad_76 is correct. The old engine picked ad_75 (with directives) or split both blocks (code-only).
- **Fix.** This is a general rule with no case ids. When a request books whole blocks with a max_pairs limit, count objectives rank blocks by projected outcomes and net_value ranks them by projected net (projection × net per outcome − block). Cost-per-outcome keeps per-dollar ranking, because the projected CPO of a block equals its historical CPO.
- **Test.** `code/tests/test_engine.py::FixedBlocks` (case_197 projection). Samples still match the golden answers on 37 of 37 allocations.
- **Effect.** The cached v1 re-run changed 9 allocations, all fixed-block max_confirmed cases (see MORNING_REPORT.md), for $0.39 of re-written prose.

## D15 Unreviewed snapshot next to a signed replacement is `pending`, not `confirmed` (v2, user-approved)
- **Pattern.** A signed outcome review states that it is "replacing the cumulative snapshot". That makes the snapshot export from that publication date gross, pre-exclusion data. Another delivery's outcome row from the same export, with an empty definition and no review of its own, is therefore an unreviewed snapshot.
- **Rule** (`engine.REPLACES_SNAPSHOT`, `build_pairs`). Such a row gets status `pending` with a gate reason naming the report. Its count is not used for ranking: evidence-quality asymmetry must not decide.
- **Scope.** 16 scored cases match and 0 samples, so the golden answers neither support nor contradict it. Motivating case: case_272, where ad_11's unreviewed 195 had beaten ad_09's signed 143. Unit test `SnapshotAsymmetry`.
- **Wording check.** "Signed review replacing the cumulative snapshot" is the only wording that marks a replaced snapshot. It appears in about 25 template families, about 50 rows.

## D16 Deterministic citation-match check (v2)
`validator.citation_mismatches` checks report-type refs (delivery, outcome and secondary reports, ad limits, segments). If a ref's detail names ad or scope ids, none of which belong to the cited record, it is a mislabel. Mentioning an extra contrast id is allowed. Ad and comparison refs are not checked, because "unlike ad_21's opening" is a legitimate contrast.
- **Calibration.** 0 hits on 752 golden refs; 2 real mislabels in v1 (case_173, case_351).
- **Agent.** `normalize_prose` replaces the detail with the record's own description, logged as `auto_fix`.
- **Evaluator.** Reported as an evidence issue.

## D17 Judge v2 (calibrated)
The judge now receives:
- verified deterministic facts: per-pair eligibility, caps, ad limits, statuses, secondary result, gate reasons, and budget arithmetic including "money that cannot be placed";
- the verified description of every record the plan cites;
- the cached frame-by-frame creative descriptions.

It returns typed findings (decision, evidence or wording) with a severity. The verdict follows a fixed rule: FAIL needs a major decision or evidence finding.
- **Calibration on 37 golden plans** (`code/evaluation/judge_calibration.md`): the false-FAIL rate fell from 64.9% (v1) to 8.1% (v2 first draft) and then 0.0% (v2 final).
- **Common v1 false-FAILs:** creative claims it could not see, misread complements (no-show 1/14 vs 13 of 14 attended), and unanswered sub-questions labelled as decision errors.

## D18 No unprompted proposed test for "the proposed creative edit/comparison" (v2, checked against samples)
- **Samples.** All 7 golden proposed tests come with an explicit ask (propose, specify a follow-up, recommend for a future test, draft or sketch a test). The 30 samples without an ask have none, including pending-alternative cases such as case_04, case_13 and case_19. case_01's proposed test was explicitly requested.
- **Scored cases.** The 18 "Can the team apply the proposed creative edit…" cases share one pattern: the edit wins on primary, but its secondary is pending past the deadline. v1 answers "not before the next flight; re-check on <settles_on>". The 16 "Say whether the proposed creative comparison should affect today's spend" cases already carry a proposed test.
- **Decision.** The sample evidence goes against adding one, so there is no rule change.

## D19 Malformed JSON-in-string fields (v2)
`comparisons_json` and `creative_recommendations_json` cannot be grammar-enforced (schema size limit, D9).
- **Fix.** `loads_lenient` tries strict JSON, then control characters allowed, then invalid backslash escapes dropped, then a Python literal. If all of those fail, one `repair_json` call is made.
- **Effect.** Both v1 fallbacks (case_393 Python-style quotes, case_562 invalid `\` escape) now parse at $0. Unit test `LenientJson`.

## D20 Delivery exclusions about report versioning are dropped (v2)
Found in the v2 run (case_604): Haiku excluded delivery_1295 "because the cumulative snapshot was superseded". The engine already reads the latest qualifying row per delivery, so the exclusion threw away the signed review and the plan funded nothing. `clean_directives` now drops an `exclude_deliveries` entry when its reason is only about versioning (superseded, snapshot, replaced, signed review, cumulative) and has no assignment or contamination language (cohort, refill, randomized, outside, pool, contaminated, expansion). 1 of 500 cases in v2; unit test `test_versioning_only_delivery_exclusion_dropped`.

## D21 Pooled records are cited with their own values (final batch)
**case_161 class.** The deterministic evidence template wrote the pair's pooled total (113 outcomes; 57/545) into each per-delivery report. The bug was in my writer, not in Claude.
- **Rule (writer.evidence_refs).** When a pair pools several records, every underlying record is cited with its own value, and the pooled total is stated as context ("30 … one of 2 records pooled to 113").
- **Checks.** `validator.pooled_citation_issues` makes the evaluator flag a partially cited pool or a record without its own value. 0 hits on golden; 10 v2 cases are fixed by the v3 run. Unit test `PooledCitations`.
- **Same pass.** Unreviewed-snapshot refs (D15) now say "from a snapshot export with no signed review yet" instead of "Expected None".

## D22 Judge false-PASS test and one adjustment (final batch)
- **Test.** 15 golden sample plans, each with one known-fatal mutation: over budget, a cited record published after the cutoff, money moved to a secondary-failing pair, a nonexistent or misattributed source, unallocated not reconciling (`code/evaluation/judge_mutation.py`).
- **Before.** The judge FAILed 13 of 15. Both misses were a nonexistent source id rated WARN (false PASS 13.3%).
- **Adjustment (once).** The cited-records block now marks NOT A RECORD OF THIS CASE and PUBLISHED AFTER THE CUTOFF from deterministic lookups. Such a mark is always a major evidence finding.
- **After.** False PASS 0.0% (15/15 FAIL); false FAIL on the 37 unmodified golden plans 2.7% (1/37). The deterministic evaluator catches 15/15 on its own; the judge is a second opinion for prose and reasoning.

## D23 Media-requirement routing and independent readings (v4, optional; run incomplete)
- **Rule.** A request whose question states "requires the shipped creative…", or whose in-force limit text needs a media check (actual image shows, footage that actually played, opening second, visible or legible, cleared render, artwork showing), gets the `media_requirement` flag.
- **Effect.** Flagged cases route to Sonnet. The self-consistency draft gets its own independent media reading, from a different prompt (`VISION_SYS_B`) with no shared cache entry, and therefore its own context.
- **Scope.** 60 scored cases, 0 samples. Unit tests `MediaRequirementRouting`.
- **Result (partial, 186 of 500 cases before the $5 guard).** case_157 is now correct, funding ad_98, with both independent drafts agreeing. case_52 funds ad_71 in both drafts. case_409 and case_595 were not reached.
- **Cost finding.** The v3 cold run (NO_DISK_CACHE) re-read every ad in every case (867 media readings), and the cache kept only the last reading per ad. Replaying v3 with the cache on therefore missed for about 100 unaffected cases, so the "cached" v4 cost about $5 for 186 cases instead of about $3 for the 60 flagged ones.
- **Proposed fix (not implemented; needs approval).** Memoize media readings per ad within a run even when the disk cache is off.

## D24 In-run media memo and dry-run projection; v4 not finished (2026-12-13)
- **Implemented (branch `v4-experiment`).** `LLM.call` memoizes intent parses and media readings per request key within a run, even with NO_DISK_CACHE=1, with a per-key lock so concurrent cases wait instead of duplicating. A future cold run therefore reads each ad once and leaves consistent disk entries. Unit test `InRunMediaMemo`.
- **Also implemented.** `DRY_RUN=1` runs the full pipeline with no API calls and logs every cache miss with its pre-call estimate.
- **What the memo cannot do.** It cannot recover the per-case readings the v3 cold run overwrote, so v3's unaffected cases still miss.
- **Dry run.** 238 of the 314 unfinished cases miss; 0 of the 186 finished do. Projection from v4's actual per-case costs: media 38 × $0.083 + other Sonnet 78 × $0.054 + Haiku 122 × $0.011 = **$8.69**. That is above the user's $7 stop threshold, so v4 was **not run**.
- **Repo.** Per the user's instruction, the v4 work lives on branch `v4-experiment` (tag `code-freeze-v4` and later commits). Branch `solution` code/ and root output.csv / code.zip are restored to exactly v3.
