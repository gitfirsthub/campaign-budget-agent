"""Pick a fixed, reproducible slice of hard SCORED cases by trap family (seed 7) -> dev_slice.json.
Prefers twin pairs (identical request text, different data) so each pair is an oracle for the other."""
from __future__ import annotations

import collections
import json
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent.data import DATASET, load_requests  # noqa: E402
from agent.engine import gather  # noqa: E402

reqs = load_requests(DATASET / "marketing_requests.csv")
twin = collections.defaultdict(list)
for r in reqs:
    twin[tuple(v for k, v in r.items() if k != "case_id")].append(r["case_id"])
partner = {c: [x for x in g if x != c] for g in twin.values() for c in g}

fam = collections.defaultdict(list)
for r in reqs:
    q, ev = r["question"], gather(r)
    reasons = " ".join(l["reason"] for l in ev["limits_all"])
    arms = collections.Counter((a["comparison_id"], a["arm_id"]) for a in ev["ab"])
    tags = {
        "ab_confound": any("CTA changed" in a["changed_element"] for a in ev["ab"]),
        "ab_pooling": any(v > 1 for v in arms.values()),
        "pilot_verify": any(re.search(r"verify the treatment|pilot audit", a["assignment_method"] + a["changed_element"], re.I) for a in ev["ab"]),
        "conditional_limit": bool(re.search(r"requires|silent graphic|side-on|body copy|footage that actually played|label", reasons, re.I)),
        "priced_test": bool(re.search(r"per arm|setup fee", q, re.I)),
        "net_value": r["objective"] == "net_value",
        "max_confirmed": r["objective"] == "max_confirmed_outcomes",
        "shared_cap": bool(re.search(r"shared cap", q, re.I)),
        "at_least_n": bool(re.search(r"at least \d+", q, re.I)),
        "reference_extract": bool(re.search(r"reference extract", q, re.I)),
        "planning_deck": bool(re.search(r"deck", q, re.I)),
        "zero_count_test": bool(re.search(r"settled count of zero", q, re.I)),
        "label_required": bool(re.search(r"requires the shipped creative", q, re.I)),
        "language": bool(re.search(r"telugu|marathi|language", q + reasons, re.I)),
    }
    for t, on in tags.items():
        if on:
            fam[t].append(r["case_id"])

rng = random.Random(7)
chosen, by_family = [], {}
for t in sorted(fam):
    pool = sorted(fam[t], key=lambda c: int(c.split("_")[1]))
    rng.shuffle(pool)
    picked = []
    for c in pool:
        if len(picked) >= 4:
            break
        if c in chosen or c in picked:
            continue
        picked.append(c)
        if partner.get(c) and len(picked) < 4 and partner[c][0] not in chosen:
            picked.append(partner[c][0])
    by_family[t] = picked
    chosen += [c for c in picked if c not in chosen]
out = {"seed": 7, "n": len(chosen), "families": by_family, "family_sizes": {k: len(v) for k, v in fam.items()}, "cases": chosen}
(HERE / "dev_slice.json").write_text(json.dumps(out, indent=1))
print(json.dumps({k: len(v) for k, v in fam.items()}), len(chosen))
