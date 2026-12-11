import json
from calendar import monthrange
from datetime import date, datetime
import re
from typing import Any
from .delivery_checks import is_public_employer


COVER_LETTER_PLAN_SCHEMA_VERSION = "2.0"

COVER_LETTER_FACT_RULES = (
    "Every applicant employment claim, including opening summaries, must be supported by plan-selected evidence; "
    "a document_evidence_policy candidate is also permitted only in a declared narrative slot or as a replacement for failed selected evidence; "
    "prohibited and other unselected records are not permission to use them. Check actual prose, not only declared IDs. "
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
    if re.fullmatch(r"(?i)present|current|ongoing|now", value.strip()):
        return date.max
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


def _employment_recency(item: dict[str, Any]) -> date:
    period = item.get("time_period") or {}
    end = str(period.get("end") or "").strip()
    if not end and str(period.get("start") or "").strip():
        return date.max
    return _employment_end(end) or date.min


_YEAR_WORD = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)"


def _opening_paragraph(content: str) -> str:
    paragraphs = [value.strip() for value in re.split(r"\n\s*\n", content) if value.strip()]
    return next((value for value in paragraphs if re.search(r"\b(?:I|my|me)\b", value, re.I)), paragraphs[0] if paragraphs else "")


def ensure_cover_letter_opening(content: str, plan: dict[str, Any]) -> str:
    identity = plan.get("job_identity") or {}
    allowed = set((plan.get("opening_contract") or {}).get("allowed_job_identity_fields") or identity)
    role = str(identity.get("role_title") or "").strip() if "role_title" in allowed else ""
    organisation = ""
    if {"department_full_name", "hiring_organisation"} & allowed:
        organisation = str(identity.get("organisation_display_name") or identity.get("department_full_name")
                           or identity.get("hiring_organisation") or "").strip()
    if not role and not organisation:
        return content
    opening = _opening_paragraph(content)
    normalised = _identity_text(opening)
    if (not role or _identity_text(role) in normalised) and (not organisation or _identity_text(organisation) in normalised):
        return content
    if role and organisation:
        sentence = f"Please consider my application for the {role} position at {organisation}."
    elif role:
        sentence = f"Please consider my application for the {role} position."
    else:
        sentence = f"Please consider my application at {organisation}."
    return content.replace(opening, sentence + "\n" + opening, 1)


def _has_matching_closed_range(sentence: str, candidates: list[dict[str, Any]]) -> bool:
    ranges = re.findall(r"\bfrom\s+([A-Za-z]+\s+\d{4})\s+(?:to|[-–—])\s+([A-Za-z]+\s+\d{4})\b", sentence, re.I)
    for start, end in ranges:
        parsed = (_employment_end(start), _employment_end(end))
        for item in candidates:
            period = item.get("time_period") or {}
            if parsed == (_employment_end(str(period.get("start") or "")), _employment_end(str(period.get("end") or ""))):
                return True
    return False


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
    selected_ids = permitted_cover_letter_evidence_ids(plan)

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
    if len(re.findall(r"\b[\w'-]+\b", content)) > 450:
        issues.append({"type": "cover_letter_too_long", "severity": "advisory", "display_level": "advisory",
                       "blocks_release": False, "description": "The cover letter exceeds the 450-word product guideline.",
                       "location": "document_wide",
                       "recommended_action": "Delete or combine lower-priority detail; do not add content."})
    opening = _opening_paragraph(body)
    opening_names = {name for name in selected_employers if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", normalise(opening))}
    if opening_names or re.search(r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{4}\b", opening, re.I):
        issues.append({"type": "opening_contains_role_detail", "severity": "advisory", "display_level": "advisory",
                       "blocks_release": False, "description": "The opening paragraph contains employment-role detail.",
                       "location": opening, "evidence": "",
                       "recommended_action": "The opening paragraph contains role detail; consider moving it to the matching experience paragraph."})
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
        closed_range = _has_matching_closed_range(sentence, candidates)
        if (ended and (present or explicit_current) and not closed_range) or unestablished:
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
    for criteria_id in plan.get("unassigned_priority_ids") or []:
        issues.append({
            "type": "requirement_omission", "severity": "advisory", "display_level": "advisory",
            "blocks_release": False, "requirement_id": criteria_id,
            "description": "A Cover Letter priority has no evidence-matched narrative slot.",
            "location": "document_wide", "evidence": criteria_id,
            "recommended_action": "Leave the priority unassigned unless supported applicant evidence is added.",
        })
    allowed_claim = str((plan.get("opening_contract") or {}).get("allowed_experience_claim") or "").strip()
    opening = _opening_paragraph(body)
    year_claims = re.findall(rf"(?i)\b{_YEAR_WORD}\+?\s+years?\b[^.!?\n]{{0,80}}", opening)
    if allowed_claim:
        if year_claims and _identity_text(allowed_claim) not in _identity_text(opening):
            issues.append({
                "type": "unsupported_claim", "description": "The opening changes the permitted experience-duration wording.",
                "location": "opening", "evidence": allowed_claim,
                "recommended_action": "Use the aggregate allowed claim exactly or omit the duration.",
            })
        if any("total employment experience" not in _identity_text(claim)
               and "administration and project support experience" not in _identity_text(claim)
               for claim in year_claims):
            issues.append({
                "type": "unsupported_claim", "description": "The opening attaches experience duration to a specific title or unsupported scope.",
                "location": "opening", "evidence": allowed_claim,
                "recommended_action": "Describe duration only as total employment or administration and project support experience.",
            })
    elif year_claims:
        issues.append({
            "type": "unsupported_claim", "description": "The letter states a duration when no aggregate duration is available.",
            "location": "opening", "evidence": "No aggregate claim",
            "recommended_action": "Remove the duration claim.",
        })
    identity_values = [_identity_text(value) for value in (plan.get("job_identity") or {}).values() if isinstance(value, str) and value.strip()]
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", body):
        sentence_tokens = re.findall(r"[a-z0-9]+", sentence.casefold())
        if len(sentence_tokens) < 5 or any(value and value in _identity_text(sentence) for value in identity_values):
            continue
        quoted = bool(re.search(r"[\"“”][^\"“”]+[\"“”]", sentence))
        if quoted:
            continue
        requirement_recap = bool(re.match(r"(?i)^\s*The (?:advertised role|role|position) requires\b", sentence))
        for priority in plan.get("priorities") or []:
            requirement_tokens = re.findall(r"[a-z0-9]+", str(priority.get("requirement") or "").casefold())
            requirement_ngrams = {tuple(requirement_tokens[index:index + 5]) for index in range(max(0, len(requirement_tokens) - 4))}
            sentence_ngrams = {tuple(sentence_tokens[index:index + 5]) for index in range(max(0, len(sentence_tokens) - 4))}
            if requirement_recap or requirement_ngrams & sentence_ngrams:
                issues.append({
                    "type": "jd_wording_repeated", "severity": "advisory", "display_level": "advisory",
                    "blocks_release": False, "description": "A cover-letter sentence repeats the advertised requirement wording.",
                    "location": sentence, "evidence": str(priority.get("criteria_id") or ""),
                    "recommended_action": "Replace the sentence with an applicant fact that responds to the requirement.",
                })
                break
    return issues


def selected_cover_letter_evidence_ids(plan: dict[str, Any]) -> set[str]:
    return {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or [] if item.get("evidence_id")}


def permitted_cover_letter_evidence_ids(plan: dict[str, Any]) -> set[str]:
    policy = plan.get("document_evidence_policy") or {}
    return selected_cover_letter_evidence_ids(plan) | set(map(str, policy.get("candidate") or []))


def cover_letter_evidence_pack(ckb_json: str, plan_json: str) -> list[dict[str, Any]]:
    try:
        ckb, plan = json.loads(ckb_json or "[]"), json.loads(plan_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return []
    by_id = {str(item.get("evidence_id")): item for item in ckb if isinstance(item, dict)}
    policy = plan.get("document_evidence_policy") or {}
    selected = selected_cover_letter_evidence_ids(plan)
    candidates = set(map(str, policy.get("candidate") or []))
    ordered_ids = [str(item.get("evidence_id")) for item in plan.get("selected_evidence") or []]
    ordered_ids.extend(value for value in policy.get("candidate") or [] if str(value) not in selected)
    return [{**by_id[evidence_id], "_document_evidence_status": "selected" if evidence_id in selected else "candidate"}
            for evidence_id in ordered_ids if evidence_id in by_id and evidence_id in selected | candidates]


def build_cover_letter_plan(
    job_model: dict[str, Any],
    matches: dict[str, Any],
    ckb: list[dict[str, Any]],
    applicant_profile: Any | None = None,
    evidence_already_detailed: list[str] | None = None,
    evidence_allocation: dict[str, Any] | None = None,
    aggregate_experience: dict[str, Any] | None = None,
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
    public_candidates = [evidence_id for evidence_id in evidence_candidates if is_public_employer(evidence_by_id[evidence_id])]
    recent_public = max(public_candidates, key=lambda evidence_id: (
        _employment_recency(evidence_by_id[evidence_id]).toordinal(),
        evidence_id,
    ), default=None)
    if recent_public and recent_public not in selected_ids:
        selected_ids.append(recent_public)
        selected_evidence.append({
            "evidence_id": recent_public,
            "source_section": str(evidence_by_id[recent_public].get("source_section") or "Master Resume"),
            "previously_detailed": recent_public in detailed,
            "allocation_use": allocation_by_id.get(recent_public, {}).get("cover_letter", {}).get("use", "primary"),
            "purpose": "mandatory_recent_public_sector_context",
        })
        for comparison in comparisons:
            if comparison["evidence_id"] == recent_public:
                comparison.update(selected=True, reason="Selected as the latest explicitly supported public-sector source.")
    for priority in priorities:
        priority["selected_evidence_ids"] = [value for value in priority["candidate_evidence_ids"] if value in selected_ids]
    relevant_ids = {value for priority in priorities for value in priority["candidate_evidence_ids"]}
    resume_ids = {evidence_id for evidence_id, item in allocation_by_id.items() if item.get("resume")}
    candidate_ids = sorted((resume_ids & relevant_ids) - set(selected_ids))
    policy = {
        "selected": list(dict.fromkeys(selected_ids)),
        "candidate": candidate_ids,
        "prohibited": sorted(set(evidence_by_id) - set(selected_ids) - set(candidate_ids)),
    }
    strongest = next((value for value in selected_ids if value != recent_public), recent_public or next(iter(selected_ids), None))
    stakeholder = next((value for value in selected_ids if value != strongest and re.search(
        r"(?i)\b(?:stakeholder|client|supplier|partner|team|meeting)\b", str(evidence_by_id[value].get("source_text") or ""))), None)
    if not stakeholder:
        stakeholder = next((value for value in selected_ids if value not in {strongest, recent_public}), strongest)
    earlier = next((value for value in selected_ids if value not in {strongest, stakeholder, recent_public}), None)
    identity = job_model.get("job_identity") or {}
    opening_contract = {
        "allowed_job_identity_fields": [field for field in ("role_title", "department_full_name", "hiring_organisation", "position_number") if identity.get(field)],
    }
    allowed_claim = str((aggregate_experience or {}).get("allowed_claim") or "").strip()
    if allowed_claim and re.fullmatch(r"\d+\+? years of (?:total employment|administration and project support) experience", allowed_claim, re.I):
        opening_contract["allowed_experience_claim"] = allowed_claim
    else:
        opening_contract["tenure_omitted_reason"] = "aggregate_claim_unavailable" if not allowed_claim else "aggregate_claim_format_not_allowed"
    slots = [
        {"section": "opening", "required": True, "selected_evidence_ids": [], "allowed_job_identity_fields": opening_contract["allowed_job_identity_fields"], "sentence_budget": 2},
        {"section": "strongest_relevant_experience", "required": bool(strongest), "selected_evidence_ids": [strongest] if strongest else [], "allowed_job_identity_fields": [], "sentence_budget": 3},
        {"section": "stakeholder_coordination", "required": bool(stakeholder), "selected_evidence_ids": [stakeholder] if stakeholder else [], "allowed_job_identity_fields": [], "sentence_budget": 3},
        {"section": "recent_public_sector_experience", "required": bool(recent_public), "status": "available" if recent_public else "not_available", "selected_evidence_ids": [recent_public] if recent_public else [], "allowed_job_identity_fields": [], "sentence_budget": 3},
        {"section": "earlier_experience", "required": False, "selected_evidence_ids": [earlier] if earlier else [], "allowed_job_identity_fields": [], "sentence_budget": 2},
        {"section": "motivation_and_close", "required": True, "selected_evidence_ids": [], "allowed_job_identity_fields": [], "sentence_budget": 2,
         "motivation_source": "applicant_profile" if has_declared_motivation else "neutral_close",
         "purpose": ("Use declared motivation without presenting it as employment fact."
                     if has_declared_motivation else
                     "Use a neutral close without inventing applicant motivation, values or purpose; close without adding a new capability or recap, and state unrelated confirmations in a separate sentence.")},
    ]
    evidence_slots = slots[1:5]
    used_slots: set[str] = set()
    unassigned_priority_ids = []
    for priority in priorities[:3]:
        slot = next((item for item in evidence_slots
                     if item["section"] not in used_slots
                     and set(item["selected_evidence_ids"]) & set(priority["candidate_evidence_ids"])), None)
        if slot is None:
            unassigned_priority_ids.append(priority["criteria_id"])
            continue
        slot.setdefault("assigned_priority_ids", []).append(priority["criteria_id"])
        used_slots.add(slot["section"])
    priorities_by_id = {item["criteria_id"]: item for item in priorities}
    for slot in slots:
        relevant = {
            evidence_id
            for priority_id in slot.get("assigned_priority_ids") or []
            for evidence_id in priorities_by_id[priority_id]["candidate_evidence_ids"]
        }
        slot["candidate_evidence_ids"] = sorted(relevant & set(candidate_ids))
    return {
        "schema_version": COVER_LETTER_PLAN_SCHEMA_VERSION,
        "priorities": priorities,
        "selected_evidence": selected_evidence,
        "document_evidence_policy": policy,
        "candidate_comparison": comparisons,
        "job_identity": job_model.get("job_identity") or {},
        "evidence_gaps": [item["criteria_id"] for item in priorities if item["match_type"] == "insufficient"],
        "declared_intent": intent,
        "opening_contract": opening_contract,
        "narrative_plan": slots,
        "unassigned_priority_ids": unassigned_priority_ids,
    }
