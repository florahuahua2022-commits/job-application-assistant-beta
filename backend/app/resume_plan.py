import json
import re
from datetime import datetime
from collections import defaultdict
from typing import Any
from .ckb import EVIDENCE_TIMELINE_ONLY_WORD_THRESHOLD, evidence_density
from .resume_timeline import apply_timeline, timeline_text
from .job_model import match_advertised_tags
from .delivery_checks import is_public_employer


RESUME_PLAN_SCHEMA_VERSION = "3.0"
SUPPORTED_RESUME_PLAN_SCHEMA_VERSIONS = frozenset({"1.0", "1.1", "2.0", RESUME_PLAN_SCHEMA_VERSION})

_ROLE_GENERIC_WORDS = {
    "ability", "background", "beneficial", "excellent", "experience", "preferred", "skills", "strong",
    "communication", "collaboration", "organisational", "organizational", "organisation", "organization",
    "time", "management", "multitask", "multitasking", "knowledge", "computer", "literacy",
}
_ROLE_STOP_WORDS = {"a", "an", "and", "be", "from", "has", "in", "of", "or", "the", "to", "with", "would"}
_NAMED_TOOLS = {"excel", "outlook", "word", "teams", "sap", "sharepoint", "procore", "aconex", "autodesk"}


def _scope_token(value: str) -> str:
    token = value.casefold()
    return "admin" if token in {"admin", "administration", "administrative"} else token


def _role_specific_atoms(job_model: dict[str, Any]) -> set[str]:
    text = " ".join([
        str(job_model.get("position_title") or ""),
        *(str(item.get("criteria_text") or "") for item in job_model.get("criteria") or []
          if not re.fullmatch(r"(?i)skills and credentials from the job description", str(item.get("criteria_text") or "").strip())),
    ])
    return {
        _scope_token(token) for token in re.findall(r"[a-z][a-z-]+", text.casefold())
        if len(token) > 3 and token not in _ROLE_GENERIC_WORDS | _ROLE_STOP_WORDS | _NAMED_TOOLS
    }


def _criterion_scope(criterion: dict[str, Any], role_atoms: set[str]) -> str:
    text = str(criterion.get("criteria_text") or "").casefold()
    if re.fullmatch(r"\s*skills and credentials from the job description\s*", text):
        return "placeholder"
    tokens = {_scope_token(token) for token in re.findall(r"[a-z][a-z-]+", text)}
    if tokens & role_atoms:
        return "role_specific"
    if tokens & _NAMED_TOOLS:
        return "named_tool"
    return "generic_transferable"


def _evidence_scope_tokens(item: dict[str, Any]) -> set[str]:
    text = " ".join(str(item.get(field) or "") for field in ("source_section", "source_text", "action", "task", "result", "detail"))
    return {_scope_token(token) for token in re.findall(r"[a-z][a-z-]+", text.casefold())}


def compare_resume_plans(previous: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]]:
    fields = ("curation_action", "relevance_tier", "display_mode", "max_bullets")
    before = {str(role.get("source_section")): role for role in previous.get("roles") or []}
    after = {str(role.get("source_section")): role for role in current.get("roles") or []}
    differences = []
    for section in sorted(before.keys() | after.keys()):
        old, new = before.get(section, {}), after.get(section, {})
        old_values = {field: old.get(field) for field in fields}
        new_values = {field: new.get(field) for field in fields}
        if old_values == new_values:
            continue
        expected = bool(new.get("timeline_only_due_to_generic_only"))
        presentation_unchanged = all(old_values[field] == new_values[field] for field in ("relevance_tier", "display_mode", "max_bullets"))
        differences.append({
            "source_section": section,
            "before": old_values,
            "after": new_values,
            "classification": "expected_change" if expected else "non_material_change" if presentation_unchanged else "review_required",
            "reason": "generic-only downgrade" if expected else "priority action changed; presentation unchanged" if presentation_unchanged else "resume plan changed",
        })
    return differences


def _normalise_identity_text(value: Any) -> str:
    value = str(value or "").casefold().replace("–", "-").replace("—", "-")
    value = re.sub(r"[#*_`~|•▪■]+", " ", value)
    return re.sub(r"[^\w]+", " ", value, flags=re.UNICODE).strip()


def _contains_identity(line: str, marker: str) -> bool:
    return bool(marker and f" {marker} " in f" {line} ")


def _thin_fact_tokens(value: str) -> set[str]:
    return {re.sub(r"(?:ing|ed|s)$", "", token) for token in re.findall(r"[a-z0-9]+", value.casefold())
            if token not in {"a", "an", "and", "the", "through", "to", "in", "with"}}


def _uses_thin_fact(value: str, signature: set[str]) -> bool:
    overlap = signature & _thin_fact_tokens(value)
    return len(overlap) >= 2 and len(overlap) / max(len(signature), 1) >= .6


def _role_identity_positions(lines: list[str], role: dict[str, Any]) -> list[int]:
    role_marker = _normalise_identity_text(role.get("role_marker"))
    employer_marker = _normalise_identity_text(role.get("employer_marker"))
    if not employer_marker:  # Backward compatibility for historical pre-4C.2 plans.
        return [index for index, line in enumerate(lines) if _contains_identity(line, role_marker)]
    positions = set()
    for index, line in enumerate(lines):
        if _contains_identity(line, role_marker) and _contains_identity(line, employer_marker):
            positions.add(index)
        if index + 1 < len(lines):
            next_line = lines[index + 1]
            if (
                (_contains_identity(line, role_marker) and _contains_identity(next_line, employer_marker))
                or (_contains_identity(line, employer_marker) and _contains_identity(next_line, role_marker))
            ):
                positions.add(index)
    return sorted(positions)


def validate_resume_content(content: str, plan: dict[str, Any], evidence_used: list[str]) -> dict[str, Any]:
    issues = []
    for section in plan.get("required_sections") or []:
        if not re.search(rf"(?im)^#+\s*{re.escape(str(section))}\s*$", content):
            issues.append({"code": "missing_required_section", "message": f"The CV is missing the {section} section."})
    word_count = len(re.findall(r"\b[\w'-]+\b", content, flags=re.UNICODE))
    if plan.get("maximum_words") and word_count > int(plan["maximum_words"]):
        maximum = int(plan["maximum_words"])
        employer = plan.get("maximum_words_source") == "employer_explicit"
        issues.append({
            "code": "resume_too_long",
            "message": (f"The CV exceeds the employer's explicit maximum of {maximum} words."
                        if employer else f"The CV exceeds the product-recommended limit of {maximum} words."),
            "recommended_action": f"Merge overlapping bullets or delete lower-priority detail until the CV is at or below {maximum} words. Do not add new content.",
            "severity": "major", "display_level": "error" if employer else "warning",
            "blocks_release": employer,
            "source_text": str(plan.get("maximum_words_source_text") or "") if employer else "",
        })
    used_ids = set(map(str, evidence_used))
    if used_ids - selected_resume_evidence_ids(plan):
        issues.append({"code": "unselected_evidence_used", "message": "The CV uses evidence outside the Resume Curation Plan."})
    summary_contract = plan.get("summary_contract") or {}
    summary_evidence_ids = {
        str(evidence_id)
        for anchor in summary_contract.get("anchors") or []
        for evidence_id in anchor.get("evidence_ids") or []
    } | set(map(str, (summary_contract.get("work_environment") or {}).get("evidence_ids") or []))
    omitted_used = sorted(
        evidence_id for evidence_id in used_ids
        if (plan.get("evidence_disposition") or {}).get(evidence_id, {}).get("status") == "omitted"
        and evidence_id not in summary_evidence_ids
    )
    if omitted_used:
        issues.append({
            "code": "omitted_evidence_used",
            "message": "The CV uses evidence that the Resume Plan explicitly omitted.",
            "recommended_action": "Review whether the omitted detail belongs in the CV.",
            "severity": "advisory", "display_level": "advisory", "blocks_release": False,
        })
    work_section = re.search(r"(?ims)^##\s*Work Experience\s*$\n(.*?)(?=^##\s|\Z)", content)
    role_content = work_section.group(1) if work_section else content
    total_bullets = len(re.findall(r"(?m)^\s*[-*+]\s+", role_content))
    total_limit = plan.get("work_experience_bullet_limit")
    if isinstance(total_limit, int) and total_bullets > total_limit:
        issues.append({
            "code": "work_experience_bullet_limit_exceeded",
            "message": f"The CV exceeds the Work Experience total of {total_limit} bullets.",
            "recommended_action": "Merge compatible planned bullet groups or delete lower-priority detail; do not add content.",
            "severity": "major", "display_level": "error", "blocks_release": True,
        })
    raw_nonempty_lines = [line for line in role_content.splitlines() if _normalise_identity_text(line)]
    normalised_lines = [_normalise_identity_text(line) for line in raw_nonempty_lines]
    all_roles = plan.get("roles") or []
    visible_roles = [role for role in all_roles if role.get("include_role_header")]
    candidates = {id(role): _role_identity_positions(normalised_lines, role) for role in all_roles}
    positions = {id(role): values[0] if len(values) == 1 else -1 for role in all_roles for values in [candidates[id(role)]]}
    for role in visible_roles:
        marker = str(role.get("role_marker") or "").strip()
        position = positions[id(role)] if marker else -1
        if len(candidates[id(role)]) > 1:
            issues.append({"code": "ambiguous_role_header", "message": f"The CV contains an ambiguous employment header for {marker}."})
        elif marker and position < 0:
            issues.append({"code": "missing_role_header", "message": f"The CV is missing the required role header: {role['role_marker']}."})
        period = _normalise_identity_text(role.get("display_period"))
        later_positions = [value for value in positions.values() if value > position]
        role_block = " ".join(normalised_lines[position:min(later_positions, default=len(normalised_lines))]) if position >= 0 else ""
        if period and not _contains_identity(role_block, period):
            issues.append({"code": "missing_role_period", "message": f"The CV is missing the authoritative employment period for {role.get('role_marker') or role.get('source_section')}."})
        cap = role.get("max_bullets")
        if position >= 0 and isinstance(cap, int):
            end = min(later_positions, default=len(raw_nonempty_lines))
            bullet_count = sum(bool(re.match(r"^\s*[-*+]\s+", line)) for line in raw_nonempty_lines[position:end])
            if bullet_count > cap:
                issues.append({
                    "code": "role_bullet_limit_exceeded",
                    "message": f"The CV exceeds the bullet limit for {marker}.",
                    "recommended_action": "Merge compatible bullets or delete lower-priority detail for this role; do not add content.",
                    "severity": "major", "display_level": "error", "blocks_release": True,
                })
    for role in all_roles:
        if not role.get("include_role_header") and candidates[id(role)]:
            issues.append({"code": "omitted_role_expanded", "message": f"The CV includes a role omitted by the Resume Plan: {role.get('role_marker') or role.get('source_section')}."})
    expected_timeline = timeline_text(plan)
    if expected_timeline and _normalise_identity_text(expected_timeline) not in _normalise_identity_text(content):
        issues.append({"code": "missing_timeline", "message": "The CV omits required timeline-only employment dates. Restore the Additional Experience lines from the plan."})
    present_positions = [positions[id(role)] for role in all_roles if positions[id(role)] >= 0]
    if len(present_positions) > 1 and present_positions != sorted(present_positions):
        issues.append({"code": "role_order_mismatch", "message": "The CV role headers do not follow reverse chronological Resume Plan order."})
    return {"valid": not any(issue.get("blocks_release", True) for issue in issues),
            "word_count": word_count, "issues": issues}


def deduplicate_resume_skills(content: str) -> str:
    covered = " ".join(
        match.group(1)
        for heading in ("Professional Summary", "Work Experience")
        for match in [re.search(rf"(?ims)^##\s*{heading}\s*$\n(.*?)(?=^##\s|\Z)", content)]
        if match
    )
    covered_tokens = set(re.findall(r"[a-z0-9]+", covered.casefold()))
    seen: set[str] = set()
    section = ""
    lines = []
    for line in content.splitlines():
        if line.startswith("## "):
            section = line[3:].strip().casefold()
        if section in {"key skills", "technical skills"} and line.strip().startswith("- "):
            items = (
                [item.strip() for item in re.split(r";(?=(?:[^()]|\([^()]*\))*$)", line.strip()[2:])]
                if section == "technical skills" else [line.strip()[2:]]
            )
            kept = []
            for item in items:
                key = re.sub(r"[^\w]+", " ", item.casefold()).strip()
                if key in seen or (section == "technical skills" and set(key.split()) <= covered_tokens):
                    continue
                seen.add(key)
                kept.append(item)
            if not kept:
                continue
            line = "- " + "; ".join(kept)
        lines.append(line)
    polished = "\n".join(lines)
    return re.sub(r"(?ims)^##\s*Technical Skills\s*$(?:\n\s*)?(?=^##\s|\Z)", "", polished).strip()


def repair_missing_timeline(content: str, plan: dict[str, Any]) -> str:
    expected = timeline_text(plan)
    if not expected:
        return re.sub(r"(?ims)^##\s*Additional Experience\s*$(?:\n\s*)?(?=^##\s|\Z)", "", content).strip()
    for entry in expected.splitlines():
        content = re.sub(
            rf"(?m)^[ \t]*[-*+][ \t]+{re.escape(entry)}[ \t]*$",
            entry,
            content,
        )
    content = re.sub(r"(?ims)^##\s*Additional Experience\s*$\n.*?(?=^##\s|\Z)", "", content).strip()
    work = re.search(r"(?im)^##\s*Work Experience\s*$", content)
    next_section = re.search(r"(?im)^##\s+", content[work.end():]) if work else None
    if work and next_section:
        insert_at = work.end() + next_section.start()
    elif work:
        insert_at = len(content)
    else:
        fallback = re.search(r"(?im)^##\s*(?:Education|Qualifications|Certifications|Training|Technical Skills|Additional Information)\b", content)
        insert_at = fallback.start() if fallback else len(content)
    return f"{content[:insert_at].rstrip()}\n\n## Additional Experience\n\n{expected}\n\n{content[insert_at:].lstrip()}".rstrip()


def repair_resume_role_blocks(content: str, plan: dict[str, Any], remove_omitted: bool = False) -> str:
    """Remove omitted roles and reorder complete role blocks without rewriting them."""
    lines = content.splitlines(keepends=True)
    nonempty_indexes = [index for index, line in enumerate(lines) if _normalise_identity_text(line)]
    normalised = [_normalise_identity_text(lines[index]) for index in nonempty_indexes]
    roles = plan.get("roles") or []
    positioned_roles = []
    for role in roles:
        found = _role_identity_positions(normalised, role)
        if len(found) > 1:
            return content
        if found:
            positioned_roles.append((role, nonempty_indexes[found[0]]))
    if not positioned_roles:
        return content
    positions = [position for _role, position in positioned_roles]
    ordered_starts = sorted(positions)
    section_end = next((index for index in range(ordered_starts[-1] + 1, len(lines))
                        if re.match(r"^##\s+", lines[index])), len(lines))
    blocks = {
        start: lines[start:ordered_starts[index + 1] if index + 1 < len(ordered_starts) else section_end]
        for index, start in enumerate(ordered_starts)
    }
    reordered = [line for role, start in positioned_roles
                 if role.get("include_role_header") or not remove_omitted
                 for line in blocks[start]]
    return "".join(lines[:ordered_starts[0]] + reordered + lines[section_end:])


def repair_thin_evidence_repetition(content: str, plan: dict[str, Any]) -> str:
    """Keep thin experience facts in Work Experience instead of padding other sections."""
    thin_ids = {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or []
                if item.get("evidence_thin") and item.get("evidence_id")}
    signatures = [_thin_fact_tokens(str(group.get("source_detail") or ""))
                  for group in plan.get("source_groups") or []
                  if thin_ids.intersection(map(str, group.get("evidence_ids") or []))]

    def clean(match: re.Match) -> str:
        heading, body = match.group(1), match.group(2)
        if heading.strip().casefold() == "work experience":
            return match.group(0)
        units = re.split(r"(?<=[.!?])\s+", body) if heading.strip().casefold() == "professional summary" else body.splitlines()
        kept = [unit for unit in units if not any(_uses_thin_fact(unit, signature) for signature in signatures)]
        separator = " " if heading.strip().casefold() == "professional summary" else "\n"
        return f"## {heading}\n{separator.join(kept).strip()}\n"

    return re.sub(r"(?ims)^##\s*([^\n]+)\s*$\n(.*?)(?=^##\s|\Z)", clean, content).rstrip()


_TERM_STOPWORDS = {"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "the", "to", "via", "with"}


def _term_roots(value: str) -> set[str]:
    roots = set()
    for word in re.findall(r"[a-z0-9]+", value.casefold()):
        if word in _TERM_STOPWORDS:
            continue
        if word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif word.endswith("s") and not word.endswith("ss") and len(word) > 3:
            word = word[:-1]
        roots.add(word if len(word) < 6 else word[:5])
    return roots


def _terms_supported_by_one_source(value: str, groups: list[dict[str, Any]]) -> bool:
    terms = _term_roots(value)
    return bool(terms) and any(terms <= _term_roots(str(group.get("source_detail") or "")) for group in groups)


KEY_SKILL_TRACEABILITY = "Every material term in a Key Skills label must be traceable to one selected evidence record."


def filter_unsupported_key_skill_labels(content: str, plan: dict[str, Any]) -> tuple[str, list[str]]:
    """Remove unsupported Key Skills labels when at least one supported label remains."""
    section = re.search(r"(?ims)(^##\s*Key Skills\s*$\n)(.*?)(?=^##\s|\Z)", content)
    if not section:
        return content, []
    selected_ids = {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or []}
    selected_groups = [
        group for group in plan.get("source_groups") or []
        if selected_ids.intersection(map(str, group.get("evidence_ids") or []))
    ]
    lines = section.group(2).splitlines(keepends=True)
    labels: list[tuple[int, str]] = []
    unsupported: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        label = re.sub(r"^\s*[-*•]\s*", "", line).strip()
        if not label:
            continue
        labels.append((index, label))
        if not _terms_supported_by_one_source(label, selected_groups):
            unsupported.append((index, label))
    if not unsupported or len(unsupported) == len(labels):
        return content, []
    removed_indexes = {index for index, _label in unsupported}
    filtered_body = "".join(line for index, line in enumerate(lines) if index not in removed_indexes)
    filtered = content[:section.start(2)] + filtered_body + content[section.end(2):]
    return filtered, [label for _index, label in unsupported]


_YEAR_CLAIM = r"(?i)\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\+?\s+years?\b[^.!?\n]{0,80}"


def _has_summary_claim(summary: str, claim: str) -> bool:
    return bool(claim and re.search(r"(?<!\w)" + re.escape(claim) + r"(?!\w)", re.sub(r"\s+", " ", summary), re.I))


def ensure_resume_summary_contract(content: str, plan: dict[str, Any]) -> str:
    contract = plan.get("summary_contract") or {}
    role = str(contract.get("target_role") or "").strip()
    if not role:
        return content
    claim = str(contract.get("allowed_experience_claim") or "").strip()
    section = re.search(r"(?ims)(^##\s*Professional Summary\s*$\n)(.*?)(?=^##\s|\Z)", content)
    if not section:
        return content
    first = re.split(r"(?<=[.!?])\s+|\n+", section[2].strip(), maxsplit=1)[0]
    # Leave a conflicting duration visible to factual review instead of adding another.
    needs_claim = claim and not _has_summary_claim(section[2], claim) and not re.search(_YEAR_CLAIM, section[2])
    if _normalise_identity_text(role) in _normalise_identity_text(first):
        if not needs_claim:
            return content
        end = section.start(2) + len(section[2].rstrip())
        return content[:end] + f"\nI bring {claim}." + content[end:]
    sentence = f"Targeting {role} roles" + (f" with {claim}." if needs_claim else ".")
    return content[:section.start(2)] + sentence + "\n" + content[section.start(2):]


def evaluate_resume_quality(content: str, plan: dict[str, Any]) -> dict[str, Any]:
    """Apply cheap, objective quality checks after factual review."""
    issues = []
    target_words = int(plan.get("target_words") or 0)
    word_count = len(re.findall(r"\b[\w'-]+\b", content, flags=re.UNICODE))
    for group in plan.get("source_groups") or []:
        detail = str(group.get("source_detail") or "").strip()
        # ponytail: recognise only wholly generic source statements deterministically;
        # the source-aware semantic reviewer handles other sparse paraphrases.
        if re.fullmatch(r"(?i)(?:(?:responsible for |provided |performed |handled )?(?:daily |routine |general )?(?:administrative (?:work|support|duties)|administration|office duties)|负责日常行政工作)[.!。\s]*", detail):
            issues.append({
                "type": "insufficient_source_detail", "severity": "major", "blocks_release": True,
                "description": f"{group['source_section']} contains only a generic duty, so the CV cannot show what you did.",
                "location": group["source_section"], "evidence": detail, "owner": "user_add_source_detail",
                "recommended_action": "Add the actual tasks, people, tools or scope for this role. Numbers are optional.",
            })
    thin_ids = {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or []
                if item.get("evidence_thin") and item.get("evidence_id")}
    sections = {match.group(1).strip(): match.group(2) for match in re.finditer(
        r"(?ims)^##\s*([^\n]+)\s*$\n(.*?)(?=^##\s|\Z)", content,
    )}
    summary = next((text for name, text in sections.items() if name.casefold() == "professional summary"), "").strip()
    summary_contract = plan.get("summary_contract") or {}
    target_role = str(summary_contract.get("target_role") or "").strip()
    allowed_claim = str(summary_contract.get("allowed_experience_claim") or "").strip()
    first_summary_sentence = next((value.strip() for value in re.split(r"(?<=[.!?])\s+", summary) if value.strip()), "")
    if summary and target_role and _normalise_identity_text(target_role) not in _normalise_identity_text(first_summary_sentence):
        issues.append({
            "type": "summary_target_role_missing", "severity": "major", "blocks_release": True,
            "description": "The Professional Summary omits the verified target role.",
            "location": "Professional Summary", "evidence": target_role,
            "recommended_action": "Name the verified target role without changing it.",
        })
    year_claims = re.findall(_YEAR_CLAIM, summary)
    if allowed_claim:
        environment = str((summary_contract.get("work_environment") or {}).get("text") or "").strip()
        if environment and re.search(
            rf"(?<!\w){re.escape(allowed_claim)} (?:across|in|within) {re.escape(environment)}(?![\w-])",
            re.sub(r"\s+", " ", summary), re.I,
        ):
            issues.append({
                "type": "summary_tenure_scope_expanded", "severity": "major", "blocks_release": True,
                "description": "The Summary attributes total employment tenure to a specific work environment.",
                "location": "Professional Summary", "location_kind": "section", "evidence": allowed_claim,
                "recommended_action": "State total tenure separately. Mention the environment only with the employer whose evidence supports it.",
            })
        if not _has_summary_claim(summary, allowed_claim):
            issues.append({
                "type": "summary_experience_claim_missing", "severity": "major", "blocks_release": True,
                "description": "The Professional Summary omits the permitted experience-duration wording.",
                "location": "Professional Summary", "evidence": allowed_claim,
                "recommended_action": "Use the aggregate allowed claim exactly once in the Summary.",
            })
        if not _has_summary_claim(summary, allowed_claim) and year_claims:
            issues.append({
                "type": "summary_experience_claim_changed", "severity": "major", "blocks_release": True,
                "description": "The Professional Summary changes the permitted experience-duration wording.",
                "location": "Professional Summary", "evidence": allowed_claim,
                "recommended_action": "Use the aggregate allowed claim exactly or omit the duration.",
            })
        for claim in year_claims:
            normalised = _normalise_identity_text(claim)
            if ("total employment experience" not in normalised
                    and "administration and project support experience" not in normalised):
                issues.append({
                    "type": "summary_tenure_attached_to_title", "severity": "major", "blocks_release": True,
                    "description": "The experience duration is attached to a specific title or unsupported scope.",
                    "location": "Professional Summary", "evidence": allowed_claim,
                    "recommended_action": "Describe duration only as total employment or administration and project support experience.",
                })
                break
    elif year_claims:
        issues.append({
            "type": "summary_experience_claim_changed", "severity": "major", "blocks_release": True,
            "description": "The Professional Summary states a duration when no aggregate duration is available.",
            "location": "Professional Summary", "evidence": "No aggregate claim",
            "recommended_action": "Remove the duration claim.",
        })
    summary_sentences = [value.strip() for value in re.split(r"(?<=[.!?])\s+", summary) if value.strip()]
    if len(re.findall(r"\b[\w'-]+\b", summary)) > 70:
        issues.append({"type": "summary_too_long", "severity": "advisory", "blocks_release": False,
                       "description": "The Professional Summary exceeds the 70-word product guideline.",
                       "location": "Professional Summary",
                       "recommended_action": "Shorten the Summary without adding new content."})
    work_bullets = re.findall(r"(?m)^\s*[-*+]\s+(.+)$", sections.get("Work Experience", ""))
    for sentence in summary_sentences:
        words = re.findall(r"[a-z0-9]+", sentence.casefold())
        grams = {tuple(words[i:i + 5]) for i in range(max(0, len(words) - 4))}
        repeated = False
        for bullet in work_bullets:
            bullet_words = re.findall(r"[a-z0-9]+", bullet.casefold())
            bullet_grams = {tuple(bullet_words[i:i + 5]) for i in range(max(0, len(bullet_words) - 4))}
            repeated |= bool(grams & bullet_grams)
        if repeated:
            issues.append({"type": "summary_bullet_repetition", "severity": "advisory", "blocks_release": False,
                           "description": "The Professional Summary closely repeats a Work Experience bullet.",
                           "location": "Professional Summary",
                           "recommended_action": "Summarise the supported theme instead of copying the bullet."})
            break
    if summary_sentences:
        employers = [_normalise_identity_text(role.get("employer_marker")) for role in plan.get("roles") or []]
        groups_by_employer = {
            _normalise_identity_text(role.get("employer_marker")): [
                group for group in plan.get("source_groups") or []
                if group.get("source_section") == role.get("source_section")
            ]
            for role in plan.get("roles") or [] if role.get("employer_marker")
        }
        for sentence in summary_sentences:
            clauses = re.split(r"(?i),\s*(?:and|alongside|while|whereas)\s+|;\s*", sentence)
            inherited_employer = ""
            attribution_error = False
            bad_clause = sentence
            for clause in clauses:
                normalised = _normalise_identity_text(clause)
                mentioned = list(dict.fromkeys(name for name in employers if name and _contains_identity(normalised, name)))
                if len(mentioned) > 1:
                    attribution_error, bad_clause = True, clause
                    break
                if mentioned:
                    inherited_employer = mentioned[0]
                elif inherited_employer and not _terms_supported_by_one_source(clause, groups_by_employer.get(inherited_employer, [])):
                    attribution_error, bad_clause = True, clause
                    break
            if attribution_error:
                issues.append({
                    "type": "unsupported_inference", "severity": "critical", "blocks_release": True,
                    "description": "One Professional Summary sentence attributes actions across multiple employers, making source ownership ambiguous.",
                    "location": sentence, "evidence": bad_clause, "owner": "system_rewrite",
                    "recommended_action": "Attach each action phrase to one named employer and keep inherited actions within that employer's selected evidence.",
                })

    key_skills = next((text for name, text in sections.items() if name.casefold() == "key skills"), "")
    selected_ids = {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or []}
    selected_groups = [group for group in plan.get("source_groups") or []
                       if selected_ids.intersection(map(str, group.get("evidence_ids") or []))]
    for line in key_skills.splitlines():
        label = re.sub(r"^\s*[-*•]\s*", "", line).strip()
        if label and not _terms_supported_by_one_source(label, selected_groups):
            issues.append({
                "type": "unsupported_claim", "severity": "critical", "blocks_release": True,
                "description": KEY_SKILL_TRACEABILITY,
                "location": label, "evidence": "No single selected source supports all label terms.", "owner": "system_rewrite",
                "recommended_action": "Remove the unsupported terms or use a shorter label whose wording is present in one selected source.",
            })
    for group in plan.get("source_groups") or []:
        if not thin_ids.intersection(map(str, group.get("evidence_ids") or [])):
            continue
        signature = _thin_fact_tokens(str(group.get("source_detail") or ""))
        used_in = [name for name, text in sections.items()
                   if _uses_thin_fact(text, signature)]
        if len(used_in) > 1:
            issues.append({
                "type": "thin_evidence_repeated", "severity": "advisory", "blocks_release": False,
                "description": f"Thin evidence from {group['source_section']} is repeated across {', '.join(used_in)}.",
                "location": ", ".join(used_in), "evidence": group.get("source_detail"), "owner": "system_rewrite",
                "recommended_action": "Keep this fact once under its Work Experience role; do not reuse it to fill Summary or skills sections.",
            })
    if target_words and word_count < target_words * .7 and not issues:
        issues.append({
            "type": "concise_but_relevant", "severity": "advisory", "blocks_release": False,
            "description": f"The CV contains {word_count} words. Length alone does not establish missing content.",
            "recommended_action": "Keep it concise if the source-aware review confirms relevant fact coverage.",
        })

    work_section = re.search(r"(?ims)^##\s*Work Experience\s*$\n(.*?)(?=^##\s|\Z)", content)
    entries = re.split(r"(?m)^###\s+", work_section.group(1) if work_section else "")[1:]
    generic_words = set("a an the and or for of to in with by i my provided supported assisted maintained coordinated collated liaised performed delivered managed administrative administration support daily routine general duties work activities services".split())
    def fact_tokens(text):
        return set(re.findall(r"[a-z0-9]+", text.casefold())) - generic_words
    repeated = []
    # ponytail: pairwise token similarity over resume-sized bullet sets; semantic
    # review remains responsible for paraphrases with little lexical overlap.
    for index, entry in enumerate(entries):
        for sentence in re.findall(r"(?m)^\s*[-*]\s+(.+)$", entry):
            signature = fact_tokens(sentence)
            peers = {index}
            if signature:
                for other_index, other in enumerate(entries):
                    if other_index == index:
                        continue
                    for other_sentence in re.findall(r"(?m)^\s*[-*]\s+(.+)$", other):
                        other_tokens = fact_tokens(other_sentence)
                        if len(signature & other_tokens) / max(len(signature | other_tokens), 1) >= .7:
                            peers.add(other_index)
            if len(peers) >= 3:
                repeated.append((sentence, peers))
    if repeated:
        sentence, peers = max(repeated, key=lambda value: len(value[1]))
        unused = []
        for group in plan.get("source_groups") or []:
            marker = _normalise_identity_text(_role_marker(group["source_section"]))
            entry = next((entries[i] for i in peers if _contains_identity(_normalise_identity_text(entries[i].splitlines()[0]), marker)), "")
            if entry and len(fact_tokens(group["source_detail"]) - fact_tokens(entry)) >= 3:
                unused.append(group)
        if len(unused) >= 3:
            issues.append({"type": "generation_under_utilized", "severity": "major", "blocks_release": True,
                           "description": "Three or more roles repeat a generic duty while their sources contain unused distinguishing details.",
                           "location": sentence, "evidence": "\n".join(g["source_section"] + ": " + g["source_detail"] for g in unused),
                           "owner": "system_rewrite", "recommended_action": "Restore each role's own actions, tools and scope; changing opening verbs alone is not a repair."})
    bullets = re.findall(r"(?im)^\s*[-*]\s+([A-Za-z][A-Za-z'-]*)\b", work_section.group(1) if work_section else "")
    if len(bullets) >= 3:
        counts = {verb.lower(): sum(item.lower() == verb.lower() for item in bullets) for verb in bullets}
        repeated_verb, repeated_count = max(counts.items(), key=lambda item: item[1])
        if repeated_count / len(bullets) > .5:
            issues.append({
                "type": "resume_repetitive_opening", "severity": "advisory", "blocks_release": False,
                "description": f"'{repeated_verb.title()}' opens {repeated_count} of {len(bullets)} work-experience bullets.",
            })
    return {"status": "fail" if any(item.get("blocks_release") for item in issues) else "pass", "word_count": word_count, "issues": issues}


def selected_resume_evidence_ids(plan: dict[str, Any]) -> set[str]:
    return {str(item.get("evidence_id")) for item in plan.get("selected_evidence") or [] if item.get("evidence_id")}


def resume_evidence_pack(ckb_json: str, plan_json: str) -> list[dict[str, Any]]:
    try:
        ckb = json.loads(ckb_json or "[]")
        plan = json.loads(plan_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return []
    by_id = {str(item.get("evidence_id")): item for item in ckb if isinstance(item, dict)}
    selected = selected_resume_evidence_ids(plan)
    role_ids = [str(evidence_id) for role in plan.get("roles") or [] for evidence_id in role.get("selected_evidence_ids") or []]
    ordered_ids = role_ids + [str(item.get("evidence_id")) for item in plan.get("selected_evidence") or [] if item.get("evidence_id") not in role_ids]
    return [by_id[evidence_id] for evidence_id in ordered_ids if evidence_id in selected and evidence_id in by_id]


def _is_current(item: dict[str, Any]) -> bool:
    period = item.get("time_period") or {}
    end = str(period.get("end") or "")
    return bool(re.search(r"(?i)\b(?:present|current|ongoing)\b", end))


def _date_value(value: Any) -> int:
    text = str(value or "").strip()
    match = re.search(r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)?\s*((?:19|20)\d{2})\b", text)
    if not match:
        return 0
    month_text = text[:match.start(1)].strip()[:3].title()
    try:
        month = datetime.strptime(month_text, "%b").month if month_text else 12
    except ValueError:
        month = 12
    return int(match.group(1)) * 12 + month


def _display_period(items: list[dict[str, Any]]) -> str:
    for item in items:
        period = item.get("time_period") or {}
        start, end = str(period.get("start") or "").strip(), str(period.get("end") or "").strip()
        if start and end:
            return f"{start} - {end}"
        if start:
            return start
    return ""


def _role_marker(section: str) -> str:
    parts = [part.strip() for part in section.split(">") if part.strip()]
    return parts[-1] if parts else ""


def _employer_marker(section: str) -> str:
    parts = [part.strip() for part in section.split(">") if part.strip()]
    return parts[-2] if len(parts) >= 3 else ""


def _has_bullet_content(item: dict[str, Any]) -> bool:
    return any(str(item.get(field) or "").strip() for field in ("action", "responsibility", "task", "result", "detail"))


def _has_non_date_quantity(text: str) -> bool:
    value = re.sub(r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4}\b", " ", text)
    value = re.sub(r"\b(?:19|20)\d{2}\b", " ", value)
    value = re.sub(r"\b\d{1,2}[:.]\d{2}\s*(?:am|pm)?\b", " ", value, flags=re.I)
    return bool(re.search(r"\b\d+(?:[.,]\d+)?%?\b", value))


def _distinctive_fact_score(item: dict[str, Any]) -> tuple[int, int, int]:
    text = " ".join(str(item.get(field) or "") for field in ("source_text", "action", "result", "detail"))
    return (
        int(_has_non_date_quantity(text)),
        int(bool(item.get("tools") or item.get("systems"))),
        len(set(re.findall(r"[a-z0-9]+", text.casefold()))),
    )


def _compatibility_key(item: dict[str, Any]) -> tuple[str, frozenset[str]]:
    text = str(item.get("action") or item.get("task") or item.get("source_text") or "")
    words = [word for word in re.findall(r"[a-z]+", text.casefold()) if word not in _TERM_STOPWORDS]
    if not words:
        return "", frozenset()
    action = re.sub(r"(?:ing|ed|s)$", "", words[0])
    objects = frozenset(re.sub(r"(?:ing|ed|s)$", "", word) for word in words[1:] if len(word) >= 3)
    return action, objects


def _compatible_for_compression(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_action, left_objects = _compatibility_key(left)
    right_action, right_objects = _compatibility_key(right)
    return bool(left_action and left_action == right_action and left_objects & right_objects)


def _apply_bullet_budget(
    roles: list[dict[str, Any]],
    evidence_by_id: dict[str, dict[str, Any]],
    support: dict[str, list[tuple[str, str, str]]],
    work_budget: int,
) -> tuple[int, list[dict[str, Any]], dict[str, dict[str, str]]]:
    visible = [role for role in roles if role.get("include_role_header")]
    capacity = max(0, min(20 if work_budget == 430 else 22, (work_budget - 8 * len(visible)) // 18))
    role_by_id = {
        str(evidence_id): role
        for role in visible
        for evidence_id in role.get("selected_evidence_ids") or []
    }

    def rank(evidence_id: str) -> tuple:
        links = support.get(evidence_id, [])
        direct_essential = sum(importance == "essential" and framing == "direct" for _, importance, framing in links)
        direct = sum(framing == "direct" for _, _, framing in links)
        adjacent = sum(framing == "adjacent" for _, _, framing in links)
        role = role_by_id[evidence_id]
        return (
            bool(direct_essential), direct_essential, len({criterion for criterion, _, _ in links}),
            bool(direct), direct, bool(adjacent), _distinctive_fact_score(evidence_by_id[evidence_id]),
            _date_value(role.get("display_period")), -role.get("source_order", 0),
        )

    eligible = [evidence_id for evidence_id in role_by_id if _has_bullet_content(evidence_by_id[evidence_id])]
    chosen: list[str] = []
    recent_roles = []
    if visible:
        recent_roles.append(max(visible, key=lambda role: (_date_value(role.get("display_period")), -role.get("source_order", 0))))
    public_roles = [role for role in visible if any(
        is_public_employer(evidence_by_id[evidence_id])
        for evidence_id in role.get("selected_evidence_ids") or [] if evidence_id in evidence_by_id
    )]
    if public_roles:
        public_role = max(public_roles, key=lambda role: (_date_value(role.get("display_period")), -role.get("source_order", 0)))
        if public_role not in recent_roles:
            recent_roles.append(public_role)
    for role in recent_roles:
        options = sorted((evidence_id for evidence_id in eligible if role_by_id[evidence_id] is role), key=rank, reverse=True)
        chosen.extend(options[:min(3, len(options), max(0, capacity - len(chosen)))])
    for role in visible:
        options = [evidence_id for evidence_id in eligible if role_by_id[evidence_id] is role and evidence_id not in chosen]
        if options and len(chosen) < capacity:
            chosen.append(max(options, key=rank))
    for evidence_id in sorted((value for value in eligible if value not in chosen), key=rank, reverse=True):
        if len(chosen) >= capacity:
            break
        role = role_by_id[evidence_id]
        if sum(role_by_id[value] is role for value in chosen) < 6:
            chosen.append(evidence_id)
    groups = [{"source_section": role_by_id[evidence_id]["source_section"], "evidence_ids": [evidence_id]}
              for evidence_id in chosen]
    disposition = {evidence_id: {"status": "retained", "reason_code": "within_role_budget"} for evidence_id in chosen}
    for evidence_id in sorted(set(eligible) - set(chosen), key=rank, reverse=True):
        compatible = next((group for group in groups
                           if len(group["evidence_ids"]) < 2
                           and group["source_section"] == role_by_id[evidence_id]["source_section"]
                           and _compatible_for_compression(
                               evidence_by_id[evidence_id], evidence_by_id[group["evidence_ids"][0]],
                           )), None)
        if compatible:
            compatible["evidence_ids"].append(evidence_id)
            disposition[evidence_id] = {"status": "compressed", "reason_code": "compatible_same_role_fact"}
        else:
            disposition[evidence_id] = {"status": "omitted", "reason_code": "work_experience_capacity"}
    for evidence_id in set(role_by_id) - set(eligible):
        disposition[evidence_id] = {"status": "omitted", "reason_code": "no_bullet_content"}
    for role in roles:
        role["max_bullets"] = sum(group["source_section"] == role["source_section"] for group in groups) if role.get("include_role_header") else 0
    return capacity, groups, disposition


def build_resume_curation_plan(
    job_model: dict[str, Any],
    matches: dict[str, Any],
    ckb: list[dict[str, Any]],
    target_words: int = 650,
    max_evidence: int | None = None,
    application_decision: dict[str, Any] | None = None,
    outcome_learning: dict[str, Any] | None = None,
    aggregate_experience: dict[str, Any] | None = None,
    generation_date=None,
    maximum_words: int = 750,
    maximum_words_source: str = "product_default",
    maximum_words_source_text: str = "",
) -> dict[str, Any]:
    evidence_by_id = {str(item.get("evidence_id")): item for item in ckb if item.get("evidence_id")}
    max_evidence = len(evidence_by_id) if max_evidence is None else max_evidence
    source_order = {evidence_id: index for index, evidence_id in enumerate(evidence_by_id)}
    criteria = {str(item.get("criteria_id")): item for item in job_model.get("criteria") or []}
    scoped_curation = bool(str(job_model.get("position_title") or "").strip() and criteria)
    role_atoms = _role_specific_atoms(job_model) if scoped_curation else set()
    criterion_scopes = {criterion_id: _criterion_scope(item, role_atoms) for criterion_id, item in criteria.items()}
    match_by_criterion = {str(item.get("criteria_id")): item for item in matches.get("matches") or []}
    decisions = {str(item.get("criteria_id")): item for item in (application_decision or {}).get("requirements") or []}
    historical_preference = {
        str(item.get("evidence_id")): 1
        for item in (outcome_learning or {}).get("evidence_signals") or []
        if item.get("signal") == "positive" and item.get("effect") == "tie_break_only" and item.get("identity_match") is True
    } if (outcome_learning or {}).get("status") == "available" else {}
    support: dict[str, list[tuple[str, str, str]]] = defaultdict(list)

    for match in matches.get("matches") or []:
        criterion_id = str(match.get("criteria_id"))
        decision = decisions.get(criterion_id, {})
        classification = decision.get("evidence_classification")
        if classification in {"confirmed_gap", "unverified_possible"}:
            continue
        framing = {"verified_match": "direct", "adjacent_match": "adjacent"}.get(classification)
        framing = framing or ("direct" if match.get("match_type") == "direct" else "adjacent" if match.get("match_type") == "inferred" else None)
        if not framing:
            continue
        importance = str(decision.get("importance") or criteria.get(criterion_id, {}).get("criteria_type") or "unknown")
        for evidence_id in map(str, match.get("matched_evidence") or []):
            if evidence_id in evidence_by_id:
                support[evidence_id].append((criterion_id, importance, framing))

    def priority(item: dict[str, Any]) -> tuple:
        evidence_id = str(item.get("evidence_id"))
        links = support[evidence_id]
        direct_essential = {criterion_id for criterion_id, importance, framing in links if importance == "essential" and framing == "direct"}
        direct_desirable = {criterion_id for criterion_id, importance, framing in links if importance == "desirable" and framing == "direct"}
        adjacent_essential = {criterion_id for criterion_id, importance, framing in links if importance == "essential" and framing == "adjacent"}
        return (
            bool(direct_essential), len(direct_essential), bool(direct_desirable), bool(adjacent_essential),
            bool(str(item.get("result") or "").strip()), {"high": 2, "medium": 1}.get(str(item.get("evidence_quality")), 0),
            _is_current(item), historical_preference.get(evidence_id, 0), -source_order[evidence_id],
        )

    relevant = [item for item in evidence_by_id.values() if support[str(item.get("evidence_id"))]]
    fallback_credentials = [item for item in evidence_by_id.values() if not support[str(item.get("evidence_id"))] and item.get("evidence_type") in {"education", "qualification", "award", "skill"}]
    selected_ids: list[str] = []
    seen_content: set[str] = set()

    def select(item: dict[str, Any]) -> bool:
        evidence_id = str(item.get("evidence_id"))
        content_key = re.sub(r"\s+", " ", str(item.get("source_text") or "").strip().lower())
        if evidence_id in selected_ids or (content_key and content_key in seen_content):
            return False
        selected_ids.append(evidence_id)
        if content_key:
            seen_content.add(content_key)
        return True

    # Cover each verified essential requirement before adding depth to one requirement.
    for criterion_id in criteria:
        if len(selected_ids) >= max_evidence:
            break
        options = [item for item in relevant if any(link == (criterion_id, "essential", "direct") for link in support[str(item.get("evidence_id"))])]
        if any(any(link == (criterion_id, "essential", "direct") for link in support[evidence_id]) for evidence_id in selected_ids):
            continue
        for item in sorted(options, key=priority, reverse=True):
            if select(item):
                break

    for item in sorted(relevant, key=priority, reverse=True):
        if len(selected_ids) >= max_evidence:
            break
        select(item)

    for item in fallback_credentials:
        if len(selected_ids) >= max_evidence:
            break
        select(item)

    selected_set = set(selected_ids)
    role_supported_requirements: dict[str, set[str]] = defaultdict(set)
    role_has_essential: dict[str, bool] = defaultdict(bool)
    for evidence_id, item in evidence_by_id.items():
        section = str(item.get("source_section") or "Master Resume")
        for criterion_id, importance, framing in support[evidence_id]:
            role_supported_requirements[section].add(criterion_id)
            if framing == "direct":
                role_has_essential[section] |= importance == "essential"
    strength_promoted_sections = {
        section for section, _requirements in sorted(
            (
                (section, requirements) for section, requirements in role_supported_requirements.items()
                if len(requirements) >= 3 and not role_has_essential[section]
            ),
            key=lambda item: (-len(item[1]), item[0]),
        )[:2]
    }
    selected = []
    for evidence_id, item in evidence_by_id.items():
        if evidence_id not in selected_set:
            continue
        links = support[evidence_id]
        framing = "direct" if any(link[2] == "direct" for link in links) else "adjacent" if links else "continuity_only"
        selected.append({
            "evidence_id": evidence_id,
            "evidence_type": str(item.get("evidence_type") or "experience"),
            "source_section": str(item.get("source_section") or "Master Resume"),
            "supports_requirements": sorted({link[0] for link in links}),
            "curation_action": "feature" if (
                any(link[1] == "essential" and link[2] == "direct" for link in links)
                or str(item.get("source_section") or "Master Resume") in strength_promoted_sections
            ) else "include_concisely",
            "evidence_framing": framing,
            "fact_policy": "preserve_source_facts_only",
            **(evidence_density(item) if item.get("evidence_type") == "experience" else {}),
        })

    role_groups: dict[str, list[dict[str, Any]]] = {}
    for item in evidence_by_id.values():
        if item.get("evidence_type") == "experience":
            role_groups.setdefault(str(item.get("source_section") or "Master Resume"), []).append(item)
    roles = []
    for source_order, (section, items) in enumerate(role_groups.items()):
        role_selected = [str(item.get("evidence_id")) for item in items if str(item.get("evidence_id")) in selected_set]
        links = [link for item in items for link in support[str(item.get("evidence_id"))] if str(item.get("evidence_id")) in selected_set]
        is_current = any(_is_current(item) for item in items)
        direct_essential = any(importance == "essential" and framing == "direct" for _, importance, framing in links)
        role_specific = scoped_curation and bool(role_atoms & set().union(*(_evidence_scope_tokens(item) for item in items)))
        generic_quotes = {
            str((match_by_criterion.get(criterion_id, {}).get("support_quotes") or {}).get(evidence_id) or "").strip()
            for evidence_id in role_selected
            for criterion_id, _importance, link_framing in support[evidence_id]
            if criterion_scopes.get(criterion_id) == "generic_transferable"
            and link_framing == "direct"
            and match_by_criterion.get(criterion_id, {}).get("coverage") == "strong"
        } - {""}
        generic_criteria = {
            criterion_id
            for evidence_id in role_selected
            for criterion_id, _importance, link_framing in support[evidence_id]
            if criterion_scopes.get(criterion_id) == "generic_transferable"
            and link_framing == "direct"
            and match_by_criterion.get(criterion_id, {}).get("coverage") == "strong"
        }
        generic_condensed = (
            scoped_curation and not role_specific and len(generic_criteria) >= 2 and len(generic_quotes) >= 2
            and all(not evidence_density(item)["evidence_thin"] and evidence_density(item)["source_detail_words"] >= 20 for item in items)
        )
        generic_timeline_only = scoped_curation and bool(links) and not role_specific and not generic_condensed
        if generic_condensed:
            action, cap = "keep", 1
        elif generic_timeline_only:
            action, cap = "omit", 0
        elif direct_essential or section in strength_promoted_sections:
            action, cap = "promote", 4
        elif links:
            action, cap = "keep", 2
        elif is_current:
            action, cap = "compress", 1
        else:
            action, cap = "omit", 0
        framing = (
            "direct" if scoped_curation and role_specific and links else
            "adjacent" if generic_condensed else
            None if generic_timeline_only else
            "direct" if any(link[2] == "direct" for link in links) else "adjacent" if links else "continuity_only" if is_current else None
        )
        roles.append({
            "source_section": section,
            "chronology_order": source_order,
            "source_order": source_order,
            "display_period": _display_period(items),
            "date_status": "verified" if _display_period(items) else "uncertain" if any(item.get("time_period_status") == "uncertain" for item in items) else "not_provided",
            "employer_marker": _employer_marker(section),
            "role_marker": _role_marker(section),
            "is_current": is_current,
            "curation_action": action,
            "include_role_header": action != "omit",
            "selected_evidence_ids": role_selected,
            "max_bullets": 1 if generic_condensed else None if role_selected else 0,
            "supports_requirements": sorted({link[0] for link in links}),
            "evidence_framing": framing,
            "timeline_only_due_to_thin_evidence": (
                len(role_selected) == 1
                and evidence_density(evidence_by_id[role_selected[0]])["source_detail_words"]
                    < EVIDENCE_TIMELINE_ONLY_WORD_THRESHOLD
            ),
            "timeline_only_due_to_generic_only": generic_timeline_only,
            "rationale": {
                "promote": (
                    "Verified direct support for an essential requirement."
                    if direct_essential else
                    "Grounded direct or transferable support across at least three job requirements."
                ),
                "keep": "Grounded relevant or transferable evidence.",
                "compress": "Retained for explicit current-role continuity only.",
                "omit": "No selected job-relevant evidence or continuity need.",
            }[action],
        })
    roles.sort(key=lambda role: (
        not role["is_current"],
        -max((_date_value((item.get("time_period") or {}).get("end"))
              or _date_value((item.get("time_period") or {}).get("start"))
              for item in role_groups[role["source_section"]]), default=0),
        -max((_date_value((item.get("time_period") or {}).get("start")) for item in role_groups[role["source_section"]]), default=0),
        role["source_order"],
    ))
    for chronology_order, role in enumerate(roles):
        role["chronology_order"] = chronology_order

    timeline = apply_timeline(roles, role_groups, generation_date)
    ineligible = {section for section in role_groups if next(role for role in roles if role["source_section"] == section)["display_mode"] in {"timeline_only", "hidden"}}
    timeline_sections = {
        role["source_section"] for role in roles if role["display_mode"] == "timeline_only"
    }
    timeline_evidence_ids = {
        str(item["evidence_id"])
        for section in timeline_sections
        for item in role_groups[section]
    }
    effective_target_words = min(target_words, maximum_words)
    work_experience_budget = max(effective_target_words - 220, 250)
    work_experience_bullet_limit, bullet_groups, evidence_disposition = _apply_bullet_budget(
        roles, evidence_by_id, support, work_experience_budget,
    )
    selected = [item for item in selected if item["source_section"] not in ineligible]
    selected_set = {item["evidence_id"] for item in selected}
    source_groups = {}
    for item in ckb:
        if item.get("evidence_type") != "experience" or str(item.get("evidence_id")) not in selected_set:
            continue
        key = item.get("source_group_id") or (str(item.get("source_section")), json.dumps(item.get("time_period") or {}, sort_keys=True))
        group = source_groups.setdefault(key, {"source_section": item.get("source_section"), "parts": [], "evidence_ids": []})
        group["parts"].append(evidence_density(item)["source_detail"])
        group["evidence_ids"].append(item["evidence_id"])
    for group in source_groups.values():
        group["source_detail"] = "\n".join(dict.fromkeys(group.pop("parts")))
    identity = job_model.get("job_identity") or {}
    target_role = str(identity.get("role_title") or "").strip()
    summary_contract: dict[str, Any] = {"anchors": []}
    if target_role:
        summary_contract["target_role"] = target_role
    allowed_claim = str((aggregate_experience or {}).get("allowed_claim") or "").strip()
    if allowed_claim and re.fullmatch(r"\d+\+? years of (?:total employment|administration and project support) experience", allowed_claim, re.I):
        summary_contract["allowed_experience_claim"] = allowed_claim
    else:
        summary_contract["tenure_omitted_reason"] = "aggregate_claim_unavailable" if not allowed_claim else "aggregate_claim_format_not_allowed"
    selected_sources = {str(item["evidence_id"]): evidence_by_id[str(item["evidence_id"])] for item in selected}
    environment_ids = [evidence_id for evidence_id, item in selected_sources.items()
                       if is_public_employer(item)]
    if environment_ids:
        summary_contract["work_environment"] = {"text": "public-sector administration", "evidence_ids": environment_ids[:2]}
    for match in matches.get("matches") or []:
        evidence_ids = [str(value) for value in match.get("matched_evidence") or [] if str(value) in selected_sources]
        if not evidence_ids or str(match.get("match_type")) != "direct":
            continue
        criterion = criteria.get(str(match.get("criteria_id")), {})
        requirement_terms = _term_roots(str(criterion.get("criteria_text") or ""))
        source_terms = set().union(*(_term_roots(str(selected_sources[value].get("source_text") or "")) for value in evidence_ids))
        supported_terms = sorted(requirement_terms & source_terms)
        if supported_terms:
            summary_contract["anchors"].append({
                "criterion_id": str(match.get("criteria_id")), "evidence_ids": evidence_ids,
                "supported_terms": supported_terms[:5],
            })
        if len(summary_contract["anchors"]) == 3:
            break
    return {
        "schema_version": RESUME_PLAN_SCHEMA_VERSION,
        "timeline": timeline,
        "timeline_evidence_ids": sorted(timeline_evidence_ids),
        "target_words": target_words,
        "maximum_words": maximum_words,
        "maximum_words_source": maximum_words_source,
        "maximum_words_source_text": maximum_words_source_text,
        "target_pages": 2,
        "maximum_pages": None,
        "required_sections": ["Professional Summary", "Key Skills", "Work Experience"],
        "roles": roles,
        "work_experience_bullet_limit": work_experience_bullet_limit,
        "bullet_groups": bullet_groups,
        "evidence_disposition": evidence_disposition,
        "summary_contract": summary_contract,
        "selected_evidence": selected,
        "source_groups": list(source_groups.values()),
        "requirement_matches": [
            {
                "criteria_id": str(match.get("criteria_id")),
                "match_type": str(match.get("match_type") or ""),
                "coverage": str(match.get("coverage") or ""),
                "evidence_ids": [
                    str(evidence_id) for evidence_id in match.get("matched_evidence") or []
                    if str(evidence_id) in evidence_by_id
                ],
            }
            for match in matches.get("matches") or []
            if str(match.get("criteria_id")) in criteria
        ],
        "advertised_skill_tags": match_advertised_tags(job_model, matches, ckb),
        "omitted_evidence_ids": sorted(set(evidence_by_id) - selected_set - timeline_evidence_ids),
        "omission_reasons": {evidence_id: (
            "duplicate" if re.sub(r"\s+", " ", str(item.get("source_text") or "").strip().lower()) in seen_content
            else "explicit_evidence_budget" if support[evidence_id] else "low_relevance"
        ) for evidence_id, item in evidence_by_id.items()
            if evidence_id not in selected_set and evidence_id not in timeline_evidence_ids},
        "section_budget": {"professional_summary": 80, "key_skills": 90, "work_experience": work_experience_budget, "education_qualifications_references": 50},
        "rules": [
            "Every visible role must obey its integer max_bullets ceiling; bullet_groups are the only facts authorised for compression into one bullet.",
            "Preserve the reverse chronological order in plan.roles; relevance controls only content budget.",
            "Evidence disposition records every planned compression or omission; never restore omitted facts merely to fill space.",
            "Word and page targets are guidance; employer limits take priority. Preserve distinctive relevant facts before compressing generic duties.",
            "Adjacent and continuity-only evidence must not be presented as direct JD capability evidence.",
            "promote, keep and compress roles must retain their role header; omit roles may be absent.",
            "Do not create achievements, metrics, titles, employers or dates.",
        ],
    }
