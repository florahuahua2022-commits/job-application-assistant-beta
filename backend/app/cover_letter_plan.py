import json
from calendar import monthrange
from datetime import date, datetime
import re
from typing import Any


COVER_LETTER_PLAN_SCHEMA_VERSION = "1.0"

COVER_LETTER_FACT_RULES = (
    "Every applicant employment claim, including opening summaries, must be supported by plan-selected evidence; "
    "candidate_evidence_ids and unselected records are not permission to use them. Check actual prose, not only declared IDs. "
    "Use past tense for completed employment. Never say current role, currently employed, or use present-tense duties "
    "for a closed past employment period. Current employment requires explicit current/present/ongoing status or an "
    "open-ended authoritative time_period; missing dates do not establish current employment. "
    "Never infer government policies, procedures or governance expertise merely from a government employer."
)

_COVERAGE_STOPWORDS = {
    "adequate", "advanced", "and", "ability", "computer", "demonstrated", "excellent", "experience",
    "has", "knowledge", "literacy", "required", "requirement", "skills", "strong", "the", "with",
}


def _identity_text(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold().replace("&", " and ")))


def cover_letter_identity_issues(content: str, identity: dict[str, Any]) -> list[dict[str, Any]]:
    document = _identity_text(content)
    organisation = str(identity.get("department_full_name") or identity.get("hiring_organisation") or "")
    fields = (("department_full_name", organisation, True), ("role_title", str(identity.get("role_title") or ""), True),
              ("position_number", str(identity.get("position_number") or ""), False),
              ("location", str(identity.get("location") or ""), False))
    issues = []
    for field, value, blocking in fields:
        if not value or _identity_text(value) in document:
            continue
        issues.append({
            "type": "job_identity_missing", "field": field,
            "severity": "major" if blocking else "advisory",
            "display_level": "error" if blocking else "advisory", "blocks_release": blocking,
            "description": f"The cover letter does not preserve the verified {field.replace('_', ' ')}.",
            "location": "Cover letter identity", "evidence": value,
            "recommended_action": f"Use the verified {field.replace('_', ' ')} without changing its meaning.",
        })
    return issues


def _coverage_terms(value: str) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9]+", str(value or "").casefold())
            if len(token) >= 3 and token not in _COVERAGE_STOPWORDS}


def _employment_end(value: str) -> date | None:
    # Month/year precision means the end of that month/year, not its first day.
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%b %Y", "%B %Y", "%Y-%m", "%Y"):
        try:
            parsed = datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
        if fmt == "%Y":
            return parsed.replace(month=12, day=31)
        if "%d" not in fmt:
            return parsed.replace(day=monthrange(parsed.year, parsed.month)[1])
        return parsed
    return None


def _present_predicate(sentence: str) -> bool:
    # ponytail: first-person verb-form heuristic, not a grammatical parser. Unusual
    # subjects/subordinate clauses can be missed or misclassified; use a parser if
    # reviewed examples justify it. Perfect/past/modal clauses are not current duties.
    past_or_modal = set("was were had did led ran wrote made took gave held kept met built dealt felt found got knew left read saw sent set spoke spent stood taught thought understood won would could should might may must can will shall".split())
    text = sentence.casefold()
    for match in re.finditer(r"\b(?:i|we)\s+(?:(?:[a-z]+ly|also|still|often|now|never|always)\s+)*([a-z]+)\b", text):
        verb = match.group(1)
        if verb in past_or_modal or verb.endswith("ed") or verb in {"have", "has"}:
            continue
        return True
    return False


def cover_letter_contract_issues(content: str, ckb: list[dict], plan: dict, as_of: date | None = None) -> list[dict]:
    as_of = as_of or date.today()
    selected_ids = selected_cover_letter_evidence_ids(plan)

    def normalise(value: str) -> str:
        return re.sub(r"[^\w]+", " ", value.casefold()).strip()

    employers: dict[str, list[dict]] = {}
    for item in ckb:
        parts = str(item.get("source_section") or "").split(">")
        name = str(item.get("organization") or (parts[-2].split("|")[0] if len(parts) >= 3 else "")).strip()
        if normalise(name):
            employers.setdefault(normalise(name), []).append(item)
    selected_employers = {name for name, items in employers.items()
                          if any(str(item.get("evidence_id")) in selected_ids for item in items)}
    # Longest full name wins: 'ABC Services' must not also match employer 'ABC'.
    names = sorted(employers, key=len, reverse=True)
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, names)) + r")(?!\w)") if names else None
    body = re.sub(r"<!--.*?-->", "", content, flags=re.S)
    greeting = re.search(r"(?im)^\s*Dear[^\n]*\n", body)
    if greeting:
        body = body[greeting.end():]
    body = re.split(r"(?im)^\s*(?:Yours (?:sincerely|faithfully)|Kind regards|Best regards)\b", body)[0]
    issues = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n\s*\n", body):
        text = normalise(sentence)
        mentioned_names = {match.group() for match in pattern.finditer(text)} if pattern else set()
        excluded = mentioned_names - selected_employers
        # Body context mentions are deliberately subject to the same whitelist;
        # no employment-phrase or first-person classification can bypass this check.
        if excluded:
            issues.append({"type": "unmatched_evidence_used", "description": "Cover letter body names employers outside the selected evidence.",
                           "evidence": ", ".join(sorted(excluded)), "location": sentence,
                           "recommended_action": "Remove unselected employer mentions; do not expand the approved plan."})
        mentioned = [item for name in mentioned_names for item in employers[name]]
        explicit_current = bool(re.search(r"\bmy current (?:role|position|job)\b", text))
        # Remove employer adjuncts so 'I, at X, manage ...' exposes the same verb
        # as 'At X, I manage ...', without enumerating employment sentences.
        predicate = normalise(re.sub(r"(?i)\b(I|we)['’](ve|re|m|d|ll)\b",
                                    lambda m: m[1] + " " + {"ve": "have", "re": "are", "m": "am", "d": "would", "ll": "will"}[m[2].lower()], sentence))
        if pattern:
            predicate = pattern.sub(" EMPLOYER ", predicate)
        predicate = re.sub(r"\b(?:at|with|for|within|from)\s+EMPLOYER\b", " ", predicate)
        predicate = re.sub(r"\s+", " ", predicate)
        present = _present_predicate(predicate)
        candidates = mentioned or ([item for item in ckb if str(item.get("evidence_id")) in selected_ids] if explicit_current else [])
        ends = [str((item.get("time_period") or {}).get("end") or "").strip() for item in candidates]
        ended = [end for end in ends if (parsed := _employment_end(end)) is not None and parsed < as_of]
        unestablished = explicit_current and (not ends or any(not re.fullmatch(r"(?i)present|current|ongoing|now", end) and _employment_end(end) is None for end in ends))
        if (ended and (present or explicit_current)) or unestablished:
            issues.append({"type": "contradiction", "description": "Present employment wording conflicts with an ended or unestablished employment period.",
                           "location": sentence, "evidence": json.dumps([item.get("time_period") for item in candidates]),
                           "recommended_action": "Use past tense or remove the unsupported current-employment claim."})
    evidence_by_id = {str(item.get("evidence_id")): item for item in ckb}
    applicant_sentences = [sentence for sentence in re.split(r"(?<=[.!?])\s+|\n+", body)
                           if re.search(r"\b(?:I|my|me|we|our)\b", sentence, re.IGNORECASE)]
    for priority in plan.get("priorities") or []:
        if str(priority.get("match_type")) != "direct" or str(priority.get("coverage")) != "strong":
            continue
        selected = [evidence_by_id[value] for value in map(str, priority.get("selected_evidence_ids") or [])
                    if value in evidence_by_id]
        explicit_terms = _coverage_terms(priority.get("requirement")) & set().union(*(
            _coverage_terms(item.get("source_text") or item.get("action")) for item in selected
        )) if selected else set()
        if explicit_terms and not any(explicit_terms <= _coverage_terms(sentence) for sentence in applicant_sentences):
            issues.append({
                "type": "requirement_omission",
                "description": "A direct strong Cover Letter priority is not stated as a supported applicant fact.",
                "evidence": f"{priority.get('criteria_id')}: {priority.get('requirement')} | terms: {', '.join(sorted(explicit_terms))}",
                "location": "document_wide",
                "recommended_action": "State the selected evidence as an applicant fact; repeating the advertised requirement alone does not count as coverage.",
            })
    return issues


def selected_cover_letter_evidence_ids(plan: dict[str, Any]) -> set[str]:
    return {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or [] if item.get("evidence_id")}


def cover_letter_evidence_pack(ckb_json: str, plan_json: str) -> list[dict[str, Any]]:
    try:
        ckb, plan = json.loads(ckb_json or "[]"), json.loads(plan_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return []
    by_id = {str(item.get("evidence_id")): item for item in ckb if isinstance(item, dict)}
    return [by_id[str(item.get("evidence_id"))] for item in plan.get("selected_evidence") or [] if str(item.get("evidence_id")) in by_id]


def build_cover_letter_plan(
    job_model: dict[str, Any],
    matches: dict[str, Any],
    ckb: list[dict[str, Any]],
    applicant_profile: Any | None = None,
    evidence_already_detailed: list[str] | None = None,
    evidence_allocation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    role_title = str(job_model.get("position_title") or (job_model.get("job_identity") or {}).get("role_title") or "")
    role_terms = {}
    for segment in re.split(r"[/|]", role_title.casefold()):
        words = re.findall(r"[a-z]{4,}", segment)
        role_terms.update({word[:7]: 2 if index < len(words) - 1 else 1 for index, word in enumerate(words)})
    matches_by_id = {str(item.get("criteria_id")): item for item in matches.get("matches") or []}
    evidence_by_id = {str(item.get("evidence_id")): item for item in ckb}
    detailed = set(evidence_already_detailed or [])
    candidates = []
    for index, criterion in enumerate(job_model.get("criteria") or []):
        criteria_id = str(criterion.get("criteria_id"))
        match = matches_by_id.get(criteria_id, {})
        score = {"direct": 30, "inferred": 15, "insufficient": 0}.get(str(match.get("match_type")), 0)
        score += {"strong": 10, "partial": 5, "weak": 0}.get(str(match.get("coverage")), 0)
        if criterion.get("criteria_type") == "essential":
            score += 8
        candidates.append((score, -index, criterion, match))
    candidates.sort(reverse=True, key=lambda item: (item[0], item[1]))

    priorities = []
    evidence_candidates: list[str] = []
    for _score, _order, criterion, match in candidates[:3]:
        matched_ids = [str(value) for value in match.get("matched_evidence") or [] if str(value) in evidence_by_id]
        priorities.append({
            "criteria_id": str(criterion.get("criteria_id")),
            "requirement": str(criterion.get("criteria_text") or ""),
            "criteria_type": str(criterion.get("criteria_type") or "inferred"),
            "match_type": str(match.get("match_type") or "insufficient"),
            "coverage": str(match.get("coverage") or "weak"),
            "candidate_evidence_ids": matched_ids,
        })
        evidence_candidates.extend(value for value in matched_ids if value not in evidence_candidates)

    allocation_by_id = {str(item.get("evidence_id")): item for item in (evidence_allocation or {}).get("items") or []}
    comparisons = []
    covered_priorities = set()
    chosen_groups = set()
    ranked_ids = []
    remaining = list(evidence_candidates)
    needs_independent_case = any(
        re.search(r"\b(time management|organisational|multitask)\b", priority["requirement"], re.IGNORECASE)
        for priority in priorities
    )
    while remaining and len(chosen_groups) < 3:
        def rank(evidence_id):
            item = evidence_by_id[evidence_id]
            direct = {p["criteria_id"] for p in priorities if evidence_id in p["candidate_evidence_ids"] and p["match_type"] == "direct"}
            coverage = {p["criteria_id"] for p in priorities if evidence_id in p["candidate_evidence_ids"] and p["match_type"] != "insufficient"}
            period = item.get("time_period") or {}
            end = str(period.get("end") or "")
            recent = date.today().toordinal() if re.fullmatch(r"(?i)present|current|ongoing|now", end) else (_employment_end(end) or date.min).toordinal()
            detail = str(item.get("action") or item.get("source_text") or "")
            evidence_role = str(item.get("role_title") or item.get("source_section") or "")
            evidence_role_terms = {word[:7] for word in re.findall(r"[a-z]{4,}", evidence_role.casefold())}
            role_overlap = sum(weight for term, weight in role_terms.items() if term in evidence_role_terms)
            independent_case = needs_independent_case and "independent" in detail.lower()
            return (role_overlap, len(direct), len(coverage - covered_priorities), independent_case, len(detail.split()), recent, evidence_id not in detailed)
        winner = max(remaining, key=rank)
        item = evidence_by_id[winner]
        group = item.get("source_group_id") or item.get("source_section") or winner
        coverage = {p["criteria_id"] for p in priorities if winner in p["candidate_evidence_ids"] and p["match_type"] != "insufficient"}
        if len(chosen_groups) >= 2 and not coverage - covered_priorities:
            break
        chosen_groups.add(group)
        covered_priorities.update(coverage)
        members = [value for value in remaining if (evidence_by_id[value].get("source_group_id") or evidence_by_id[value].get("source_section") or value) == group]
        ranked_ids.extend(members)
        remaining = [value for value in remaining if value not in members]
    selected_ids = ranked_ids
    for priority in priorities:
        if priority["match_type"] != "direct" or priority["coverage"] != "strong":
            continue
        requirement_terms = _coverage_terms(priority["requirement"])
        candidates_for_priority = priority["candidate_evidence_ids"]
        if not candidates_for_priority:
            continue
        explicit = max(candidates_for_priority, key=lambda value: (
            len(requirement_terms & _coverage_terms(evidence_by_id[value].get("source_text") or evidence_by_id[value].get("action"))),
            str(evidence_by_id[value].get("evidence_type") or "") == "skill",
        ))
        explicit_score = len(requirement_terms & _coverage_terms(
            evidence_by_id[explicit].get("source_text") or evidence_by_id[explicit].get("action")
        ))
        selected_score = max((len(requirement_terms & _coverage_terms(
            evidence_by_id[value].get("source_text") or evidence_by_id[value].get("action")
        )) for value in selected_ids if value in candidates_for_priority), default=0)
        if (explicit_score > selected_score and explicit not in selected_ids
                and (len(chosen_groups) < 3 or str(evidence_by_id[explicit].get("evidence_type")) == "skill")):
            selected_ids.append(explicit)
    for priority in priorities:
        priority["selected_evidence_ids"] = [value for value in priority["candidate_evidence_ids"] if value in selected_ids]
    for evidence_id in evidence_candidates:
        item = evidence_by_id[evidence_id]
        comparisons.append({"evidence_id": evidence_id, "selected": evidence_id in selected_ids,
                            "source_section": item.get("source_section"), "time_period": item.get("time_period"),
                            "direct_priorities": [p["criteria_id"] for p in priorities if evidence_id in p["candidate_evidence_ids"] and p["match_type"] == "direct"],
                            "reason": "Direct priority support and complementary case coverage, then recency and source detail." if evidence_id in selected_ids else "Stronger selected cases cover these priorities; adding this case would repeat their coverage."})
    selected_evidence = [{
        "evidence_id": evidence_id,
        "source_section": str(evidence_by_id[evidence_id].get("source_section") or "Master Resume"),
        "previously_detailed": evidence_id in detailed or any(
            item.get("use") == "primary" for item in allocation_by_id.get(evidence_id, {}).get("selection_criteria") or []
        ),
        "allocation_use": allocation_by_id.get(evidence_id, {}).get("cover_letter", {}).get("use", "primary"),
        "purpose": allocation_by_id.get(evidence_id, {}).get("cover_letter", {}).get("purpose", "differentiator"),
    } for evidence_id in selected_ids]
    intent = {
        "source": "user_declared_intent_not_career_evidence",
        "target_direction": getattr(applicant_profile, "target_direction", None) or "",
        "motivation": getattr(applicant_profile, "motivation", None) or "",
        "writing_tone": getattr(applicant_profile, "writing_tone", "natural_professional") or "natural_professional",
        "preferences_notes": getattr(applicant_profile, "preferences_notes", None) or "",
    }
    has_declared_motivation = bool(intent["motivation"].strip() and intent["motivation"].strip().lower() != "not provided")
    return {
        "schema_version": COVER_LETTER_PLAN_SCHEMA_VERSION,
        "priorities": priorities,
        "selected_evidence": selected_evidence,
        "candidate_comparison": comparisons,
        "job_identity": job_model.get("job_identity") or {},
        "evidence_gaps": [item["criteria_id"] for item in priorities if item["match_type"] == "insufficient"],
        "declared_intent": intent,
        "narrative_plan": [
            {"section": "opening", "purpose": "Name the role and organisation without generic enthusiasm claims.", "target_share": 0.15},
            {"section": "role_and_organisation_alignment", "purpose": (
                "Use declared motivation and JD context; do not present intent as employment fact."
                if has_declared_motivation else
                "Use neutral advertised-role and organisation facts only; do not invent applicant motivation, values or purpose."
            ), "target_share": 0.20},
            {"section": "evidence", "purpose": "Develop selected concrete cases: action, object or context, and relevance to the role. Preserve supported tools and scope; avoid copying resume wording.", "target_share": 0.55},
            {"section": "close", "purpose": "Close naturally without adding a new capability or recap. Invite further discussion, confirm only supported requirements, and state work rights in a separate sentence rather than splicing unrelated facts together.", "target_share": 0.10},
        ],
    }
