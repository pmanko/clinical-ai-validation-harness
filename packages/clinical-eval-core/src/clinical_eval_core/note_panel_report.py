"""Offline paired comparisons on a shared set of claims, retaining each judge's votes."""

from __future__ import annotations

from collections import Counter
from itertools import combinations, product
import re

from .agreement import gwet_ac1
from .note_panel import (
    MODELS, PASSES, PDSQI9_CHECKLIST_KEYS, digest, encode, inputs, judge_prompt,
    read, save, session, slot, validate_vote,
)

OUTCOMES = ("agreed_pass", "agreed_fail", "disputed")
AGENTS = ("openrouter", "codex")


def majority(votes):
    label, count = Counter(votes).most_common(1)[0]
    return label if count > len(votes) / 2 else "?"


def decision(left, right):
    a, b = majority(left), majority(right)
    if a != b or a in {"X", "?"}:
        return "disputed"
    return "agreed_fail" if a in {"U", "F"} else "agreed_pass"


def dispute_reason(left, right):
    a, b = majority(left), majority(right)
    if "X" in (a, b):
        return "extraction"
    if "?" in (a, b):
        return "no_majority"
    if {a, b} == {"S", "B"}:
        return "framing"
    return "failure_split"


def summarize(pairs, *, checklist=False):
    """Use all three within-judge pairs and all nine cross-judge pairs per item."""
    n = len(pairs)
    counts = Counter(decision(a, b) for a, b in pairs)
    within = {}
    for i, agent in enumerate(AGENTS):
        runs = [pair[i] for pair in pairs]
        within[agent] = {
            "unanimous": sum(len(set(run)) == 1 for run in runs),
            "pairs_agree": sum(a == b for run in runs for a, b in combinations(run, 2)),
            "pairs": n * PASSES * (PASSES - 1) // 2,
            "pass_counts": [dict(Counter(run[p] for run in runs)) for p in range(PASSES)],
        }
    majorities = [(majority(a), majority(b)) for a, b in pairs]
    result = {
        "n": n,
        "outcomes": {key: counts[key] for key in OUTCOMES},
        "within": within,
        "cross_agree": sum(x == y for a, b in pairs for x, y in product(a, b)),
        "cross_pairs": n * PASSES**2,
        "majority_pairs": dict(Counter(a + b for a, b in majorities)),
        "dispute_reasons": dict(Counter(
            dispute_reason(a, b) for a, b in pairs if decision(a, b) == "disputed"
        )),
        "stable_disputes": sum(
            len(set(a)) == len(set(b)) == 1 and a[0] != b[0] for a, b in pairs
        ),
    }
    if checklist:
        result["ac1"] = gwet_ac1(majorities, categories=("P", "F"))
    return result


def _paired_item(votes, group, key):
    a, b = ["".join(v[group][key][0] for v in votes[agent]) for agent in AGENTS]
    return {"id": key, "votes": [a, b], "decision": decision(a, b)}


def _numeric_gaps(case, claims):
    # A transcription check only. Numbered list markers are not clinical values.
    def numbers(s):
        return set(re.findall(r"\d+(?:\.\d+)?", s))

    by_line = {}
    for c in claims:
        by_line.setdefault(c["line"], set()).update(numbers(c["text"]))
    return [s["line"] for s in case["lines"]
            if numbers(re.sub(r"^\d+\.\s+", "", s["text"])) - by_line[s["line"]]]


def _chart(case, items, votes):
    omitted = {agent: Counter(line for row in rows for line in row["omissions"])
               for agent, rows in votes.items()}
    return {
        "case": case["index"], "cohort": case["source"][0],
        "visits": case["lines"][-1]["visit"], "source_lines": len(case["lines"]),
        "numeric_gaps": _numeric_gaps(case, items),
        "omissions": omitted,
        "claims": [_paired_item(votes, "claims", item["id"]) for item in items],
        "checklist": [_paired_item(votes, "checklist", k) for k in PDSQI9_CHECKLIST_KEYS],
    }


def _summary(charts):
    claims = [c["votes"] for chart in charts for c in chart["claims"]]
    checklist = [c for chart in charts for c in chart["checklist"]]
    omissions = [tuple(set(chart["omissions"][a]) for a in AGENTS) for chart in charts]
    return {
        "charts": len(charts),
        "visits": sum(c["visits"] for c in charts),
        "extraction": {
            "source_lines": sum(c["source_lines"] for c in charts),
            "numeric_gap_lines": sum(len(c["numeric_gaps"]) for c in charts),
            "omission_lines_any": sum(len(a | b) for a, b in omissions),
            "omission_lines_both": sum(len(a & b) for a, b in omissions),
            "claims_flagged_any": sum("X" in a + b for a, b in claims),
            "claims_flagged_both": sum("X" in a and "X" in b for a, b in claims),
        },
        "claims": summarize(claims),
        "checklist": summarize([c["votes"] for c in checklist], checklist=True),
        "criteria": {key: summarize([c["votes"] for c in checklist if c["id"] == key],
                                   checklist=True) for key in PDSQI9_CHECKLIST_KEYS},
    }


def report(root):
    """Rebuild only from verified artifacts, without any model calls."""
    manifest, frozen, pairs = inputs(root)
    policy = read(root / "protocol.json")
    if (policy["claims_sha256"] != digest(encode(frozen))
            or policy["models"] != manifest["models"] or policy["models"] != MODELS
            or policy["passes"] != manifest["passes"] or policy["passes"] != PASSES):
        raise ValueError("panel protocol mismatch")
    charts, receipts = [], {}
    for (case, claims), expected in zip(pairs, policy["prompts"], strict=True):
        prompt = judge_prompt(case, claims, policy["rubric"])
        if digest(prompt) != expected:
            raise ValueError("judge prompt changed")
        votes = {agent: [] for agent in AGENTS}
        for agent in AGENTS:
            for p in range(1, PASSES + 1):
                path = slot(root, case["index"], agent, p)
                vote = session(path, agent, prompt, lambda a: validate_vote(claims, a), 0)
                votes[agent].append(vote)
                # Identical verdicts are legitimate. Reusing the entire recorded
                # session (including provider, prompt and timing) is not a repeat.
                receipt = digest(encode(read(path)))
                if receipt in receipts.values():
                    raise ValueError(f"reused session at {path.name}")
                receipts[path.name] = receipt
        charts.append(_chart(case, claims, votes))
    cohorts = sorted({row["cohort"] for row in charts})
    data = {
        "schema_version": "note_panel_report.v1", "models": policy["models"],
        "protocol_sha256": digest(encode(policy)), "claims_sha256": policy["claims_sha256"],
        "receipts": receipts, "vote_order": list(AGENTS),
        "overall": _summary(charts), "charts": charts,
        "cohorts": {k: _summary([c for c in charts if c["cohort"] == k]) for k in cohorts},
    }
    markdown = render(data)
    save(root / "report.json", data)
    (root / "report.md").write_text(markdown, encoding="utf-8")
    return data


def render(data):
    overall = data["overall"]
    lines = [
        "# Shared-claim note evaluation", "",
        f"{overall['charts']} charts · {overall['visits']} notes · "
        f"{overall['claims']['n']:,} claims · {len(data['receipts'])} chart reviews", "",
        "Claude Sonnet 5.5 and GPT-6.3 Astra each judged the same claims three times. "
        "Each has one vote per item after taking its own majority. "
        "These results measure agreement on the supplied records. They cannot establish clinical accuracy.",
        "", "## Decisions", "",
        "| Cohort | Item | Agreed pass | Agreed failure | Disputed | Total |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for name, group in [("All", overall), *data["cohorts"].items()]:
        safe_name = re.sub(r"[^a-zA-Z0-9_. -]", "_", name)
        for kind in ("claims", "checklist"):
            summary = group[kind]
            counts = summary["outcomes"]
            lines.append(f"| {safe_name} | {kind} | {counts['agreed_pass']:,} | "
                         f"{counts['agreed_fail']:,} | {counts['disputed']:,} | {summary['n']:,} |")
    reasons = overall["claims"]["dispute_reasons"]
    lines += [
        "", "Both judges must choose the same category to agree. Supported and benign framing "
        "each pass when both judges select that label. A split between them stays disputed. "
        "Two unsupported verdicts fail. No majority or an extraction-error majority stays disputed. "
        "Checklist ties between judges stay disputed. There is no automatic tie-breaker.",
        "", "### What the disputed claims mean", "",
        f"- **{reasons.get('failure_split', 0):,}** split on whether a claim was unsupported.",
        f"- **{reasons.get('framing', 0):,}** split between supported and benign wording.",
        f"- **{reasons.get('extraction', 0):,}** had an extraction-error majority from at least one judge.",
        f"- **{reasons.get('no_majority', 0):,}** had no majority and no extraction-error majority.",
        "", "## Claims by judge", "",
        "| Judge | Pass | Supported | Benign | Unsupported | Extraction error | No majority |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for i, (agent, name) in enumerate(zip(AGENTS, ("Claude", "GPT"), strict=True)):
        summary = overall["claims"]
        totals = Counter()
        for pair, count in summary["majority_pairs"].items():
            totals[pair[i]] += count
        for p, counts in enumerate(summary["within"][agent]["pass_counts"] + [totals], 1):
            label = p if p <= PASSES else "Majority"
            cells = " | ".join(f"{counts.get(k, 0):,}" for k in "SBUX?")
            lines.append(f"| {name} | {label} | {cells} |")
    lines += [
        "", "## Repeatability", "",
        "| Item | Claude within | GPT within | Across judges | Claude stable 3/3 | GPT stable 3/3 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for kind in ("claims", "checklist"):
        s = overall[kind]
        a, b = [s["within"][agent] for agent in AGENTS]
        lines.append(f"| {kind} | {a['pairs_agree']/a['pairs']:.1%} | "
                     f"{b['pairs_agree']/b['pairs']:.1%} | {s['cross_agree']/s['cross_pairs']:.1%} | "
                     f"{a['unanimous']:,}/{s['n']:,} | {b['unanimous']:,}/{s['n']:,} |")
    lines += [
        "", "Within each judge, compare all three pairs of passes. Across judges, compare all "
        "nine combinations per item. These are exact label matches, including extraction flags. "
        "The repeated votes share the same charts and cannot be counted as independent patients.",
        "", f"On {overall['claims']['stable_disputes']:,} claims and "
        f"{overall['checklist']['stable_disputes']} checklist items, each judge repeated its "
        "own label three times and the two judges disagreed.",
        "", "## Checklist by criterion", "",
        "This eight-item checklist is a custom adaptation of PDSQI-9.", "",
        "| Criterion | Both pass | Both fail | Claude alone fails | GPT alone fails | Gwet's AC1 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, s in overall["criteria"].items():
        p = s["majority_pairs"]
        ac1 = "—" if s["ac1"] is None else f"{s['ac1']:.3f}"
        lines.append(f"| {key.replace('_', ' ')} | {p.get('PP', 0)} | {p.get('FF', 0)} | "
                     f"{p.get('FP', 0)} | {p.get('PF', 0)} | {ac1} |")
    e = overall["extraction"]
    lines += [
        "", "AC1 adjusts for chance agreement between the two majority votes across charts.",
        "", "## Extraction checks", "",
        f"Claude extracted claims once from all {e['source_lines']:,} nonempty note lines without "
        "the reference chart. Every line has at least one linked claim. "
        f"{e['numeric_gap_lines']} lines had a source number missing from the extracted text "
        "after ignoring numbered list markers.", "",
        f"At least one pass flagged an omission on {e['omission_lines_any']} lines. "
        f"Both judges flagged {e['omission_lines_both']} of those lines in at least one pass each. "
        f"At least one pass flagged {e['claims_flagged_any']} claims as distorted. "
        f"Both judges flagged {e['claims_flagged_both']} of those claims at least once.", "",
        "Flags are review leads. An omission can be missed by both judges. Claude also served "
        "as the extractor, which may influence agreement. Source snapshots may themselves have "
        "timeline errors. This is a development exercise on previously reviewed charts.", "",
        "## Evidence", "",
        "The local report.json stores counts, each item's decision and all six labels in "
        "Claude then GPT order. Match the case number and claim ID to claims.json, the original "
        "lines in run_manifest.json and the individual files under judgments/ for reasons. "
        "The original note runs were left unchanged.", "",
        f"Claim set `{data['claims_sha256']}`", "",
        f"Protocol `{data['protocol_sha256']}`", "",
    ]
    return "\n".join(lines)
