import hashlib
import re
from typing import Any


JOB_MODEL_SCHEMA_VERSION = "1.0"
CRITERION_CATEGORIES = {"behaviour", "technical", "knowledge", "qualification", "experience"}
ANONYMOUS_ORGANISATION_VALUES = {"private", "confidential", "undisclosed", "not disclosed"}
GENERIC_IDENTITY_VALUES = {"nature", "team", "organisation", "organization", "government"}


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" \t•▪■*-–—")


def _criterion_id(text: str) -> str:
    return f"C{hashlib.sha1(text.lower().encode('utf-8')).hexdigest()[:10].upper()}"


def _identity_value(value: str) -> str:
    value = re.sub(r"^\s*[-*+]\s*", "", value)
    return _clean(value.replace("*", "")).strip(" :")


def _identity_source(text: str, match: re.Match, value: str) -> dict[str, Any]:
    return {"source_text": match[0].strip(), "source_start": match.start(), "source_end": match.end(),
            "confidence": "high", "value": value}


def job_identity(text: str, company: str, position_title: str = "") -> dict[str, Any]:
    text = re.sub(r"[\uf000-\uf8ff•▪◦‣]+", "\n", text)
    candidates = []
    for match in re.finditer(r"(?im)^\s*(advertiser|recruiter|agency|employer|hiring organi[sz]ation|company)\s*:\s*([^\n]+)", text):
        candidates.append({"name": match[2].strip(), "kind": match[1].lower(), "source_text": match[0].strip(),
                           "source_start": match.start(), "source_end": match.end(), "confidence": "high",
                           "selection_reason": "Explicitly labelled in the advertisement."})
    occurrence = re.search(re.escape(company.strip()), text, re.I) if company.strip() else None
    if company.strip():
        candidates.append({"name": company.strip(), "kind": "company", "source_text": occurrence[0] if occurrence else company.strip(),
                           "source_start": occurrence.start() if occurrence else None, "source_end": occurrence.end() if occurrence else None,
                           "confidence": "high" if occurrence else "unconfirmed", "selection_reason": "Saved organisation field; confirm against the advertisement."})
    relationship = re.search(
        r"(?im)^\s*(?:(?:advertiser|recruiter|recruitment agency|agency)\s*:\s*[^\n]*\b(?:on behalf of|representing)\b|"
        r"[^\n]+?\s+is\s+recruiting\s+on\s+behalf\s+of\b)[^\n]*",
        text,
    )
    reliable = [c for c in candidates if c["confidence"] == "high"
                and not re.fullmatch(r"(?i)wa\s+gov", c["name"])
                and c["name"].strip().casefold() not in ANONYMOUS_ORGANISATION_VALUES]
    advertiser = next((c["name"] for c in reliable if c["kind"] in {"advertiser", "recruiter", "agency"}), "")
    hiring = next((c["name"] for c in reliable if c["kind"] in {"employer", "hiring organisation", "hiring organization"}), "")
    labelled: dict[str, tuple[str, dict]] = {}
    conflicts: set[str] = set()
    labels = {
        "department": "department_full_name", "agency": "department_full_name",
        "organisation": "hiring_organisation", "organization": "hiring_organisation",
        "division": "division", "branch": "branch", "position title": "role_title",
        "role title": "role_title", "position number": "position_number",
        "position id": "position_number", "reference": "position_number", "location": "location",
    }
    pattern = re.compile(r"(?im)^\s*(?:[-*+]\s*)?(?:\*\*)?([a-z][a-z ]+?)(?:\s*:\s*|\s*:\*\*\s*)([^\n]+)$")
    header_labels = set()
    recognised_header_labels = {
        "region", "department", "agency", "employment type", "closing at", "levels", "branch",
        "division", "classification", "fte", "position number", "position id", "position title", "role title",
        "location", "occupation",
    }
    for match in pattern.finditer(text):
        label = _identity_value(match[1]).casefold()
        if label in recognised_header_labels:
            header_labels.add(label)
        field = labels.get(label)
        value = _identity_value(match[2])
        if field and value and value.casefold() not in GENERIC_IDENTITY_VALUES:
            if field in labelled and _identity_value(labelled[field][0]).casefold() != value.casefold():
                conflicts.add(field)
            else:
                labelled[field] = (value, _identity_source(text, match, value))
    for field in conflicts:
        labelled.pop(field, None)
    meaningful = []
    for line in re.finditer(r"(?m)^[^\r\n]+", text):
        value = _identity_value(line[0])
        if value and value not in {"窗体顶端", "窗体底端"}:
            meaningful.append((line[0], value, line.start(), line.end()))
    name_pattern = re.compile(
        r"(?i)(?:(?:Department|Agency|Authority|Commission) of [\w &'’.,()/\-]+|"
        r"[\w &'’.,()/\-]+ (?:Agency|Authority|Commission))"
    )
    department_candidates = []
    if "department_full_name" in labelled:
        department_candidates.append(labelled["department_full_name"])
    company_key = re.sub(r"[^\w]+", " ", company.casefold()).strip()
    for raw, value, start, end in meaningful[:15]:
        value_key = re.sub(r"[^\w]+", " ", value.casefold()).strip()
        if name_pattern.fullmatch(value) and (len(header_labels) >= 2 or (company_key and value_key == company_key)):
            department_candidates.append((value, {"source_text": raw.strip(), "source_start": start,
                                                  "source_end": end, "confidence": "high", "value": value}))
    unique_departments = {re.sub(r"[^\w]+", " ", value.casefold()).strip(): (value, source)
                          for value, source in department_candidates}
    if len(unique_departments) > 1:
        conflicts.add("department_full_name")
        labelled.pop("department_full_name", None)
    elif unique_departments:
        labelled["department_full_name"] = next(iter(unique_departments.values()))
    if position_title and "role_title" not in labelled and "role_title" not in conflicts:
        match = re.search(re.escape(position_title.strip()), text, re.I)
        if match:
            labelled["role_title"] = (position_title.strip(), _identity_source(text, match, position_title.strip()))
    department = labelled.get("department_full_name", ("", {}))[0]
    hiring = department or labelled.get("hiring_organisation", (hiring, {}))[0] or hiring
    display = department or hiring or advertiser or next((c["name"] for c in reliable), "")
    fields = {key: value for key, (value, _source) in labelled.items()}
    sources = {key: source for key, (_value, source) in labelled.items()}
    return {"advertiser": advertiser, "hiring_organisation": hiring,
            "recruitment_relationship": relationship[0].strip() if relationship else "",
            "organisation_display_name": display, "name_candidates": candidates,
            "department_full_name": department, "division": fields.get("division", ""),
            "branch": fields.get("branch", ""),
            "position_number": fields.get("position_number", ""),
            "role_title": fields.get("role_title", ""), "location": fields.get("location", ""),
            "field_sources": sources,
            "identity_warnings": sorted(conflicts),
            "selection_reason": "Use the explicit recruiter or employer name; otherwise use a name present in the advertisement." if display else "No reliable name; use a neutral greeting until confirmed."}


def advertised_skill_tags(text: str) -> list[dict]:
    tags = []
    for block in re.finditer(r"(?im)^[ \t]*(?:advertised skill tags|skill tags|skills? (?:listed|tags)|key skills)[ \t]*(?::[ \t]*([^\n]+)|:?[ \t]*\n((?:[ \t]*[-•]?[ \t]*[A-Za-z][A-Za-z /&-]{2,55}\n?){1,12}))", text):
        for name in re.split(r"[,|;•\n]", block[1] or block[2]):
            name = name.strip()
            if name and name.casefold() not in {item["text"].casefold() for item in tags}:
                tags.append({"text": name, "criteria_id": _criterion_id(name), "source_text": block[0].strip(),
                             "source_start": block.start(), "source_end": block.end(), "page_region": "skill_tags",
                             "source_type": "advertisement", "match_type": "gap", "conflict_note": "Body requirements take precedence over page labels."})
    return tags


def match_advertised_tags(model: dict, matches: dict, ckb: list[dict]) -> list[dict]:
    by_id = {str(item.get("evidence_id")): item for item in ckb}
    matched = {item.get("criteria_id"): item for item in matches.get("matches") or []}
    result = []
    for tag in model.get("advertised_skill_tags") or []:
        match = matched.get(tag["criteria_id"], {})
        ids = [str(value) for value in match.get("matched_evidence") or [] if str(value) in by_id]
        classification = {"direct": "direct", "inferred": "adjacent"}.get(match.get("match_type"), "gap") if ids else "gap"
        source = " ".join(str(by_id[value].get("source_text") or "") for value in ids)
        if tag["text"].casefold() == "contract management" and not re.search(r"(?i)\bcontract(?:s|ual)?\b", source):
            classification = "adjacent" if ids else "gap"
        result.append({**tag, "match_type": classification, "evidence_ids": ids,
                       "allowed_in_key_skills": classification == "direct", "source_detail": source,
                       "reason": str(match.get("reasoning") or "No verified supporting fact."),
                       "wording_rule": "Use the supported capability." if classification == "direct" else "Use only narrower source wording." if classification == "adjacent" else "Omit from candidate skills."})
    return result


def is_selection_instruction(text: str) -> bool:
    cleaned = _clean(text)
    return bool(
        re.search(
            r"(?i)\b(?:applicants?|candidates?)\s+(?:must|should|are required to)\s+"
            r"(?:address|respond to|provide|submit).{0,80}\b(?:criteria|criterion|requirements?|responses?)\b",
            cleaned,
        )
        or re.search(r"(?i)\b(?:maximum|limit|no more than|not exceed|up to)\b.*\b(?:words?|pages?)\b", cleaned)
        or re.search(r"(?i)^(?:these|the following)\s+(?:criteria|responses?).*\b(?:addressed|answered|pages?|words?)\b", cleaned)
        or re.search(r"(?i)\bcover(?:ing)? letter\b.{0,100}\b(?:address|respond|criteria)\b", cleaned)
        or re.search(r"(?i)^(?:the following|these)\s+work[- ]related requirements\b.*\b(?:read|context)\b", cleaned)
    )


def _meaningful_lines(value: str) -> list[str]:
    lines: list[str] = []
    for raw in value.splitlines():
        cleaned = _clean(re.sub(r"^\s*(?:\d+[.)]|[a-z][.)])\s*", "", raw, flags=re.IGNORECASE))
        if is_selection_instruction(cleaned):
            continue
        if len(cleaned) >= 12 and not re.fullmatch(r"(?i)(?:(?:essential|desirable)(?: selection)?(?: criteria| requirements)?|selection criteria|requirements|responsibilities):?", cleaned):
            lines.append(cleaned)
    return lines


def formal_criteria(value: str) -> list[dict]:
    """Keep numbered criteria intact across wrapped lines; retain source spans."""
    heading = re.compile(r"(?im)^[ \t]*(essential(?: selection)?(?: criteria| requirements)?|desirable(?: selection)?(?: criteria| requirements)?|selection criteria|work[- ]related requirements)[ \t]*:?[ \t]*$")
    stops = re.compile(r"(?im)^[ \t]*(?:how to apply|application instructions?|qualifications?|certification|approval)[ \t]*:?[ \t]*$")
    boundary = stops.search(value)
    end = boundary.start() if boundary else len(value)
    markers = list(re.finditer(r"(?m)^[ \t]*(\d+)[.)][ \t]+", value[:end]))
    result = []
    for index, marker in enumerate(markers):
        finish = markers[index + 1].start() if index + 1 < len(markers) else end
        next_heading = heading.search(value, marker.end(), finish)
        if next_heading:
            finish = next_heading.start()
        raw = value[marker.end():finish]
        raw = re.sub(r"(?im)^[ \t]*(?:page\s+)?\d+\s+(?:of|/)\s+\d+[ \t]*$", "", raw)
        raw = "\n".join(line for line in raw.splitlines() if not is_selection_instruction(line))
        text = _clean(raw)
        if not text or is_selection_instruction(text):
            continue
        preceding = list(heading.finditer(value, 0, marker.start()))
        kind = "desirable" if (preceding and preceding[-1][1].lower().startswith("desirable")) or re.match(r"(?i)desirable\s*:", text) else "essential"
        result.append({"criteria_text": text, "source_reference": marker[1], "source_start": marker.start(),
                       "source_end": finish, "criteria_type": kind})
    return result


def _infer_requirement_lines(job_description: str) -> list[str]:
    candidate_text = re.split(
        r"(?im)^\s*(?:we offer|what we offer|benefits|employee benefits|our benefits|perks|rewards and benefits|why join us|what(?:'|’)?s in it for you|what you(?:'|’)?ll get|our values|company values|our culture|company culture)\s*:?[ \t]*$",
        job_description,
        maxsplit=1,
    )[0]
    candidates = _meaningful_lines(candidate_text)
    about = re.search(
        r"(?ims)^\s*(?:about you|what you(?:'|’)?ll bring|what you will bring|what we(?:'|’)?re looking for|what we are looking for)\s*:?[ \t]*$\n(.+?)(?=^\s*(?:we offer|what we offer|benefits|employee benefits|our benefits|perks|rewards and benefits|why join us|what(?:'|’)?s in it for you|what you(?:'|’)?ll get|our values|company values|our culture|company culture|how to apply)\s*:?[ \t]*$|\Z)",
        candidate_text,
    )
    candidate_requirements = _meaningful_lines(about.group(1)) if about else []
    signals = re.compile(
        r"(?i)\b(?:demonstrated|experience|ability|knowledge|qualification|capability|skills?|"
        r"manage|coordinate|prepare|develop|deliver|communicat|stakeholder|must|essential|required)\b"
    )
    employer_context = re.compile(
        r"(?i)(?:\b(?:is|are)\s+(?:a|an|the)\b.{0,100}\b(?:company|contractor|provider|business|organisation|organization)\b|"
        r"^[^–—]{2,60}\s*[–—]\s*(?:we|our)\b)"
    )
    candidate_requirements = [line for line in candidate_requirements if not employer_context.search(line)]
    selected = list(dict.fromkeys([*candidate_requirements, *[
        line for line in candidates if signals.search(line) and not employer_context.search(line)
    ]]))
    return (selected or candidates)[:12]


def _categories(text: str) -> list[str]:
    lowered = text.lower()
    result: list[str] = []
    category_signals = {
        "qualification": ("degree", "qualification", "certificate", "licence", "registration"),
        "experience": ("experience", "previously", "track record", "demonstrated"),
        "knowledge": ("knowledge", "understanding", "legislation", "policy", "framework"),
        "technical": ("system", "software", "technical", "data", "analysis", "report", "project", "finance", "procurement"),
        "behaviour": ("communicat", "stakeholder", "team", "lead", "organis", "adapt", "initiative", "interpersonal"),
    }
    for category, signals in category_signals.items():
        if any(signal in lowered for signal in signals):
            result.append(category)
    return result[:3] or ["behaviour"]


def _competencies(text: str) -> list[str]:
    competency_signals = {
        "stakeholder engagement": ("stakeholder", "relationship"),
        "communication": ("communicat", "briefing", "correspondence"),
        "project delivery": ("project", "program delivery"),
        "planning and organisation": ("organis", "planning", "priorit"),
        "problem solving": ("problem", "resolve", "judgement", "initiative"),
        "leadership": ("lead", "supervis", "manage a team"),
        "technical capability": ("technical", "system", "software", "data"),
        "policy and governance": ("policy", "governance", "legislation", "compliance"),
        "reporting": ("report", "analysis", "written advice"),
        "construction or mining experience": ("construction", "mining"),
    }
    lowered = text.lower()
    found = [name for name, signals in competency_signals.items() if any(signal in lowered for signal in signals)]
    return list(dict.fromkeys(found))[:5]


def _organisation_context(job_description: str, company: str) -> str:
    company_tokens = {
        word.lower() for word in re.findall(r"[A-Za-z0-9]+", company)
        if len(word) >= 3 and word.lower() not in {"the", "and", "pty", "ltd", "limited"}
    }
    fragments = [
        _clean(fragment)
        for fragment in re.split(r"(?:\r?\n+|(?<=[.!?])\s+)", job_description)
        if _clean(fragment)
    ]
    matching = [
        fragment for fragment in fragments
        if company_tokens and any(re.search(rf"(?i)\b{re.escape(token)}\b", fragment) for token in company_tokens)
    ]
    context = " | ".join(dict.fromkeys([company.strip(), *matching]))
    return context[:1600]


def parse_word_limits(text: str) -> dict[str, Any]:
    per_patterns = (
        r"(?i)(?:maximum|limit|no more than|up to)?\s*([\d,]{2,6})\s*words?\s*(?:per|for each)\s*(?:criterion|criteria|response)",
        r"(?i)(?:each|per)\s*(?:criterion|criteria|response)\s*(?:is|has|must be|should be|:)?.{0,20}?([\d,]{2,6})\s*words?",
    )
    total_patterns = (
        r"(?i)(?:total|overall|combined)(?:\s+(?:limit|maximum))?.{0,20}?([\d,]{2,6})\s*words?",
        r"(?i)(?:maximum|limit|no more than|not exceed|up to)\s*(?:of\s*)?([\d,]{2,6})\s*words?(?!\s*(?:per|for each))",
    )
    for pattern in per_patterns:
        match = re.search(pattern, text)
        if match:
            return {"limit_scope": "per_criteria", "per_criteria_word_limit": int(match.group(1).replace(",", "")), "total_word_limit": None, "limit_instruction": _clean(match.group(0))}
    for pattern in total_patterns:
        match = re.search(pattern, text)
        if match:
            return {"limit_scope": "total", "per_criteria_word_limit": None, "total_word_limit": int(match.group(1).replace(",", "")), "limit_instruction": _clean(match.group(0))}
    return {"limit_scope": "unspecified", "per_criteria_word_limit": None, "total_word_limit": None, "limit_instruction": ""}


def build_job_model(
    job_description: str,
    selection_criteria: str | None = None,
    position_title: str = "",
    company: str = "",
) -> dict[str, Any]:
    selection_text = (selection_criteria or "").strip()
    formal = formal_criteria(selection_text)
    explicit_lines = [item["criteria_text"] for item in formal] if formal else _meaningful_lines(selection_text)
    looks_like_formal_criteria = bool(re.search(r"(?im)^\s*(?:selection criteria|\d+[.)]|essential\b|desirable\b)", selection_text))
    brief_guidance = bool(selection_text) and not looks_like_formal_criteria and len(selection_text) <= 220 and len(explicit_lines) <= 3
    if selection_text and not brief_guidance:
        lines, criterion_type, requirement_mode = explicit_lines, "essential", "explicit_selection_criteria"
    else:
        lines, criterion_type, requirement_mode = _infer_requirement_lines(job_description), "inferred", "inferred_requirements"
    criteria = []
    desirable_seen = False
    for line in lines:
        if re.search(r"(?i)\b(?:desirable|preferred|advantageous|highly regarded)\b", line):
            item_type = "desirable"
            desirable_seen = True
        else:
            item_type = criterion_type if not desirable_seen else ("desirable" if requirement_mode == "explicit_selection_criteria" else criterion_type)
        categories = _categories(line)
        criteria.append({
            "criteria_id": _criterion_id(line),
            "criteria_text": line,
            "criteria_type": item_type,
            "criterion_categories": categories,
            "primary_category": categories[0],
            "key_competencies": _competencies(line),
          "source": "selection_criteria" if requirement_mode == "explicit_selection_criteria" else "job_description",
        })
    for criterion in criteria:
        source = next((item for item in formal if item["criteria_text"] == criterion["criteria_text"]), None)
        if source:
            criterion.update(source)
    limits = parse_word_limits(f"{job_description}\n{selection_text}")
    tags = advertised_skill_tags(job_description)
    for tag in tags:
        if not any(item["criteria_id"] == tag["criteria_id"] for item in criteria):
            criteria.append({"criteria_id": tag["criteria_id"], "criteria_text": tag["text"], "criteria_type": "inferred",
                             "criterion_categories": _categories(tag["text"]), "primary_category": _categories(tag["text"])[0],
                             "key_competencies": _competencies(tag["text"]), "source": "advertised_skill_tag"})
    return {
        "schema_version": JOB_MODEL_SCHEMA_VERSION,
        "position_title": position_title.strip(),
        "organisation": company.strip(),
        "job_identity": job_identity(job_description, company, position_title),
        "advertised_skill_tags": tags,
        "role_summary": _clean(job_description)[:800],
        "organisation_context": _organisation_context(job_description, company),
        "requirement_mode": requirement_mode,
        "brief_guidance": selection_text if brief_guidance else "",
        "criteria": criteria,
        **limits,
    }


def validate_job_model(model: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if model.get("schema_version") != JOB_MODEL_SCHEMA_VERSION:
        errors.append("Unsupported Job Model schema version.")
    if model.get("limit_scope") not in {"per_criteria", "total", "unspecified"}:
        errors.append("Invalid limit_scope.")
    identity = model.get("job_identity") or {}
    for field in ("department_full_name", "division", "branch", "position_number", "role_title", "location"):
        value = str(identity.get(field) or "")
        if not value:
            continue
        source = (identity.get("field_sources") or {}).get(field) or {}
        excerpt = str(source.get("source_text") or "")
        start, end = source.get("source_start"), source.get("source_end")
        if (not excerpt or not isinstance(start, int) or not isinstance(end, int) or start < 0 or end < start
                or re.sub(r"[^\w]+", " ", value.casefold()).strip() not in re.sub(r"[^\w]+", " ", excerpt.casefold()).strip()):
            errors.append(f"Job identity field {field} has no exact source.")
    for index, criterion in enumerate(model.get("criteria") or [], start=1):
        if criterion.get("criteria_type") not in {"essential", "desirable", "inferred"}:
            errors.append(f"Criterion {index} has an invalid criteria_type.")
        categories = set(criterion.get("criterion_categories") or [])
        if not categories or not categories <= CRITERION_CATEGORIES:
            errors.append(f"Criterion {index} has invalid categories.")
        if not str(criterion.get("criteria_text") or "").strip():
            errors.append(f"Criterion {index} has no criteria_text.")
        for field in ("source_id", "source_section", "source_reference"):
            if field in criterion and not isinstance(criterion[field], str):
                errors.append(f"Criterion {index} has invalid {field}.")
    return errors
