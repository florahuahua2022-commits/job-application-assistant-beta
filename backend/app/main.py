from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
import re
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED, ZipFile
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, update
from sqlmodel import Session, delete, select
from .ai import AIServiceError, EVIDENCE_MATCH_PROMPT_VERSION, EvidenceMatchCompletenessError, EvidenceMatchDiagnosticError, build_evidence_pack, configured_evidence_match_contract, evidence_error_detail, evidence_match_max_tokens, evidence_match_run_telemetry, generate_draft, generate_selection_criteria_bundle, match_evidence_batch, provider_response_telemetry, reconcile_resume_structure_findings, repair_cover_letter, repair_selection_criteria_bundle, repair_tailored_resume, reset_evidence_match_run_telemetry, review_application_pack, review_cover_letter, review_selection_criteria_batch, review_tailored_resume, safe_evidence_log
from .application_requirements import apply_document_defaults, confirm_application_requirements, correct_application_requirements, load_application_requirements, material_requirements_unknown, parse_application_requirements, requirements_source_changed, validate_application_requirements
from .application_decision import build_application_decision, decision_inputs, decision_is_current, validate_application_decision
from .ats_verification import verify_resume_artifact, verify_document_export
from .applicant_profile import applicant_profile_prompt, confirmed_availability_wording, availability_issues, polish_availability
from .delivery_checks import delivery_issues, aggregate_experience, profile_missing_fields, apply_delivery_review
from .diagnosis_lock import DiagnosisAlreadyRunning, diagnosis_lock
from .generation_trace import build_generation_trace, build_trace_bundle
from .auth import get_current_user, require_admin_user
from .backup import create_backup, list_backups, read_backup, restore_backup
from .ckb import build_career_knowledge_base, career_knowledge_base_is_current, split_time_period, validate_career_knowledge_base
from .config import settings
from .cover_letter_plan import build_cover_letter_plan, ensure_cover_letter_opening, permitted_cover_letter_evidence_ids
from .evidence_allocation import apply_selection_allocation, build_evidence_allocation
from .evidence_matcher import match_cache_is_current, normalise_match_result
from .database import create_db_and_tables, get_session
from .exporter import create_docx, create_pdf, safe_filename, export_theme
from .feature_flags import GENERATION_FEATURES, generation_feature_status
from .ingest import MAX_UPLOAD_BYTES, expand_abbreviated_company, experience_candidate_id, extract_resume_experiences, extract_resume_text, find_uncovered_experience_candidates, import_job_url, mark_resume_experience_risks, normalise_resume_experiences, parse_job_ad_text, reconcile_experience_exclusions
from .job_model import build_job_model, validate_job_model
from .job_sources import build_job_sources
from .models import AccountDeletionRequest, ApplicantProfile, ApplicantProfilePayload, ApplicantProfileResponse, ApplicationDecisionConfirmation, ApplicationRequirementsResponse, ApplicationRequirementsUpdate, AtsCheckRequest, CreditLedger, ExperienceExclusionUpdate, GeneratedDocument, GeneratedDocumentUpdate, GenerationUsage, GenerateRequest, JobAdParseRequest, JobAdParseResponse, JobApplication, JobApplicationArchiveUpdate, JobApplicationCreate, JobApplicationPermanentDelete, JobApplicationStatusUpdate, JobApplicationSubmissionUpdate, JobApplicationUpdate, JobSource, JobUrlImportRequest, JobUrlImportResponse, OutcomeEventCreate, OutcomeEventUpdate, OutcomeLearningExclusion, PackCreditAccount, PackCreditLedger, QualityCheckIssue, QualityCheckResponse, Referee, Referral, RestoreBackupRequest, Resume, ResumeContentCheckItem, ResumeContentCheckResponse, ResumeCreate, ResumeUpdate, SelectionCriteriaConfirmationRequest, as_utc, utc_now
from .pack_credits import ManualTopupRequest, ManualTopupResponse, PackCreditAccessResponse, complete_pack_credits, expire_pack_reservations, grant_manual_topup, pack_credit_balance, release_pack_credits, reserve_pack_credits
from .outcome_learning import build_outcome_signals, build_submission_snapshot, load_outcome, outcome_event, set_events, validate_outcome
from .quality import find_writing_quality_issues, repair_sentence_spacing
from .reviewer_core import normalise_saved_review
from .resume_plan import KEY_SKILL_TRACEABILITY, SUPPORTED_RESUME_PLAN_SCHEMA_VERSIONS
from copy import copy
from .pack_quality import build_pack_review_payload, document_evidence_issues, persist_selection_contract, required_generated_documents, selection_criteria_context_required, standalone_selection_criteria_required
from .resume_plan import build_resume_curation_plan, deduplicate_resume_skills, ensure_resume_summary_contract, evaluate_resume_quality, filter_unsupported_key_skill_labels, repair_missing_timeline, selected_resume_evidence_ids, validate_resume_content
from .release_state import ats_is_current, details_fingerprint, document_is_current, fingerprint, generation_inputs_fingerprint, load_release_state, pack_fingerprint, pack_review_is_current
from .selection_logic import actual_word_count, build_selection_plan, criteria_requiring_confirmation
from .source_acquisition import acquire_sources, process_uploaded_document
from .source_aware_parsing import build_source_aware_models
from .models import ApplicationResumeUpdate

app = FastAPI(title="Job Application Assistant API", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=[settings.frontend_origin], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
operations = logging.getLogger("job_assistant.operations")


@app.middleware("http")
async def operation_log(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or str(uuid4())
    started = perf_counter()
    token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    user_ref = sha256(token.encode()).hexdigest()[:12] if token else None
    status, category = 500, "internal_error"
    try:
        response = await call_next(request)
        status = response.status_code
        category = "success" if status < 400 else "session_expired" if status == 401 else "quota_reached" if status == 429 else "provider_unavailable" if status in {502, 503} else "validation_failed" if status < 500 else "internal_error"
        response.headers["x-request-id"] = request_id
        return response
    finally:
        match = re.search(r"/(applications|documents)/(\d+)", request.url.path)
        operations.info(json.dumps({
            "request_id": request_id, "operation": f"{request.method} {request.url.path}",
            "user_ref": user_ref, "resource_type": match.group(1) if match else None,
            "resource_id": int(match.group(2)) if match else None,
            "provider": settings.ai_provider if request.url.path in {"/generate"} or request.url.path.endswith("/pack-review") else None,
            "model": settings.deepseek_model if settings.ai_provider == "deepseek" else settings.openai_model if request.url.path == "/generate" else None,
            "duration_ms": round((perf_counter() - started) * 1000), "status": status,
            "success": status < 400, "error_category": None if status < 400 else category,
        }, separators=(",", ":")))


@app.on_event("startup")
def on_startup() -> None:
    create_db_and_tables()


@app.get("/health")
def health():
    provider = settings.ai_provider.strip().lower()
    provider_configured = {
        "openai": bool(settings.openai_api_key),
        "deepseek": bool(settings.deepseek_api_key),
    }.get(provider, False)
    return {
        "status": "ok",
        "deployment_mode": settings.deployment_mode,
        "ai_provider": provider,
        "ai_configured": provider_configured,
        "deepseek_fallback_ready": bool(
            provider == "openai"
            and settings.ai_fallback_to_deepseek
            and settings.deepseek_api_key
        ),
        "generation_features": {
            document_type: bool(getattr(settings, setting))
            for document_type, setting in GENERATION_FEATURES.items()
        },
    }


def select_for_user(model, user_id: UUID | None):
    statement = select(model)
    return statement.where(model.user_id == user_id) if user_id is not None else statement


def latest_application_documents(session: Session, application_id: int, user_id: UUID | None) -> dict[str, GeneratedDocument]:
    ranked = select(
        GeneratedDocument.id,
        func.row_number().over(
            partition_by=GeneratedDocument.document_type,
            order_by=(GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc()),
        ).label("rank"),
    ).where(GeneratedDocument.application_id == application_id)
    if user_id is not None:
        ranked = ranked.where(GeneratedDocument.user_id == user_id)
    ranked = ranked.subquery()
    documents = session.exec(
        select(GeneratedDocument).join(ranked, GeneratedDocument.id == ranked.c.id).where(ranked.c.rank == 1)
    ).all()
    return {document.document_type: document for document in documents}


def resume_snapshot(resume: Resume, ckb_json: str | None = None) -> dict:
    return {
        "resume_id": resume.id, "title": resume.title, "source_text": resume.source_text,
        "experiences_json": resume.experiences_json, "ckb_json": ckb_json if ckb_json is not None else resume.ckb_json,
        "experience_exclusions_json": resume.experience_exclusions_json,
    }


def apply_resume_snapshot(application: JobApplication, resume: Resume, ckb_json: str | None = None) -> None:
    snapshot = resume_snapshot(resume, ckb_json)
    snapshot.update(material_version=str(uuid4()), updated_at=utc_now().isoformat())
    application.resume_snapshot_json = json.dumps(snapshot, ensure_ascii=False)
    application.evidence_matches_json = "{}"
    application.application_decision_json = "{}"
    application.selection_plan_json = "{}"
    application.selection_confirmations_json = "[]"
    require_current_generation_contract(application)
    application.updated_at = utc_now()
    if application.status == "ready_to_apply":
        application.status = "draft"


def exclusion_anchor_ids(value: str | None) -> set[str]:
    try:
        exclusions = json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return set()
    return {
        experience_candidate_id(item.get("organization"), item.get("role_title"), item.get("time_period_text"))
        for item in exclusions if isinstance(item, dict)
    } if isinstance(exclusions, list) else set()


def application_master_resume(
    session: Session, application: JobApplication, user_id: UUID | None, auto_update_pristine: bool = False,
) -> Resume | None:
    try:
        snapshot = json.loads(application.resume_snapshot_json or "{}")
    except (json.JSONDecodeError, TypeError):
        snapshot = {}
    if snapshot.get("source_text"):
        latest = session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()
        if auto_update_pristine and latest and (
            snapshot.get("source_text") != latest.source_text
            or snapshot.get("experiences_json", "[]") != latest.experiences_json
        ) and exclusion_anchor_ids(snapshot.get("experience_exclusions_json")) == exclusion_anchor_ids(latest.experience_exclusions_json) \
                and not master_resume_integrity_issue(latest):
            apply_resume_snapshot(application, latest, serialise_ckb(
                latest.source_text, latest.experiences_json, latest.experience_exclusions_json,
            ))
            session.add(application); session.commit()
            snapshot = json.loads(application.resume_snapshot_json)
        return Resume(
            id=snapshot.get("resume_id"), title=snapshot.get("title") or "Master Resume",
            source_text=snapshot["source_text"], experiences_json=snapshot.get("experiences_json") or "[]",
            ckb_json=snapshot.get("ckb_json") or "[]",
            experience_exclusions_json=snapshot.get("experience_exclusions_json") or "[]",
        )
    if application.resume_snapshot_json not in {"", "{}", None}:
        return None
    return session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()


def application_ckb(session: Session, application: JobApplication, resume: Resume, user_id: UUID | None) -> tuple[list[dict], str]:
    if application.resume_snapshot_json not in {"", "{}", None}:
        try:
            snapshot_ckb = json.loads(resume.ckb_json or "[]")
            if career_knowledge_base_is_current(snapshot_ckb) and (
                snapshot_ckb or not build_career_knowledge_base(
                    resume.source_text, resume.experiences_json, resume.experience_exclusions_json,
                )
            ):
                return snapshot_ckb, "reused_snapshot"
        except (json.JSONDecodeError, TypeError):
            pass
        refreshed = json.loads(serialise_ckb(
            resume.source_text, resume.experiences_json, resume.experience_exclusions_json,
        ))
        snapshot = json.loads(application.resume_snapshot_json or "{}")
        snapshot["ckb_json"] = json.dumps(refreshed, ensure_ascii=False)
        resume.ckb_json = snapshot["ckb_json"]
        application.resume_snapshot_json = json.dumps(snapshot, ensure_ascii=False)
        application.evidence_matches_json = "{}"
        application.application_decision_json = "{}"
        application.selection_plan_json = "{}"
        session.add(application)
        session.commit()
        return refreshed, "refreshed_snapshot"
    return get_or_refresh_current_ckb(session, resume, user_id)


def require_current_generation_contract(application: JobApplication) -> None:
    state = load_release_state(application.release_state_json)
    state.update(schema_version="1.0", generation_contract_required=True)
    state.pop("pack_review", None)
    state.pop("ats", None)
    application.release_state_json = json.dumps(state, ensure_ascii=False)


def current_required_documents(
    session: Session,
    application: JobApplication,
    user_id: UUID | None,
    master_resume: Resume | None = None,
    profile: ApplicantProfile | None = None,
) -> dict[str, GeneratedDocument]:
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    required = set(required_generated_documents(requirements))
    master_resume = master_resume or application_master_resume(session, application, user_id)
    profile = profile or session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    latest = latest_application_documents(session, application.id, user_id)
    require_contract = bool(load_release_state(application.release_state_json).get("generation_contract_required"))
    if not master_resume:
        return {key: document for key, document in latest.items() if key in required} if not require_contract else {}
    current_input = generation_inputs_fingerprint(application, master_resume, profile)
    return {
        key: document for key, document in latest.items()
        if key in required and document_is_current(document, current_input, require_contract)
    }


def serialise_ckb(source_text: str, experiences_json: str, experience_exclusions_json: str = "[]") -> str:
    if experiences_json.strip() in {"", "[]"}:
        experiences_json = json.dumps(extract_resume_experiences(source_text), ensure_ascii=False)
    ckb = build_career_knowledge_base(source_text, experiences_json, experience_exclusions_json)
    errors = validate_career_knowledge_base(ckb)
    if errors:
        raise HTTPException(400, errors[0])
    return json.dumps(ckb, ensure_ascii=False)


def _repair_legacy_additional_experiences(source_text: str, experiences_json: str, exclusions_json: str) -> str:
    try:
        experiences = json.loads(experiences_json or "[]")
        exclusions = json.loads(exclusions_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return experiences_json
    if not isinstance(experiences, list) or not {
        "EVD886D211EFA3", "EV1CBFDD076607",
    }.issubset({str(item.get("id") or item.get("evidence_id") or "") for item in experiences if isinstance(item, dict)}):
        return experiences_json
    excluded_ids = {
        experience_candidate_id(item.get("organization"), item.get("role_title"), item.get("time_period_text"))
        for item in exclusions if isinstance(item, dict)
    } if isinstance(exclusions, list) else set()
    legacy_ids = {"EVD886D211EFA3", "EV1CBFDD076607"}
    first_legacy = next(index for index, item in enumerate(experiences)
                        if str(item.get("id") or item.get("evidence_id") or "") in legacy_ids)
    insert_at = sum(
        str(item.get("id") or item.get("evidence_id") or "") not in legacy_ids
        for item in experiences[:first_legacy]
    )
    repaired = [item for item in experiences if str(item.get("id") or item.get("evidence_id") or "") not in legacy_ids]
    replacements = []
    candidates = [
        ("Sodex", "Utility", "December 2023 - April 2024", ""),
        ("Woolworths", "Cashier", "May 2023 - November 2023", ""),
        ("Puma, Port Hedland", "service station work", "March 2023 - May 2023", ""),
        ("Self-employed - Amazon e-commerce business", "Self-employed e-commerce operator", "2019 - 2022",
         "Operated an independent Amazon e-commerce business after leaving Avaintec."),
    ]
    for organization, role, period, responsibility in candidates:
        anchor = experience_candidate_id(organization, role, period)
        if anchor in excluded_ids or organization.casefold() not in source_text.casefold():
            continue
        replacements.append({
            "id": anchor.replace("EX", "EV", 1), "evidence_id": anchor.replace("EX", "EV", 1),
            "evidence_type": "experience", "organization": organization, "role_title": role,
            "time_period_text": period, "responsibility": responsibility,
            "source_section": f"Work Experience > {organization} > {role}",
            "source_text": "\n".join(value for value in (role, organization, period, responsibility) if value),
            "fact_verification": "explicit",
        })
    if not any("core color" in str(item.get("organization") or "").casefold() for item in repaired):
        parsed_core = next((item for item in extract_resume_experiences(source_text)
                            if "core color" in str(item.get("organization") or "").casefold()), None)
        if parsed_core:
            replacements.append(parsed_core)
    repaired[insert_at:insert_at] = replacements
    return json.dumps(repaired, ensure_ascii=False)


def repair_legacy_resume_evidence(session: Session, master_resume: Resume, user_id: UUID | None) -> int:
    repaired = _repair_legacy_additional_experiences(
        master_resume.source_text, master_resume.experiences_json, master_resume.experience_exclusions_json,
    )
    if repaired == master_resume.experiences_json:
        return 0
    master_resume.experiences_json = repaired
    master_resume.ckb_json = serialise_ckb(
        master_resume.source_text, repaired, master_resume.experience_exclusions_json,
    )
    master_resume.updated_at = utc_now()
    session.add(master_resume)
    refreshed = 0
    for application in session.exec(select_for_user(JobApplication, user_id)).all():
        if "EVD886D211EFA3" not in (application.resume_snapshot_json or "") \
                and "EV1CBFDD076607" not in (application.resume_snapshot_json or ""):
            continue
        apply_resume_snapshot(application, master_resume, master_resume.ckb_json)
        require_current_generation_contract(application)
        session.add(application)
        refreshed += 1
    session.commit()
    return refreshed


def mark_resume_risks_json(source_text: str, experiences_json: str) -> str:
    try:
        experiences = json.loads(experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        experiences = []
    if not isinstance(experiences, list):
        experiences = []
    return json.dumps(mark_resume_experience_risks(
        source_text, [item for item in experiences if isinstance(item, dict)]
    ), ensure_ascii=False)


def resume_exclusions(resume: Resume) -> list[dict]:
    try:
        exclusions = json.loads(resume.experience_exclusions_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [item for item in exclusions if isinstance(item, dict)] if isinstance(exclusions, list) else []


def _normalise_experience_identity(value: object) -> str:
    return re.sub(r"[^\w]+", " ", str(value or "").casefold(), flags=re.UNICODE).strip()


def _recover_explicit_experience_periods(source_text: str, experiences_json: str) -> tuple[str, list[tuple[str, str, str]]]:
    try:
        experiences = json.loads(experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        experiences = []
    if not isinstance(experiences, list):
        experiences = []
    extracted = {
        (_normalise_experience_identity(item.get("role_title")), _normalise_experience_identity(item.get("organization"))): item
        for item in extract_resume_experiences(source_text)
        if item.get("role_title") and item.get("organization") and item.get("time_period_text")
    }
    recoveries = []
    for item in experiences:
        if not isinstance(item, dict):
            continue
        period = item.get("time_period") or {}
        if item.get("time_period_text") or period.get("start") or period.get("end"):
            continue
        key = (_normalise_experience_identity(item.get("role_title")), _normalise_experience_identity(item.get("organization")))
        source_item = extracted.get(key)
        if not source_item:
            continue
        item["time_period_text"] = source_item["time_period_text"]
        recovered_period = split_time_period(source_item["time_period_text"])
        recoveries.append((_normalise_experience_identity(item.get("source_section")), recovered_period.get("start"), recovered_period.get("end")))
    return json.dumps(experiences, ensure_ascii=False), recoveries


def get_or_refresh_current_ckb(session: Session, master_resume: Resume, user_id: UUID | None) -> tuple[list[dict], str]:
    try:
        persisted = json.loads(master_resume.ckb_json or "[]")
    except (TypeError, json.JSONDecodeError):
        persisted = None
    repaired_experiences = _repair_legacy_additional_experiences(
        master_resume.source_text, master_resume.experiences_json, master_resume.experience_exclusions_json,
    )
    canonical_experiences, _ = normalise_resume_experiences(repaired_experiences or "[]")
    recovered_experiences, recoveries = _recover_explicit_experience_periods(
        master_resume.source_text, canonical_experiences
    )
    experiences_changed = json.loads(recovered_experiences) != json.loads(master_resume.experiences_json or "[]")
    persisted_periods = {
        _normalise_experience_identity(item.get("source_section")): item.get("time_period") or {}
        for item in persisted or [] if isinstance(item, dict) and item.get("evidence_type") == "experience"
    }
    source_periods_current = all(
        persisted_periods.get(section, {}).get("start") == start
        and persisted_periods.get(section, {}).get("end") == end
        for section, start, end in recoveries
    )
    has_exclusions = bool(resume_exclusions(master_resume))
    empty_cache_is_valid = bool(persisted) or not build_career_knowledge_base(
        master_resume.source_text, recovered_experiences, master_resume.experience_exclusions_json,
    )
    if career_knowledge_base_is_current(persisted) and empty_cache_is_valid and source_periods_current and not experiences_changed and not has_exclusions:
        return persisted, "reused_current"
    refreshed = json.loads(serialise_ckb(
        master_resume.source_text, recovered_experiences, master_resume.experience_exclusions_json,
    ))
    if refreshed == persisted and not experiences_changed:
        return persisted, "reused_current"
    if experiences_changed:
        master_resume.experiences_json = recovered_experiences
    if refreshed != persisted or experiences_changed:
        master_resume.ckb_json = json.dumps(refreshed, ensure_ascii=False)
        session.add(master_resume)
        session.commit()
        invalidate_evidence_matches(session, user_id)
    return refreshed, "refreshed_stale"


def serialise_job_model(job_description: str, selection_criteria: str | None, position_title: str, company: str) -> str:
    model = build_job_model(job_description, selection_criteria, position_title, company)
    errors = validate_job_model(model)
    if errors:
        raise HTTPException(400, errors[0])
    return json.dumps(model, ensure_ascii=False)


def remove_stale_skill_findings(review: dict, removed: list[str], content: str) -> dict:
    section = re.search(r"(?ims)^##\s*Key Skills\s*$\n(.*?)(?=^##\s|\Z)", content)
    present = {re.sub(r"^\s*[-*•]\s*", "", line).strip().casefold()
               for line in (section[1].splitlines() if section else [])}
    absent = {label.casefold() for label in removed} - present

    def keep(issue):
        return not (issue.get("type") == "unsupported_claim"
                    and issue.get("description") == KEY_SKILL_TRACEABILITY
                    and str(issue.get("location") or "").strip().casefold() in absent)

    cleaned = {**review, "results": [
        {**row, "issues": [item for item in row.get("issues") or [] if keep(item)]}
        for row in review.get("results") or []
    ]}
    for key in ("remaining_issues", "quality_issues"):
        if key in review:
            cleaned[key] = [item for item in review[key] or [] if keep(item)]
    return cleaned


def add_resume_quality_status(review: dict, content: str, plan: dict) -> dict:
    findings = [issue for result in review.get("results") or [] for issue in result.get("issues") or []]
    content_types = {"requirement_omission", "ai_tone", "jd_wording_repeated", "declared_evidence_unused", "generation_under_utilized", "insufficient_source_detail"}
    factual_status = "fail" if any(item.get("blocks_release", item.get("severity") != "advisory") and item.get("type") not in content_types for item in findings) else "pass"
    if review.get("status") != "pass" and not findings:
        factual_status = str(review.get("status") or "pending")
    quality = evaluate_resume_quality(content, plan)
    incomplete = review.get("status") in {"pending", "provider_failed"}
    review["factual_status"] = factual_status
    if any(item.get("type") in content_types and item.get("blocks_release", True) for item in findings):
        quality["status"] = "fail"
    review["quality_status"] = quality["status"]
    review["quality_issues"] = quality["issues"]
    if quality["status"] == "fail":
        review["status"] = "fail"
        if review.get("generation_status") == "clean":
            review["generation_status"] = "completed_low_confidence"
        review.setdefault("results", []).append({
            "criteria_id": "resume_quality",
            "status": "fail",
            "issues": quality["issues"],
            "recommendation": "Regenerate after improving the Resume Plan or review this draft manually.",
        })
    if incomplete:
        review["factual_status"] = "pending"
        review["quality_status"] = "pending"
    return review


def rebuild_source_aware_models(application: JobApplication, sources: list[JobSource]) -> None:
    requirements, model = build_source_aware_models(application, sources)
    previous = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    apply_document_defaults(requirements, previous)
    errors = validate_application_requirements(requirements) + validate_job_model(model)
    if errors:
        raise HTTPException(400, errors[0])
    previous_model = json.loads(application.job_model_json or "{}")
    application.application_requirements_json = json.dumps(requirements, ensure_ascii=False)
    application.job_model_json = json.dumps(model, ensure_ascii=False)
    if previous_model != model:
        application.evidence_matches_json = "{}"
        application.application_decision_json = "{}"
        application.selection_plan_json = "{}"
        application.selection_confirmations_json = "[]"
        require_current_generation_contract(application)
    application.updated_at = utc_now()


def semantic_source_state(sources: list[JobSource]) -> tuple:
    return tuple(sorted(
        (source.source_id, source.acquisition_status, source.extraction_status, source.content_sha256, source.extracted_text)
        for source in sources
        if source.source_type in {"primary_advertisement", "job_description_attachment", "application_instruction_attachment"}
    ))


def invalidate_evidence_matches(session: Session, user_id: UUID | None) -> None:
    for application in session.exec(select_for_user(JobApplication, user_id)).all():
        if application.resume_snapshot_json not in {"", "{}", None}:
            continue
        application.evidence_matches_json = "{}"
        application.application_decision_json = "{}"
        application.selection_plan_json = "{}"
        application.selection_confirmations_json = "[]"
        require_current_generation_contract(application)
        session.add(application)
    session.commit()


def invalidate_application_decisions(session: Session, user_id: UUID | None) -> None:
    for application in session.exec(select_for_user(JobApplication, user_id)).all():
        application.application_decision_json = "{}"
        require_current_generation_contract(application)
        session.add(application)
    session.commit()


def prepare_application_decision(
    session: Session, application: JobApplication, master_resume: Resume,
    profile: ApplicantProfile | None, user_id: UUID | None, run_id: str | None = None,
) -> dict:
    require_current_resume_snapshot(session, application, user_id)
    integrity_issue = master_resume_integrity_issue(master_resume)
    if integrity_issue:
        raise HTTPException(409, stale_resume_snapshot_detail(session, application, user_id)
                            or master_resume_review_detail(master_resume) or integrity_issue)
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    job_model = json.loads(application.job_model_json or "{}")
    if job_model.get("requirement_mode") == "inferred_requirements":
        current_job_model = build_job_model(
            application.job_description, application.selection_criteria,
            application.position_title, application.company,
        )
        if current_job_model != job_model:
            job_model = current_job_model
            application.job_model_json = json.dumps(job_model, ensure_ascii=False)
            application.evidence_matches_json = "{}"
            application.application_decision_json = "{}"
            application.selection_plan_json = "{}"
            application.selection_confirmations_json = "[]"
            require_current_generation_contract(application)
            session.add(application)
            session.commit()
    ckb, _ = application_ckb(session, application, master_resume, user_id)
    matches = json.loads(application.evidence_matches_json or "{}")
    provider = settings.ai_provider.strip().lower()
    contract = configured_evidence_match_contract()
    match_max_tokens = evidence_match_max_tokens(contract)
    if not match_cache_is_current(
        matches, job_model, ckb, prompt_version=EVIDENCE_MATCH_PROMPT_VERSION, contract_version=f"{contract}-v1",
        provider=provider, model=settings.deepseek_model if provider == "deepseek" else settings.openai_model,
    ):
        try:
            with diagnosis_lock(session, user_id, application.id):
                session.refresh(application, attribute_names=["evidence_matches_json"])
                matches = json.loads(application.evidence_matches_json or "{}")
                if not match_cache_is_current(
                    matches, job_model, ckb, prompt_version=EVIDENCE_MATCH_PROMPT_VERSION, contract_version=f"{contract}-v1",
                    provider=provider, model=settings.deepseek_model if provider == "deepseek" else settings.openai_model,
                ):
                    matches = normalise_match_result(
                        match_evidence_batch(
                            json.dumps(ckb, ensure_ascii=False), json.dumps(job_model, ensure_ascii=False),
                            run_id=run_id, application_id=application.id,
                            contract=contract, max_tokens=match_max_tokens,
                        ), job_model, ckb,
                    )
                    application.evidence_matches_json = json.dumps(matches, ensure_ascii=False)
                    application.application_decision_json = "{}"
                    application.selection_plan_json = "{}"
                    application.selection_confirmations_json = "[]"
                    session.add(application)
                    session.commit()
        except DiagnosisAlreadyRunning as error:
            raise HTTPException(409, detail={
                "code": "diagnosis_already_running",
                "message": "A diagnosis for this job is already running. Wait for it to finish, then check the result. No Pack credit was charged.",
            }) from error
    previous = json.loads(application.application_decision_json or "{}")
    decision = build_application_decision(job_model, requirements, matches, ckb, profile, previous)
    errors = validate_application_decision(decision)
    if errors:
        raise HTTPException(500, errors[0])
    if previous.get("diagnosed_at") and {
        key: value for key, value in previous.items() if key != "diagnosed_at"
    } == decision:
        decision["diagnosed_at"] = previous["diagnosed_at"]
    else:
        decision["diagnosed_at"] = datetime.utcnow().isoformat()
    application.application_decision_json = json.dumps(decision, ensure_ascii=False)
    return decision


def capture_first_submission(session: Session, application: JobApplication, user_id: UUID | None) -> None:
    outcome = load_outcome(application.outcome_json)
    if outcome.get("submission_snapshot_status") in {"captured", "unavailable"}:
        return
    master_resume = application_master_resume(session, application, user_id)
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    current = current_required_documents(session, application, user_id, master_resume, profile)
    documents = list(current.values())
    sources = session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application.id)
    ).all()
    snapshot = build_submission_snapshot(
        application, documents, json.loads((master_resume.ckb_json if master_resume else "[]") or "[]"),
        profile.country if profile else None, sources, application.submitted_at or datetime.utcnow(),
        required_generated_documents(requirements),
    )
    events = list(outcome["events"])
    if not any(item.get("event_type") == "submitted" for item in events):
        events.append(outcome_event("submitted", (application.submitted_at or datetime.utcnow()).date()))
    outcome = set_events({**outcome, "submission_snapshot": snapshot, "submission_snapshot_status": "captured" if snapshot else "unavailable"}, events)
    application.outcome_json = json.dumps(outcome, ensure_ascii=False)


def _content_words(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", value.lower())


def _resume_value_is_supported(value: str, source_text: str) -> bool:
    value_words = _content_words(value)
    source_words = _content_words(source_text)
    if not value_words:
        return False
    compact_value = "".join(value_words)
    compact_source = "".join(source_words)
    if compact_value in compact_source:
        return True
    source_set = set(source_words)
    meaningful = [word for word in value_words if len(word) > 2]
    return bool(meaningful) and sum(word in source_set for word in meaningful) / len(meaningful) >= 0.8


def master_resume_integrity_issue(resume: Resume, allow_uncovered: bool = False) -> str | None:
    try:
        experiences = json.loads(resume.experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return "The Master Resume employment information is invalid. Re-upload the complete Resume before continuing."
    if any(isinstance(item, dict) and item.get("needs_review") for item in experiences):
        return "The Master Resume has work experience parsing that needs review before generating new documents."
    if not allow_uncovered and any(item["status"] == "unresolved" for item in find_uncovered_experience_candidates(
        resume.source_text, experiences, resume_exclusions(resume)
    )):
        return "The Master Resume text contains work experiences that are missing from the structured experience list."
    unsupported = [
        item for item in experiences if isinstance(item, dict) and (
            not _resume_value_is_supported(str(item.get("role_title") or ""), resume.source_text)
            or not _resume_value_is_supported(str(item.get("organization") or ""), resume.source_text)
        )
    ]
    if experiences and unsupported:
        return "The saved Master Resume text does not contain all structured employment records. Re-upload the complete Resume before diagnosing or generating documents."
    return None


_RESUME_REVIEW_MESSAGES = {
    "duty_shaped_role_title": "The role title looks like a description of duties rather than a job title.",
    "excluded_role_header": "A possible job title immediately before this entry may have been left out.",
    "possible_merged_experiences": "This entry may contain more than one job and should be split into separate experiences.",
    "possible_missing_experience": "This work experience appears in the Resume text but is missing from the structured experience list.",
}


def resume_review_experiences(resume: Resume) -> list[dict]:
    try:
        experiences = json.loads(resume.experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    flagged = [{
        "index": index,
        "id": item.get("id") or item.get("evidence_id"),
        "role_title": item.get("role_title") or "",
        "organization": item.get("organization") or "",
        "review_reasons": [
            _RESUME_REVIEW_MESSAGES.get(reason, "The extracted experience structure may be inaccurate.")
            for reason in item.get("review_reasons", [])
        ] or ["The extracted experience structure may be inaccurate."],
    } for index, item in enumerate(experiences, start=1)
      if isinstance(item, dict) and item.get("needs_review")]
    uncovered = find_uncovered_experience_candidates(resume.source_text, experiences, resume_exclusions(resume))
    for offset, item in enumerate((item for item in uncovered if item["status"] == "unresolved"), start=1):
        flagged.append({
            "index": len(experiences) + offset,
            "id": None,
            "role_title": item["role_title"],
            "organization": item["organization"],
            "time_period_text": item["time_period_text"],
            "source_excerpt": item["source_excerpt"],
            "candidate_id": item["candidate_id"],
            "status": item["status"],
            "review_reasons": [_RESUME_REVIEW_MESSAGES["possible_missing_experience"]],
        })
    return flagged


def master_resume_review_detail(resume: Resume) -> dict | None:
    experiences = resume_review_experiences(resume)
    if not experiences:
        return None
    return {
        "code": "master_resume_experience_needs_review",
        "message": "Review the highlighted Master Resume experiences before generating new documents.",
        "experiences": experiences,
    }


def resume_save_issue(resume: Resume) -> str | None:
    return master_resume_integrity_issue(resume, allow_uncovered=True)


def resume_save_review_detail(resume: Resume) -> dict | None:
    experiences = [item for item in resume_review_experiences(resume) if not item.get("candidate_id")]
    if not experiences:
        return None
    return {
        "code": "master_resume_experience_needs_review",
        "message": "Review the highlighted Master Resume experiences before saving.",
        "experiences": experiences,
    }


def resume_save_response(resume: Resume, profile: ApplicantProfile | None = None) -> dict:
    experiences = json.loads(resume.experiences_json or "[]")
    unresolved = [item for item in find_uncovered_experience_candidates(
        resume.source_text, experiences, resume_exclusions(resume)
    ) if item["status"] == "unresolved"]
    return {
        **resume.model_dump(),
        "unresolved_experience_count": len(unresolved),
        "review_experiences": resume_review_experiences(resume),
        "content_check": build_resume_content_check(resume, profile).model_dump(),
    }


def master_resume_integrity_mismatches(resume: Resume) -> list[str]:
    try:
        experiences = json.loads(resume.experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        return ["employment records"]
    mismatches: list[str] = []
    for item in experiences if isinstance(experiences, list) else []:
        if not isinstance(item, dict):
            continue
        for key, label in (("role_title", "role title"), ("organization", "organisation")):
            value = str(item.get(key) or "").strip()
            if not _resume_value_is_supported(value, resume.source_text):
                mismatches.append(f'{label}: "{value or "(blank)"}"')
    return mismatches


def stale_resume_snapshot_detail(session: Session, application: JobApplication, user_id: UUID | None) -> dict | None:
    latest = session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()
    if not latest:
        return None
    try:
        snapshot = json.loads(application.resume_snapshot_json or "{}")
    except (TypeError, json.JSONDecodeError):
        snapshot = {}
    if not snapshot.get("source_text"):
        return None
    if (snapshot.get("source_text") == latest.source_text
            and snapshot.get("experiences_json", "[]") == latest.experiences_json
            and exclusion_anchor_ids(snapshot.get("experience_exclusions_json")) == exclusion_anchor_ids(latest.experience_exclusions_json)):
        return None
    mismatches = master_resume_integrity_mismatches(latest)
    if mismatches:
        return {
            "code": "latest_master_resume_incomplete", "can_update": False,
            "message": "The latest Master Resume still has structured employment fields that are not supported by its text: " + "; ".join(mismatches) + ". Correct the Master Resume before updating this application.",
            "mismatches": mismatches,
        }
    return {
        "code": "application_resume_snapshot_outdated", "can_update": True,
        "message": "Your Master Resume has changed since this application was last updated. Update this application to use the latest Master Resume before checking or generating documents.",
    }


def require_current_resume_snapshot(session: Session, application: JobApplication, user_id: UUID | None) -> None:
    detail = stale_resume_snapshot_detail(session, application, user_id)
    if detail:
        raise HTTPException(409, detail=detail)


def build_resume_content_check(
    resume: Resume,
    profile: ApplicantProfile | None,
) -> ResumeContentCheckResponse:
    items: list[ResumeContentCheckItem] = []

    def add(field: str, label: str, value: str) -> None:
        cleaned = (value or "").strip()
        if not cleaned:
            status, message = "missing", "No information was extracted. Add it if it appears in your CV."
        elif _resume_value_is_supported(cleaned, resume.source_text):
            status, message = "matched", "Found in the uploaded CV."
        else:
            status, message = "review", "Not found as written in the uploaded CV. Confirm or correct it."
        items.append(ResumeContentCheckItem(field=field, label=label, value=cleaned, status=status, message=message))

    add("profile.full_name", "Full name", f"{profile.first_name} {profile.last_name}" if profile else "")
    add("profile.phone", "Phone", profile.phone if profile else "")
    add("profile.email", "Email", profile.email if profile else "")
    try:
        experiences = json.loads(resume.experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        experiences = []
    if not experiences:
        items.append(ResumeContentCheckItem(
            field="experiences", label="Structured experience", value="", status="missing",
            message="No work experience was extracted. Review the CV text and add experience manually if needed.",
        ))
    for index, experience in enumerate(experiences, start=1):
        prefix = f"experiences.{index}"
        add(f"{prefix}.role_title", f"Experience {index} — role title", str(experience.get("role_title") or ""))
        add(f"{prefix}.organization", f"Experience {index} — organisation", str(experience.get("organization") or ""))
        period = str(experience.get("time_period_text") or "")
        if period:
            add(f"{prefix}.time_period_text", f"Experience {index} — employment period", period)
        add(f"{prefix}.responsibility", f"Experience {index} — responsibilities", str(experience.get("responsibility") or ""))
        result = str(experience.get("result") or "")
        if result:
            add(f"{prefix}.result", f"Experience {index} — result", result)
        if experience.get("needs_review"):
            reasons = resume_review_experiences(resume)
            reason = next((item for item in reasons if item["index"] == index), None)
            items.append(ResumeContentCheckItem(
                field=f"{prefix}.parsing", label=f"Experience {index} — parsing", value=experience.get("role_title") or "",
                status="review", message=" ".join(reason["review_reasons"]) if reason else "The extracted work experience structure needs review.",
            ))
    matched_count = sum(item.status == "matched" for item in items)
    review_count = sum(item.status == "review" for item in items)
    missing_count = sum(item.status == "missing" for item in items)
    return ResumeContentCheckResponse(
        ready=review_count == 0 and missing_count == 0,
        matched_count=matched_count,
        review_count=review_count,
        missing_count=missing_count,
        items=items,
    )


def get_for_user(session: Session, model, record_id: int, user_id: UUID | None):
    record = session.get(model, record_id)
    if not record or (user_id is not None and record.user_id != user_id):
        return None
    return record


def require_local_mode() -> None:
    if settings.deployment_mode.strip().lower() == "online":
        raise HTTPException(404, "Local backup tools are not available in the online beta.")


@app.get("/pack-credits/access", response_model=PackCreditAccessResponse)
def get_pack_credit_access(
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    if settings.deployment_mode.strip().lower() != "online":
        return PackCreditAccessResponse(unlimited=True)
    if user_id is None:
        raise HTTPException(401, "Sign in to view Pack credits.")
    balance = pack_credit_balance(session, user_id)
    session.commit()
    return PackCreditAccessResponse(balance=balance)


@app.post("/admin/pack-credits/topup", response_model=ManualTopupResponse)
def create_manual_pack_topup(
    payload: ManualTopupRequest,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    admin_user_id = require_admin_user(user_id)
    try:
        balance = grant_manual_topup(
            session, payload.user_id, payload.package_code, payload.idempotency_key,
            admin_user_id, payload.note, credits=payload.credits,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    session.commit()
    return ManualTopupResponse(
        user_id=payload.user_id, package_code=payload.package_code, balance=balance,
    )


@app.get("/backups")
def get_backups():
    require_local_mode()
    return list_backups()


@app.post("/backups")
def make_backup(session: Session = Depends(get_session)):
    require_local_mode()
    return create_backup(session)


@app.get("/backups/{filename}/download")
def download_backup(filename: str):
    require_local_mode()
    try:
        path, _ = read_backup(filename)
    except FileNotFoundError:
        raise HTTPException(404, "Backup not found.")
    except ValueError as error:
        raise HTTPException(400, str(error))
    return Response(
        path.read_bytes(),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )


@app.post("/backups/{filename}/restore")
def restore_saved_backup(filename: str, payload: RestoreBackupRequest, session: Session = Depends(get_session)):
    require_local_mode()
    if not payload.confirm:
        raise HTTPException(400, "Explicit confirmation is required before restoring a backup.")
    create_backup(session)
    try:
        return restore_backup(session, filename)
    except FileNotFoundError:
        raise HTTPException(404, "Backup not found.")
    except ValueError as error:
        raise HTTPException(400, str(error))


def user_data_bundle(session: Session, user_id: UUID) -> dict:
    def rows(model):
        return [item.model_dump() for item in session.exec(select(model).where(model.user_id == user_id)).all()]
    return {
        "schema_version": "1.0", "exported_at": datetime.utcnow(), "user_id": user_id,
        "applicant_profiles": rows(ApplicantProfile), "referees": rows(Referee),
        "resumes": rows(Resume), "job_applications": rows(JobApplication),
        "job_sources": rows(JobSource), "generated_documents": rows(GeneratedDocument),
        "generation_usage": rows(GenerationUsage), "credit_ledger": rows(CreditLedger),
        "pack_credit_accounts": rows(PackCreditAccount), "pack_credit_ledger": rows(PackCreditLedger),
        "referrals": [item.model_dump() for item in session.exec(
            select(Referral).where((Referral.inviter_user_id == user_id) | (Referral.invited_user_id == user_id))
        ).all()],
    }


@app.get("/account/export")
def export_account_data(
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    if user_id is None:
        raise HTTPException(401, "Sign in to export account data.")
    bundle = user_data_bundle(session, user_id)
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        archive.writestr("account-data.json", json.dumps(bundle, ensure_ascii=False, indent=2, default=str))
        for document in bundle["generated_documents"]:
            label = safe_filename(f"{document['application_id']}_{document['document_type']}_{document['id']}")
            archive.writestr(f"generated-documents/{label}.md", document["content"])
    return Response(
        stream.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="job-assistant-account-data.zip"'},
    )


def delete_supabase_auth_user(user_id: UUID) -> None:
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise HTTPException(503, "Account deletion is not configured. Contact the beta operator.")
    request = UrlRequest(
        f"{settings.supabase_url.rstrip('/')}/auth/v1/admin/users/{user_id}", method="DELETE",
        headers={"apikey": settings.supabase_service_role_key, "Authorization": f"Bearer {settings.supabase_service_role_key}"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            if response.status not in {200, 204}:
                raise HTTPException(502, "The authentication account could not be deleted.")
    except HTTPException:
        raise
    except (HTTPError, URLError, TimeoutError) as error:
        raise HTTPException(502, "The authentication account could not be deleted. No success was recorded; contact the beta operator.") from error


def delete_remaining_user_rows(session: Session, user_id: UUID) -> None:
    # Supabase Auth deletion should cascade these rows. Explicit cleanup also
    # makes the contract verifiable on databases where cascades were misapplied.
    for model in (PackCreditLedger, PackCreditAccount, JobSource, GeneratedDocument, GenerationUsage, CreditLedger, Referral, Referee, JobApplication, Resume, ApplicantProfile):
        if model is Referral:
            session.exec(delete(Referral).where((Referral.inviter_user_id == user_id) | (Referral.invited_user_id == user_id)))
        else:
            session.exec(delete(model).where(model.user_id == user_id))
    session.commit()


@app.delete("/account")
def delete_account(
    payload: AccountDeletionRequest,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    if user_id is None:
        raise HTTPException(401, "Sign in to delete the account.")
    if payload.confirmation.strip() != "DELETE MY ACCOUNT":
        raise HTTPException(400, "Type DELETE MY ACCOUNT to confirm permanent deletion.")
    delete_supabase_auth_user(user_id)
    delete_remaining_user_rows(session, user_id)
    remaining = any(session.exec(select(model).where(model.user_id == user_id)).first() for model in (ApplicantProfile, Resume, JobApplication, GeneratedDocument, JobSource))
    if remaining:
        raise HTTPException(500, "The authentication account was deleted, but owned data cleanup needs operator attention.")
    return {"deleted": True}


def profile_response(profile: ApplicantProfile, referees: list[Referee]) -> ApplicantProfileResponse:
    values = profile.model_dump(exclude={"created_at", "user_id"})
    values["referees"] = [
        referee.model_dump(exclude={"id", "profile_id", "display_order"})
        for referee in referees
    ]
    return ApplicantProfileResponse.model_validate(values)


def organisation_is_named(company: str, content: str) -> bool:
    stop_words = {"pty", "ltd", "limited", "inc", "incorporated", "the", "of", "and", "at"}
    company_words = [word.lower() for word in re.findall(r"[A-Za-z0-9]+", company)]
    core_words = [word for word in company_words if word not in stop_words]
    content_words = " ".join(re.findall(r"[A-Za-z0-9]+", content.lower()))
    core_name = " ".join(core_words)
    acronym = "".join(word[0] for word in core_words if word)
    return bool(
        core_name
        and (
            core_name in content_words
            or (len(acronym) >= 3 and acronym.upper() in content.upper())
        )
    )


def _identity_tokens(value: str) -> list[str]:
    replacements = {"wa": ("western", "australia"), "dept": ("department",)}
    stop_words = {"pty", "ltd", "limited", "inc", "incorporated", "the", "of", "and", "at"}
    tokens: list[str] = []
    for word in re.findall(r"[A-Za-z0-9]+", value.lower()):
        if word in stop_words:
            continue
        tokens.extend(replacements.get(word, (word,)))
    return tokens


def organisations_are_equivalent(left: str, right: str) -> bool:
    left_tokens, right_tokens = set(_identity_tokens(left)), set(_identity_tokens(right))
    if not left_tokens or not right_tokens:
        return False
    if left_tokens == right_tokens:
        return True
    smaller, larger = sorted((left_tokens, right_tokens), key=len)
    return len(smaller) >= 2 and smaller <= larger


def _strong_organisation_identity(company: str) -> bool:
    tokens = _identity_tokens(company)
    generic_single_names = {
        "agency", "department", "government", "health", "planning", "services", "transport",
    }
    return len(tokens) >= 2 or (
        len(tokens) == 1 and len(tokens[0]) >= 6 and tokens[0] not in generic_single_names
    )


def _identity_phrase_is_named(value: str, content: str) -> bool:
    phrase = " ".join(_identity_tokens(value))
    normalised_content = " ".join(_identity_tokens(content))
    return bool(phrase and f" {phrase} " in f" {normalised_content} ")


def _organisation_identity_is_named(company: str, content: str) -> bool:
    return organisation_is_named(company, content) or _identity_phrase_is_named(company, content)


def enforce_profile_contact(content: str, profile: ApplicantProfile, document_type: str) -> str:
    mobile_pattern = re.compile(r"(?<!\d)(?:\+?61[ \t().-]*4|04)(?:[ \t().-]*\d){8}(?!\d)")
    email_pattern = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
    corrected, phone_replacements = mobile_pattern.subn(profile.phone.strip(), content)
    corrected, email_replacements = email_pattern.subn(profile.email.strip(), corrected)
    missing_lines: list[str] = []
    full_name = " ".join(filter(None, [profile.first_name.strip(), profile.last_name.strip()]))
    if document_type == "tailored_resume" and full_name and full_name.casefold() not in corrected.casefold():
        missing_lines.append(full_name)
    if phone_replacements == 0:
        missing_lines.append(f"Phone: {profile.phone.strip()}")
    if email_replacements == 0:
        missing_lines.append(f"Email: {profile.email.strip()}")
    if missing_lines:
        contact_block = "\n".join(missing_lines)
        corrected = (
            f"{contact_block}\n\n{corrected}"
            if document_type == "tailored_resume"
            else f"{corrected.rstrip()}\n\n{contact_block}"
        )
    corrected = re.sub(
        rf"(?im)^(\s*Email:\s*{re.escape(profile.email.strip())})[ \t|,;–—-]+(.+?)\s*$",
        r"\1\n\2",
        corrected,
    )
    corrected = re.sub(
        rf"(?im)^(\s*Phone:\s*{re.escape(profile.phone.strip())})[ \t|,;–—-]+(Email:\s*.+?)\s*$",
        r"\1\n\2",
        corrected,
    )
    return corrected


def auto_polish_cover_letter(
    content: str,
    profile: ApplicantProfile | None,
    job_description: str = "",
    company: str = "",
) -> str:
    polished = re.sub(
        r"(?i)\bI am writing to apply\b",
        "Please accept my application",
        content,
    )
    polished = re.sub(r"(?im)^\s*(?:RE|Subject)\s*:\s*(.+?)\s*$", lambda match: f"RE: {match.group(1).strip()}", polished)
    generic_salutation = re.search(
        r"(?im)^Dear (?:Hiring Manager|Recruitment Team|Sir or Madam)\s*,?\s*$",
        polished,
    )
    if generic_salutation:
        polished = re.sub(
            r"(?im)^Dear (?:Hiring Manager|Recruitment Team|Sir or Madam)\s*,?\s*$",
            "Dear Sir/Madam",
            polished,
        )
        polished = re.sub(r"(?im)^Yours sincerely\s*,?\s*$", "Yours faithfully", polished)

    # Remove common speculative recruiter/client sentences. The prompt only permits
    # these relationships when the advertisement states them explicitly.
    relationship_evidence = ("on behalf of", "our client", "recruitment agency", "recruitment company")
    if not any(phrase in job_description.lower() for phrase in relationship_evidence):
        polished = re.sub(
            r"(?im)^.*\bmay be (?:coordinating this recruitment|recruiting|acting) on behalf of.*(?:\r?\n|$)",
            "",
            polished,
        )
        polished = re.sub(
            r"(?im)^.*\bwhichever entity manages the process.*(?:\r?\n|$)",
            "",
            polished,
        )

    polished = polish_availability(polished, profile.availability_notice if profile else "not_specified")

    labelled = re.search(r"(?im)^\s*(?:company|employer|advertiser|hiring organi[sz]ation)\s*:\s*([^\n]+?)\s*$", job_description)
    organisation = (company or (labelled.group(1) if labelled else "")).strip()
    if organisation.casefold() in {"private", "confidential", "undisclosed", "not disclosed"}:
        name = re.escape(organisation)
        polished = re.sub(rf"(?im)^\s*{name}\s*\|\s*(.+?)\s*$", r"\1", polished)
        polished = re.sub(rf"(?i)\bposition\s+(?:advertised\s+)?(?:with|by)\s+{name}\s+in\b", "position in", polished)
        polished = re.sub(rf"(?i)\b(?:with|by)\s+{name}\b", "", polished)

    return repair_sentence_spacing(re.sub(r"\n{3,}", "\n\n", polished).strip())


def auto_polish_tailored_resume(content: str, include_references: bool = False) -> str:
    polished = content
    heading_variants = (
        (r"professional summary|professional profile|career profile|profile|summary", "Professional Summary"),
        (r"key skills|core skills|relevant skills|skills|core capabilities|relevant capabilities", "Key Skills"),
        (r"work experience|professional experience|employment history|career history", "Work Experience"),
        (r"references|referees", "References"),
    )
    for variants, standard in heading_variants:
        polished = re.sub(
            rf"(?im)^\s*(?:#{{1,3}}\s*)?(?:\*\*)?(?:{variants})(?:\*\*)?\s*:?[ \t]*$",
            f"## {standard}",
            polished,
        )
    polished = re.sub(
        r"(?im)^\s*(?:references?|referees?)\s+(?:are\s+)?available (?:on|upon) request\.?\s*$",
        "## References\nAvailable upon request",
        polished,
    )
    if include_references and not re.search(r"(?im)^## References\s*$", polished):
        polished = f"{polished.rstrip()}\n\n## References\nAvailable upon request"
    if not include_references:
        polished = re.sub(r"(?im)^## References\s*\n\s*(?:References?\s+)?Available (?:upon|on) request\.?\s*(?=^## |\Z)", "", polished)
    polished = deduplicate_resume_skills(repair_sentence_spacing(polished))
    return re.sub(r"\n{3,}", "\n\n", polished).strip()


def record_export(document, format, template, integrity, payload, session):
    trace = load_release_state(document.trace_json)
    trace.setdefault("exports", []).append({
        "created_at": datetime.utcnow().isoformat(), "document_id": document.id,
        "content_sha256": fingerprint(document.content), "artifact_sha256": sha256(payload).hexdigest(),
        "format": format, "template": template, "token_version": export_theme(template).get("token_version", "legacy.1"),
        "checks": integrity,
    })
    document.trace_json = json.dumps(trace, ensure_ascii=False)
    session.add(document)


@app.get("/profile", response_model=ApplicantProfileResponse | None)
def get_profile(
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    if not profile:
        return None
    referees = session.exec(
        select_for_user(Referee, user_id)
        .where(Referee.profile_id == profile.id)
        .order_by(Referee.display_order)
    ).all()
    return profile_response(profile, referees)


@app.put("/profile", response_model=ApplicantProfileResponse)
def save_profile(
    payload: ApplicantProfilePayload,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    if len(payload.referees) > 2:
        raise HTTPException(400, "A maximum of two referees can be saved.")
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    previous_decision_facts = (profile.work_rights, profile.availability_notice) if profile else None
    profile_values = payload.model_dump(exclude={"referees"})
    if profile:
        for key, value in profile_values.items():
            setattr(profile, key, value)
        profile.updated_at = utc_now()
    else:
        profile = ApplicantProfile.model_validate(profile_values)
        profile.user_id = user_id
    session.add(profile)
    session.commit()
    session.refresh(profile)

    existing_referees = session.exec(
        select_for_user(Referee, user_id).where(Referee.profile_id == profile.id)
    ).all()
    for referee in existing_referees:
        session.delete(referee)
    for index, referee_payload in enumerate(payload.referees, start=1):
        referee = Referee(
            user_id=user_id,
            profile_id=profile.id,
            display_order=index,
            **referee_payload.model_dump(),
        )
        session.add(referee)
    session.commit()
    if previous_decision_facts != (profile.work_rights, profile.availability_notice):
        invalidate_application_decisions(session, user_id)
    referees = session.exec(
        select_for_user(Referee, user_id)
        .where(Referee.profile_id == profile.id)
        .order_by(Referee.display_order)
    ).all()
    return profile_response(profile, referees)


@app.post("/resumes")
def create_resume(
    payload: ResumeCreate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    values = payload.model_dump()
    canonical, _ = normalise_resume_experiences(values.get("experiences_json") or "[]")
    if not json.loads(canonical):
        canonical = json.dumps(extract_resume_experiences(values["source_text"]), ensure_ascii=False)
    values["experiences_json"], _ = _recover_explicit_experience_periods(values["source_text"], canonical)
    values["experiences_json"] = mark_resume_risks_json(values["source_text"], values["experiences_json"])
    values["experience_exclusions_json"] = reconcile_experience_exclusions(
        values["source_text"], json.loads(values["experiences_json"]), "[]"
    )
    values["ckb_json"] = serialise_ckb(values["source_text"], values.get("experiences_json") or "[]")
    resume = Resume.model_validate(values)
    resume.user_id = user_id
    if resume_save_issue(resume):
        raise HTTPException(409, resume_save_review_detail(resume) or resume_save_issue(resume))
    session.add(resume); session.commit(); session.refresh(resume)
    invalidate_evidence_matches(session, user_id)
    profile = session.exec(select_for_user(ApplicantProfile, user_id)).first()
    return resume_save_response(resume, profile)


@app.post("/resumes/upload")
async def upload_resume(
    file: UploadFile = File(...),
    title: str = Form("Master Resume"),
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    try:
        source_text = extract_resume_text(file.filename or "resume", await file.read())
    except ValueError as error:
        raise HTTPException(400, str(error))
    experiences_json = json.dumps(extract_resume_experiences(source_text), ensure_ascii=False)
    current = session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()
    exclusions_json = reconcile_experience_exclusions(
        source_text, json.loads(experiences_json), current.experience_exclusions_json if current else "[]"
    )
    ckb_json = serialise_ckb(source_text, experiences_json, exclusions_json)
    if current:
        current.title = title.strip() or "Master Resume"
        current.source_text = source_text
        current.experiences_json = experiences_json
        current.ckb_json = ckb_json
        current.experience_exclusions_json = exclusions_json
        current.updated_at = utc_now()
        resume = current
    else:
        resume = Resume(
            user_id=user_id,
            title=title.strip() or "Master Resume",
            source_text=source_text,
            experiences_json=experiences_json,
            ckb_json=ckb_json,
            experience_exclusions_json=exclusions_json,
        )
    if resume_save_issue(resume):
        raise HTTPException(409, resume_save_review_detail(resume) or resume_save_issue(resume))
    session.add(resume); session.commit(); session.refresh(resume)
    invalidate_evidence_matches(session, user_id)
    profile = session.exec(select_for_user(ApplicantProfile, user_id)).first()
    return resume_save_response(resume, profile)


@app.get("/resumes", response_model=list[Resume])
def list_resumes(
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    return session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).all()


@app.post("/resumes/risk-scan")
def scan_resume_risks(
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    resumes = session.exec(select_for_user(Resume, user_id)).all()
    flagged = []
    for resume in resumes:
        marked = mark_resume_risks_json(resume.source_text, resume.experiences_json)
        items = json.loads(marked)
        risky = [index for index, item in enumerate(items, start=1) if item.get("needs_review")]
        if risky and marked != resume.experiences_json:
            resume.experiences_json = marked
            resume.updated_at = utc_now()
            session.add(resume)
        review_resume = resume.model_copy(update={"experiences_json": marked})
        review_experiences = resume_review_experiences(review_resume)
        excluded = [item for item in find_uncovered_experience_candidates(
            resume.source_text, items, resume_exclusions(resume)
        ) if item["status"] == "excluded_by_user"]
        if review_experiences or excluded:
            flagged.append({"resume_id": resume.id, "experiences": review_experiences, "excluded_experiences": excluded})
    session.commit()
    return {"scanned_count": len(resumes), "needs_review_count": sum(bool(item["experiences"]) for item in flagged), "resumes": flagged}


@app.patch("/resumes/{resume_id}/experience-exclusions")
def update_resume_exclusion(
    resume_id: int,
    payload: ExperienceExclusionUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    resume = get_for_user(session, Resume, resume_id, user_id)
    if not resume:
        raise HTTPException(404, "Resume not found.")
    try:
        experiences = json.loads(resume.experiences_json or "[]")
    except (TypeError, json.JSONDecodeError):
        experiences = []
    exclusions = resume_exclusions(resume)
    candidates = find_uncovered_experience_candidates(resume.source_text, experiences, exclusions)
    matching = next((item for item in candidates if item["candidate_id"] == payload.candidate_id), None)
    if payload.action == "exclude":
        already = next((item for item in exclusions if item.get("candidate_id") == payload.candidate_id), None)
        if not matching and not already:
            raise HTTPException(422, "This experience is no longer an unresolved candidate. Refresh and try again.")
        if not already:
            exclusions.append({**matching, "status": "excluded_by_user", "excluded_at": utc_now().isoformat()})
    else:
        exclusions = [item for item in exclusions if item.get("candidate_id") != payload.candidate_id]
    reconciled = reconcile_experience_exclusions(resume.source_text, experiences, json.dumps(exclusions, ensure_ascii=False))
    if reconciled != resume.experience_exclusions_json:
        resume.experience_exclusions_json = reconciled
        resume.updated_at = utc_now()
        session.add(resume); session.commit(); session.refresh(resume)
        invalidate_evidence_matches(session, user_id)
    current_exclusions = resume_exclusions(resume)
    return {
        "resume": resume,
        "exclusions": current_exclusions,
        "candidates": find_uncovered_experience_candidates(resume.source_text, experiences, current_exclusions),
    }


@app.get("/resumes/{resume_id}/content-check", response_model=ResumeContentCheckResponse)
def check_resume_content(
    resume_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    resume = get_for_user(session, Resume, resume_id, user_id)
    if not resume:
        raise HTTPException(404, "Resume not found.")
    profile = session.exec(select_for_user(ApplicantProfile, user_id)).first()
    return build_resume_content_check(resume, profile)


@app.patch("/resumes/{resume_id}")
def update_resume(
    resume_id: int,
    payload: ResumeUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    resume = get_for_user(session, Resume, resume_id, user_id)
    if not resume:
        raise HTTPException(404, "Resume not found.")
    values = payload.model_dump(exclude_unset=True)
    next_source_text = values.get("source_text", resume.source_text)
    next_experiences_json = values.get("experiences_json", resume.experiences_json)
    if "source_text" in values or "experiences_json" in values:
        canonical, _ = normalise_resume_experiences(next_experiences_json)
        if not json.loads(canonical):
            canonical = json.dumps(extract_resume_experiences(next_source_text), ensure_ascii=False)
        next_experiences_json, _ = _recover_explicit_experience_periods(next_source_text, canonical)
        next_experiences_json = mark_resume_risks_json(next_source_text, next_experiences_json)
        proposed = resume.model_copy(update={
            "source_text": next_source_text,
            "experiences_json": next_experiences_json,
            "experience_exclusions_json": reconcile_experience_exclusions(
                next_source_text, json.loads(next_experiences_json), resume.experience_exclusions_json
            ),
        })
        if resume_save_issue(proposed):
            raise HTTPException(
                409,
                resume_save_review_detail(proposed)
                or "The Master Resume changed after this editor loaded. Refresh the page and review the latest complete Resume before saving again.",
            )
        values["experiences_json"] = next_experiences_json
        values["experience_exclusions_json"] = proposed.experience_exclusions_json
        values["ckb_json"] = serialise_ckb(
            next_source_text, next_experiences_json, proposed.experience_exclusions_json,
        )
    for key, value in values.items():
        setattr(resume, key, value)
    resume.updated_at = utc_now()
    session.add(resume); session.commit(); session.refresh(resume)
    invalidate_evidence_matches(session, user_id)
    profile = session.exec(select_for_user(ApplicantProfile, user_id)).first()
    return resume_save_response(resume, profile)


@app.post("/applications", response_model=JobApplication)
def create_application(
    payload: JobApplicationCreate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    values = payload.model_dump()
    discoveries = values.pop("discovered_sources")
    values["job_model_json"] = serialise_job_model(
        values["job_description"], values.get("selection_criteria"), values["position_title"], values["company"]
    )
    source_text = "\n".join(filter(None, (values["job_description"], values.get("selection_criteria"))))
    discovered = build_job_sources(source_text, values.get("job_url"), discoveries)
    requirements = parse_application_requirements(source_text)
    needs_sources = any(item["source_type"] in {"job_description_attachment", "application_instruction_attachment"}
                        for item in discovered) or bool(requirements["documents"]["selection_criteria"]["criteria_references"])
    if not needs_sources:
        apply_document_defaults(requirements)
    values["application_requirements_json"] = json.dumps(requirements, ensure_ascii=False)
    master_resume = session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()
    if master_resume:
        current_ckb, _ = get_or_refresh_current_ckb(session, master_resume, user_id)
        values["resume_snapshot_json"] = json.dumps(
            resume_snapshot(master_resume, json.dumps(current_ckb, ensure_ascii=False)), ensure_ascii=False
        )
    application = JobApplication.model_validate(values)
    application.user_id = user_id
    session.add(application); session.flush()
    sources = [JobSource(application_id=application.id, user_id=user_id, **source) for source in discovered]
    if needs_sources:
        rebuild_source_aware_models(application, sources)
    session.add_all(sources)
    session.commit(); session.refresh(application)
    return application


@app.put("/applications/{application_id}/resume", response_model=JobApplication)
def update_application_resume(
    application_id: int,
    payload: ApplicationResumeUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if payload.expected_snapshot != application.resume_snapshot_json:
        raise HTTPException(409, "Application materials changed. Reload before saving your changes.")
    if payload.use_latest_master == (payload.source_text is not None):
        raise HTTPException(422, "Choose the latest Master Resume or supply application resume text.")
    if payload.use_latest_master:
        resume = session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()
        if not resume or not resume.source_text.strip():
            raise HTTPException(409, "Save a usable Master Resume first.")
        integrity_issue = master_resume_integrity_issue(resume)
        if integrity_issue:
            review_detail = master_resume_review_detail(resume)
            if review_detail:
                raise HTTPException(409, review_detail)
            mismatches = master_resume_integrity_mismatches(resume)
            if mismatches:
                raise HTTPException(409, {
                    "code": "latest_master_resume_incomplete", "can_update": False,
                    "message": "The latest Master Resume still has structured employment fields that are not supported by its text: " + "; ".join(mismatches) + ". Correct the Master Resume before updating this application.",
                    "mismatches": mismatches,
                })
            raise HTTPException(409, integrity_issue)
        ckb, _ = get_or_refresh_current_ckb(session, resume, user_id)
        ckb_json = json.dumps(ckb, ensure_ascii=False)
    else:
        source = (payload.source_text or "").strip()
        if not source:
            raise HTTPException(422, "Add the resume source text for this application.")
        experiences = json.dumps(extract_resume_experiences(source), ensure_ascii=False)
        resume = Resume(title="Application Resume", source_text=source, experiences_json=experiences,
                        ckb_json=serialise_ckb(source, experiences))
        ckb_json = resume.ckb_json
    apply_resume_snapshot(application, resume, ckb_json)
    session.add(application)
    session.commit(); session.refresh(application)
    return application


@app.post("/applications/import-url", response_model=JobUrlImportResponse)
def import_application_url(
    payload: JobUrlImportRequest,
    _user_id: UUID | None = Depends(get_current_user),
):
    try:
        return JobUrlImportResponse.model_validate(import_job_url(payload.job_url))
    except ValueError as error:
        raise HTTPException(400, str(error))
    except Exception as error:
        raise HTTPException(
            400,
            "This website did not allow automatic reading. Your link is still saved in the form; paste the job details manually instead.",
        ) from error


@app.post("/applications/parse-ad", response_model=JobAdParseResponse)
def parse_application_ad(
    payload: JobAdParseRequest,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    companies = select(JobApplication.company)
    if user_id is not None:
        companies = companies.where(JobApplication.user_id == user_id)
    previous_companies = session.exec(companies).all()
    try:
        parsed = parse_job_ad_text(payload.raw_text, previous_companies)
        parsed["application_requirements"] = parse_application_requirements(payload.raw_text)
        return JobAdParseResponse.model_validate(parsed)
    except ValueError as error:
        raise HTTPException(400, str(error))


@app.get("/applications", response_model=list[JobApplication])
def list_applications(
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    return session.exec(select_for_user(JobApplication, user_id).order_by(JobApplication.updated_at.desc())).all()


@app.get("/applications/{application_id}/sources", response_model=list[JobSource])
def list_application_sources(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    if not get_for_user(session, JobApplication, application_id, user_id):
        raise HTTPException(404, "Application not found.")
    return session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application_id).order_by(JobSource.id)
    ).all()


@app.post("/applications/{application_id}/sources/acquire", response_model=list[JobSource])
def acquire_application_sources(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    sources = list(session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application_id).order_by(JobSource.id)
    ).all())
    previous_source_state = semantic_source_state(sources)
    acquire_sources(sources)
    if previous_source_state != semantic_source_state(sources):
        rebuild_source_aware_models(application, sources)
    for source in sources:
        session.add(source)
    session.add(application)
    session.commit()
    return list(session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application_id).order_by(JobSource.id)
    ).all())


@app.post("/applications/{application_id}/sources/upload", response_model=list[JobSource])
async def upload_application_source(
    application_id: int,
    file: UploadFile = File(...),
    expected_source_type: str = Form(...),
    target_source_id: str | None = Form(None),
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    allowed_types = {"job_description_attachment", "application_instruction_attachment"}
    if expected_source_type not in allowed_types:
        raise HTTPException(400, "Manual upload is supported only for job descriptions and application instruction packs.")
    sources = list(session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application_id).order_by(JobSource.id)
    ).all())
    previous_source_state = semantic_source_state(sources)
    target = next((source for source in sources if source.source_id == target_source_id), None) if target_source_id else None
    if target_source_id and not target:
        raise HTTPException(404, "Source not found.")
    if target and target.source_type != expected_source_type:
        raise HTTPException(400, "The selected source cannot be fulfilled by this upload.")
    payload = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "The source file is larger than 10 MB.")
    filename = (file.filename or "uploaded-source").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    try:
        extracted = process_uploaded_document(filename, file.content_type or "", payload)
    except Exception as error:
        raise HTTPException(400, str(error)) from error
    duplicate = next((source for source in sources if source is not target and source.content_sha256 == extracted["content_sha256"] and source.extracted_text), None)
    primary = next((source for source in sources if source.source_type == "primary_advertisement"), None)
    if not target:
        target = JobSource(
            application_id=application_id,
            user_id=user_id,
            source_id=str(uuid4()),
            source_type=expected_source_type,
            title="Job description" if expected_source_type == "job_description_attachment" else "Application information pack",
            label=filename,
            discovered_from_source_id=primary.source_id if primary else None,
            discovered_from_url=application.job_url,
            acquisition_status="uploaded",
            extraction_status="not_attempted",
            classification_confidence="high",
            classification_reasons_json=json.dumps(["manual upload"]),
        )
    target.acquisition_status = "uploaded"
    target.filename = extracted["filename"]
    target.content_type = extracted["content_type"]
    target.content_sha256 = extracted["content_sha256"]
    target.extraction_status = "not_applicable" if duplicate else extracted["extraction_status"]
    target.extracted_text = "" if duplicate else extracted["extracted_text"]
    target.warnings_json = json.dumps([f"Duplicate content of source {duplicate.source_id}; extraction was not duplicated."]) if duplicate else extracted["warnings_json"]
    target.updated_at = utc_now()
    if target not in sources:
        sources.append(target)
    if previous_source_state != semantic_source_state(sources):
        rebuild_source_aware_models(application, sources)
    session.add(target); session.add(application); session.commit()
    return list(session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application_id).order_by(JobSource.id)
    ).all())


@app.get("/applications/{application_id}/application-requirements", response_model=ApplicationRequirementsResponse)
def get_application_requirements(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    return ApplicationRequirementsResponse(
        application_id=application.id,
        requirements=load_application_requirements(
            application.application_requirements_json, application.selection_criteria
        ),
    )


@app.patch("/applications/{application_id}/application-requirements", response_model=ApplicationRequirementsResponse)
def update_application_requirements(
    application_id: int,
    payload: ApplicationRequirementsUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    current = load_application_requirements(
        application.application_requirements_json, application.selection_criteria
    )
    try:
        if payload.action == "confirm":
            if payload.documents is not None or payload.additional_documents is not None:
                raise ValueError("Confirm does not accept requirement corrections.")
            updated = confirm_application_requirements(current)
        else:
            if payload.documents is None:
                raise ValueError("Correct requires a complete documents object.")
            updated = correct_application_requirements(
                current,
                payload.documents,
                payload.additional_documents if payload.additional_documents is not None else current["additional_documents"],
            )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    application.application_requirements_json = json.dumps(updated, ensure_ascii=False)
    application.application_decision_json = "{}"
    application.selection_plan_json = "{}"
    application.selection_confirmations_json = "[]"
    require_current_generation_contract(application)
    application.updated_at = utc_now()
    session.add(application)
    session.commit()
    return ApplicationRequirementsResponse(application_id=application.id, requirements=updated)


@app.get("/applications/{application_id}/decision")
def get_application_decision(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    master_resume = application_master_resume(session, application, user_id, auto_update_pristine=True)
    if not master_resume:
        raise HTTPException(400, "Create a Master Resume first.")
    require_current_resume_snapshot(session, application, user_id)
    integrity_issue = master_resume_integrity_issue(master_resume)
    if integrity_issue:
        raise HTTPException(409, stale_resume_snapshot_detail(session, application, user_id)
                            or master_resume_review_detail(master_resume) or integrity_issue)
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    ckb, _ = application_ckb(session, application, master_resume, user_id)
    decision = json.loads(application.application_decision_json or "{}")
    inputs = decision_inputs(
        json.loads(application.job_model_json or "{}"),
        load_application_requirements(application.application_requirements_json, application.selection_criteria),
        ckb,
        profile,
    )
    return {"decision": decision, "current": decision_is_current(decision, inputs)}


@app.post("/applications/{application_id}/decision")
def diagnose_application(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    run_id = str(uuid4())
    reset_evidence_match_run_telemetry()
    started = perf_counter()
    status = "failed"
    failure_category = None
    contract = configured_evidence_match_contract()
    match_max_tokens = evidence_match_max_tokens(contract)
    application = get_for_user(session, JobApplication, application_id, user_id)
    master_resume = application_master_resume(session, application, user_id, auto_update_pristine=True) if application else None
    if not application or not master_resume:
        raise HTTPException(400, "Create a Master Resume and job application first.")
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    try:
        decision = prepare_application_decision(session, application, master_resume, profile, user_id, run_id)
    except (EvidenceMatchDiagnosticError, EvidenceMatchCompletenessError) as error:
        failure_category = error.diagnostic_category
        code, detail = evidence_error_detail(error, run_id)
        raise HTTPException(code, detail=detail) from error
    except (RuntimeError, ValueError, json.JSONDecodeError) as error:
        failure_category = "input_error"
        raise HTTPException(400, str(error)) from error
    except AIServiceError as error:
        failure_category = "ai_service_error"
        raise HTTPException(502, str(error)) from error
    else:
        status = "complete"
        session.add(application); session.commit()
        return decision
    finally:
        try:
            job_model = json.loads(application.job_model_json or "{}")
            if not isinstance(job_model, dict):
                job_model = {}
            criteria = job_model.get("criteria") or []
            elapsed_ms = round((perf_counter() - started) * 1000)
            safe_evidence_log({
                "event": "application_diagnosis_complete", "run_id": run_id,
                "application_id": application_id, "criterion_count": len(criteria),
                "status": status, "failure_category": failure_category,
                "duration_ms": elapsed_ms, "elapsed_ms": elapsed_ms,
                "contract": contract, "max_tokens": match_max_tokens,
                **evidence_match_run_telemetry(),
            })
        except Exception:
            pass


@app.post("/applications/{application_id}/decision/confirm")
def confirm_application_decision(
    application_id: int,
    payload: ApplicationDecisionConfirmation,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    master_resume = application_master_resume(session, application, user_id) if application else None
    if not application or not master_resume:
        raise HTTPException(400, "Create a Master Resume and job application first.")
    application_ckb(session, application, master_resume, user_id)
    current = json.loads(application.application_decision_json or "{}")
    question = next((item for item in current.get("questions") or [] if item.get("question_id") == payload.question_id), None)
    if not question:
        raise HTTPException(422, "Decision question not found. Run diagnosis again.")
    question.update(
        answer=payload.answer,
        provenance="user_confirmed",
        answered_at=datetime.utcnow().isoformat(),
    )
    application.application_decision_json = json.dumps(current, ensure_ascii=False)
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    decision = prepare_application_decision(session, application, master_resume, profile, user_id)
    session.add(application); session.commit()
    return decision


@app.patch("/applications/{application_id}", response_model=JobApplication)
def update_application(
    application_id: int,
    payload: JobApplicationUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    values = payload.model_dump(exclude_unset=True)
    old_job_description = application.job_description
    old_selection_criteria = application.selection_criteria
    for required_field in ("company", "position_title", "job_description"):
        if required_field in values and not str(values[required_field] or "").strip():
            raise HTTPException(400, f"{required_field.replace('_', ' ').title()} cannot be blank.")
    for key, value in values.items():
        if key in {"job_url", "selection_criteria", "submission_reference"} and isinstance(value, str) and not value.strip():
            value = None
        setattr(application, key, value.strip() if isinstance(value, str) else value)
    if any(key in values for key in {"company", "position_title", "job_description", "selection_criteria"}):
        application.job_model_json = serialise_job_model(
            application.job_description, application.selection_criteria, application.position_title, application.company
        )
        application.evidence_matches_json = "{}"
        application.application_decision_json = "{}"
        application.selection_plan_json = "{}"
        application.selection_confirmations_json = "[]"
        require_current_generation_contract(application)
    if requirements_source_changed(
        old_job_description,
        old_selection_criteria,
        application.job_description,
        application.selection_criteria,
    ):
        source_text = "\n".join(filter(None, (application.job_description, application.selection_criteria)))
        sources = list(session.exec(select_for_user(JobSource, user_id).where(
            JobSource.application_id == application.id,
        )).all())
        primary = next((item for item in sources if item.source_type == "primary_advertisement"), None)
        if primary:
            primary.extracted_text = source_text
            primary.content_sha256 = sha256(source_text.encode()).hexdigest()
            primary.updated_at = utc_now()
            session.add(primary)
        for item in build_job_sources(source_text, application.job_url):
            if any(source.source_type == item["source_type"] for source in sources):
                continue
            if primary:
                item["discovered_from_source_id"] = primary.source_id
            source = JobSource(application_id=application.id, user_id=user_id, **item)
            session.add(source)
            sources.append(source)
            if source.source_type == "primary_advertisement":
                primary = source
        requirements = parse_application_requirements(source_text)
        if any(item.source_type in {"job_description_attachment", "application_instruction_attachment"} for item in sources) or requirements["documents"]["selection_criteria"]["criteria_references"]:
            rebuild_source_aware_models(application, sources)
        else:
            previous = load_application_requirements(application.application_requirements_json, old_selection_criteria)
            application.application_requirements_json = json.dumps(apply_document_defaults(requirements, previous), ensure_ascii=False)
    application.updated_at = utc_now()
    session.add(application)
    session.commit()
    session.refresh(application)
    return application


@app.patch("/applications/{application_id}/submission", response_model=JobApplication)
def record_application_submission(
    application_id: int,
    payload: JobApplicationSubmissionUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if application.status not in {"ready_to_apply", "applied"}:
        raise HTTPException(409, "Prepare the application and complete the release checklist before marking it Applied.")
    first_submission = application.status != "applied"
    had_submission = application.submitted_at is not None
    reference = (payload.submission_reference or "").strip() or None
    application.status = "applied"
    application.submission_reference = reference
    application.submitted_at = payload.submitted_at or utc_now()
    application.updated_at = utc_now()
    if first_submission and not had_submission:
        capture_first_submission(session, application, user_id)
    session.add(application)
    session.commit()
    session.refresh(application)
    return application


@app.patch("/applications/{application_id}/status", response_model=JobApplication)
def update_application_status(
    application_id: int,
    payload: JobApplicationStatusUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if payload.status == "applied" and application.status != "ready_to_apply":
        raise HTTPException(409, "Prepare the application before marking it Applied.")
    if payload.status == "ready_to_apply":
        state = load_release_state(application.release_state_json)
        ats = state.get("ats") or {}
        result = release_checklist(
            application_id, str(ats.get("format") or "docx"), str(ats.get("template") or "classic"), session, user_id,
        )
        if not result["ready"]:
            raise HTTPException(409, {"message": "Complete the release checklist before marking this application Ready.", "checklist": result})
    first_submission = payload.status == "applied" and application.status != "applied"
    had_submission = application.submitted_at is not None
    application.status = payload.status
    if payload.status == "applied" and not application.submitted_at:
        application.submitted_at = utc_now()
    application.updated_at = utc_now()
    if first_submission and not had_submission:
        capture_first_submission(session, application, user_id)
    session.add(application)
    session.commit()
    session.refresh(application)
    return application


@app.patch("/applications/{application_id}/archive", response_model=JobApplication)
def update_application_archive(
    application_id: int,
    payload: JobApplicationArchiveUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    application.archived_at = utc_now() if payload.action == "archive" else None
    application.updated_at = utc_now()
    session.add(application)
    session.commit()
    session.refresh(application)
    return application


@app.delete("/applications/{application_id}", status_code=204)
def delete_draft_application(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if application.status != "draft":
        raise HTTPException(409, "Only Draft applications can be deleted. Archive Ready or Applied applications instead.")
    delete_application_records(session, application)


def delete_application_records(session: Session, application: JobApplication) -> None:
    for model in (JobSource, GeneratedDocument, GenerationUsage):
        session.exec(delete(model).where(model.application_id == application.id))
    session.delete(application)
    session.commit()


@app.delete("/applications/{application_id}/permanent", status_code=204)
def permanently_delete_archived_application(
    application_id: int,
    payload: JobApplicationPermanentDelete,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if not application.archived_at:
        raise HTTPException(409, "Archive this application before permanently deleting it.")
    if payload.position_title.strip() != application.position_title.strip():
        raise HTTPException(422, "Enter the exact position title to permanently delete this application.")
    delete_application_records(session, application)


@app.get("/applications/{application_id}/outcome")
def get_application_outcome(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    return load_outcome(application.outcome_json)


@app.post("/applications/{application_id}/outcome/events")
def add_application_outcome_event(
    application_id: int, payload: OutcomeEventCreate,
    session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if not application.submitted_at:
        raise HTTPException(409, "Mark the application as submitted before recording an outcome.")
    outcome = load_outcome(application.outcome_json)
    event = outcome_event(**payload.model_dump())
    outcome = set_events(outcome, [*outcome["events"], event])
    application.outcome_json = json.dumps(outcome, ensure_ascii=False)
    application.updated_at = utc_now()
    session.add(application); session.commit()
    return outcome


@app.put("/applications/{application_id}/outcome/events/{event_id}")
def correct_application_outcome_event(
    application_id: int, event_id: str, payload: OutcomeEventUpdate,
    session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    outcome = load_outcome(application.outcome_json)
    index = next((index for index, item in enumerate(outcome["events"]) if item.get("event_id") == event_id), None)
    if index is None:
        raise HTTPException(404, "Outcome event not found.")
    events = list(outcome["events"])
    events[index] = outcome_event(**payload.model_dump(), event_id=event_id)
    outcome = set_events(outcome, events)
    application.outcome_json = json.dumps(outcome, ensure_ascii=False)
    application.updated_at = utc_now()
    session.add(application); session.commit()
    return outcome


@app.delete("/applications/{application_id}/outcome/events/{event_id}")
def remove_application_outcome_event(
    application_id: int, event_id: str,
    session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    outcome = load_outcome(application.outcome_json)
    events = [item for item in outcome["events"] if item.get("event_id") != event_id]
    if len(events) == len(outcome["events"]):
        raise HTTPException(404, "Outcome event not found.")
    outcome = set_events(outcome, events)
    application.outcome_json = json.dumps(outcome, ensure_ascii=False)
    application.updated_at = utc_now()
    session.add(application); session.commit()
    return outcome


@app.patch("/applications/{application_id}/outcome/exclusion")
def set_application_outcome_exclusion(
    application_id: int, payload: OutcomeLearningExclusion,
    session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    outcome = load_outcome(application.outcome_json)
    outcome["excluded_from_learning"] = payload.excluded_from_learning
    errors = validate_outcome(outcome)
    if errors:
        raise HTTPException(409, errors[0])
    application.outcome_json = json.dumps(outcome, ensure_ascii=False)
    application.updated_at = utc_now()
    session.add(application); session.commit()
    return outcome


@app.get("/applications/{application_id}/outcome-learning")
def get_application_outcome_learning(
    application_id: int,
    session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    resume = session.exec(select_for_user(Resume, user_id).order_by(Resume.updated_at.desc())).first()
    applications = session.exec(select_for_user(JobApplication, user_id)).all()
    return build_outcome_signals(
        applications, application.id, profile.country if profile else None, application.position_title,
        json.loads((resume.ckb_json if resume else "[]") or "[]"),
    )


def saved_document_review(document: GeneratedDocument) -> dict:
    review = json.loads(document.reviewer_json or "{}")
    trace = load_release_state(document.trace_json)
    inputs = trace.get("inputs") or {}
    ckb = inputs.get("ckb") if isinstance(inputs, dict) else []
    return normalise_saved_review(review, content=document.content,
                                  ckb=ckb if isinstance(ckb, list) else [],
                                  plan=load_release_state(document.structured_content_json) if document.document_type == "tailored_resume" else {})


@app.get("/applications/{application_id}/documents", response_model=list[GeneratedDocument])
def list_generated_documents(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    current = current_required_documents(session, application, user_id)
    presented = []
    for document in current.values():
        try:
            reviewer = saved_document_review(document)
        except (ValueError, TypeError, AttributeError):
            reviewer = {"status": "pending", "results": [], "message": "The saved review could not be read. Retry review."}
        view = copy(document)
        view.reviewer_json = json.dumps(reviewer, ensure_ascii=False)
        presented.append(view)
    return sorted(presented, key=lambda document: as_utc(document.created_at), reverse=True)


@app.get("/applications/{application_id}/document-history")
def document_history(application_id: int, session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user)):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    resume = application_master_resume(session, application, user_id)
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    current_input = generation_inputs_fingerprint(application, resume, profile) if resume else ""
    documents = session.exec(select_for_user(GeneratedDocument, user_id).where(GeneratedDocument.application_id == application_id).order_by(GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc())).all()
    result = []
    for document in documents:
        try:
            review = saved_document_review(document)
        except (ValueError, TypeError, AttributeError):
            review = {"status": "pending"}
        state = "outdated" if not current_input or not document_is_current(document, current_input, True) else "pending" if review.get("status") not in {"pass", "fail"} else "needs_improvement" if review.get("status") == "fail" else "usable"
        result.append({**document.model_dump(), "quality_state": state})
    return result


@app.get("/applications/{application_id}/quality-check", response_model=QualityCheckResponse)
def quality_check(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    application_master_resume(session, application, user_id, auto_update_pristine=True)
    require_current_resume_snapshot(session, application, user_id)
    latest = latest_application_documents(session, application_id, user_id)

    issues: list[QualityCheckIssue] = []
    requirements = load_application_requirements(
        application.application_requirements_json, application.selection_criteria
    )
    required = required_generated_documents(requirements)
    if requirements.get("review_status") == "needs_confirmation":
        issues.append(QualityCheckIssue(
            severity="advisory", code="application_requirements_confirmation_required",
            message="Confirm the employer's application requirements before finalising the application pack.",
        ))
    if requirements.get("completeness") == "incomplete":
        issues.append(QualityCheckIssue(
            severity="error", code="employer_requirements_incomplete",
            message="The employer/JDF requirements are unresolved. Acquire or confirm the referenced source before finalising the application pack.",
        ))
    if material_requirements_unknown(requirements):
        issues.append(QualityCheckIssue(
            severity="error", code="application_requirements_unknown",
            message="Resolve the unknown document requirements and formats before finalising the application pack.",
        ))
    unresolved_sources = session.exec(
        select_for_user(JobSource, user_id).where(JobSource.application_id == application_id)
    ).all()
    if any(
        source.source_type in {"job_description_attachment", "application_instruction_attachment"}
        and source.extraction_status not in {"extracted", "not_applicable"}
        for source in unresolved_sources
    ):
        issues.append(QualityCheckIssue(
            severity="error", code="employer_source_unresolved",
            message="A referenced employer/JDF source has not been acquired and extracted.",
        ))

    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    master_resume = application_master_resume(session, application, user_id)
    if master_resume:
        integrity_issue = master_resume_integrity_issue(master_resume)
        if integrity_issue:
            issues.append(QualityCheckIssue(
                severity="error", code="master_resume_incomplete", message=integrity_issue,
                document_type="tailored_resume",
            ))
    current_ckb, _ = application_ckb(session, application, master_resume, user_id) if master_resume else ([], "reused_current")
    aggregate = aggregate_experience(current_ckb)
    if profile_missing_fields(profile):
        issues.append(QualityCheckIssue(severity="error", code="canonical_profile_incomplete",
            message="Complete and confirm your applicant name, email and phone before finalising documents."))
    current_documents = current_required_documents(session, application, user_id, master_resume, profile)
    decision = json.loads(application.application_decision_json or "{}")
    decision_current = False
    if master_resume:
        try:
            decision_current = decision_is_current(decision, decision_inputs(
                json.loads(application.job_model_json or "{}"), requirements,
                current_ckb, profile,
            ))
        except json.JSONDecodeError:
            decision_current = False
    if not decision:
        issues.append(QualityCheckIssue(
            severity="error", code="application_decision_required",
            message="Diagnose the application before finalising the application pack.",
        ))
    elif not decision_current:
        issues.append(QualityCheckIssue(
            severity="error", code="application_decision_stale",
            message="The application diagnosis is no longer current. Diagnose the application again.",
        ))
    elif (
        decision.get("status") != "ready"
        or any(item.get("material") and item.get("answer") is None for item in decision.get("questions") or [])
        or any(item.get("hard_gate_status") == "unverified" for item in decision.get("requirements") or [])
        or any(item.get("hard_gate_status") == "fail" for item in decision.get("requirements") or [])
    ):
        hard_gate_failed = decision.get("status") == "blocked" or any(
            item.get("hard_gate_status") == "fail" for item in decision.get("requirements") or []
        )
        code = "application_hard_gate_failed" if hard_gate_failed else "application_decision_not_ready"
        issues.append(QualityCheckIssue(
            severity="error", code=code,
            message="Resolve the application diagnosis and its material questions before finalising the application pack.",
        ))
    for document_type in required:
        if document_type not in latest:
            issues.append(QualityCheckIssue(
                severity="error",
                code="missing_document",
                message=f"Generate the {document_type.replace('_', ' ')} before applying.",
                document_type=document_type,
            ))
        elif document_type not in current_documents:
            issues.append(QualityCheckIssue(
                severity="error", code="stale_generated_document",
                message=f"Regenerate the {document_type.replace('_', ' ')} from the current job and applicant information.",
                document_type=document_type,
            ))
    content_to_check = {key: value.content for key, value in current_documents.items()}
    for document_type in required:
        document = current_documents.get(document_type)
        if not document:
            continue
        if document_type == "tailored_resume":
            try:
                resume_validation = validate_resume_content(
                    document.content,
                    json.loads(document.structured_content_json or "{}"),
                    json.loads(document.used_experiences_json or "[]"),
                )
            except (TypeError, json.JSONDecodeError):
                resume_validation = {"issues": [{
                    "code": "invalid_resume_plan",
                    "message": "The current Resume integrity information is invalid. Regenerate the Resume before applying.",
                }]}
            for validation_issue in resume_validation["issues"]:
                if not validation_issue.get("blocks_release", True):
                    continue
                issues.append(QualityCheckIssue(
                    severity="error",
                    code=str(validation_issue.get("code") or "resume_integrity_failed"),
                    message=str(validation_issue.get("message") or "The current Resume failed its integrity check. Regenerate it before applying."),
                    document_type="tailored_resume",
                ))
        try:
            reviewer_status = saved_document_review(document).get("status")
        except (ValueError, TypeError, AttributeError):
            reviewer_status = None
        if reviewer_status not in {"pass", "fail"}:
            issues.append(QualityCheckIssue(
                severity="error", code="document_review_required",
                message=f"Review the current {document_type.replace('_', ' ')} before finalising the application pack.",
                document_type=document_type,
            ))
        for evidence_issue in document_evidence_issues(
            document_type, document.structured_content_json, document.used_experiences_json
        ):
            issues.append(QualityCheckIssue(
                severity="error", document_type=document_type, **evidence_issue,
            ))
    for reviewed_type in required:
        reviewed_document = current_documents.get(reviewed_type)
        if not reviewed_document or (reviewed_document.reviewer_json or "{}").strip() in {"", "{}"}:
            continue
        try:
            reviewer = saved_document_review(reviewed_document)
        except (ValueError, TypeError, AttributeError):
            reviewer = {"status": "pending", "results": []}
            issues.append(QualityCheckIssue(
                severity="error", code="document_review_required",
                message=f"Review the current {reviewed_type.replace('_', ' ')} before finalising the application pack.",
                document_type=reviewed_type,
            ))
        if reviewer.get("status") in {"pass", "fail"}:
            if reviewed_type in {"tailored_resume", "cover_letter", "selection_criteria"} and reviewer.get("generation_status") == "needs_ckb_update":
                remaining = reviewer.get("remaining_issues") or []
                claims = [str(item.get("claim") or "").strip() for item in remaining if item.get("claim")]
                summary = ", ".join(claims[:5])
                document_label = reviewed_type.replace("_", " ").title()
                message = f"The {document_label} needs additional source information before it can be finalised."
                if summary:
                    message = f"The {document_label} could not support a few requested details. Add or confirm the source information for: {summary}."
                issue_code = "resume_needs_ckb_update" if reviewed_type == "tailored_resume" else f"{reviewed_type}_needs_ckb_update"
                issues.append(QualityCheckIssue(
                    severity="error", code=issue_code, message=message,
                    document_type=reviewed_type,
                ))
                continue
            reviewer_issues = [
                issue
                for result in reviewer.get("results") or []
                for issue in result.get("issues") or []
            ]
            if reviewer_issues:
                for issue in reviewer_issues:
                    issues.append(QualityCheckIssue(
                        severity="advisory" if issue.get("severity") == "advisory" else "warning" if issue.get("display_level") == "warning" else "error",
                        code=f"reviewer_{issue.get('type', 'finding')}",
                        message=str(issue.get("description") or f"The {reviewed_type.replace('_', ' ').title()} Reviewer found a material issue."),
                        document_type=reviewed_type,
                        blocks_release=bool(issue.get("blocks_release")),
                        location=issue.get("location"), evidence=issue.get("evidence"),
                    ))
            elif reviewer.get("status") == "fail":
                issues.append(QualityCheckIssue(
                    severity="error", code="reviewer_failed",
                    message=f"The {reviewed_type.replace('_', ' ').title()} Reviewer did not pass this document. Regenerate or review it manually.",
                    document_type=reviewed_type,
                ))
    cover = content_to_check.get("cover_letter", "")
    tailored_resume = content_to_check.get("tailored_resume", "")
    role_title = application.position_title.split(" - ", 1)[0].strip()
    if cover and role_title.lower() not in cover.lower():
        issues.append(QualityCheckIssue(
            severity="error",
            code="position_title_mismatch",
            message="The cover letter does not contain the current position title. Check for an old or incorrect job title.",
            document_type="cover_letter",
        ))
    advertised_company = application.company.strip()
    if cover and advertised_company and not organisation_is_named(advertised_company, cover):
        issues.append(QualityCheckIssue(
            severity="warning",
            code="advertised_company_missing",
            message="The advertised organisation is not named in the cover letter. Confirm whether it is a recruiter and whether another organisation is the actual employer or client.",
            document_type="cover_letter",
        ))

    current_job_context = "\n".join((application.job_description, application.job_model_json or "{}"))
    applicant_evidence_context = (
        "\n".join((master_resume.source_text, master_resume.ckb_json or "[]"))
        if master_resume else ""
    )
    identities = select(JobApplication.company, JobApplication.position_title).where(JobApplication.id != application_id)
    if user_id is not None:
        identities = identities.where(JobApplication.user_id == user_id)
    other_applications = session.exec(identities).all()
    for document_type in ("cover_letter", "selection_criteria"):
        content = content_to_check.get(document_type, "")
        if not content:
            continue
        for company, position_title in other_applications:
            other_company = (company or "").strip()
            other_title = (position_title or "").split(" - ", 1)[0].strip()
            if (
                not other_company
                or not other_title
                or not _strong_organisation_identity(other_company)
                or organisations_are_equivalent(other_company, advertised_company)
            ):
                continue
            pair_is_named = (
                _organisation_identity_is_named(other_company, content)
                and _identity_phrase_is_named(other_title, content)
            )
            if not pair_is_named:
                continue
            pair_is_current_job_context = (
                _organisation_identity_is_named(other_company, current_job_context)
                and _identity_phrase_is_named(other_title, current_job_context)
            )
            pair_is_applicant_evidence = (
                _organisation_identity_is_named(other_company, applicant_evidence_context)
                and _identity_phrase_is_named(other_title, applicant_evidence_context)
            )
            if pair_is_current_job_context or pair_is_applicant_evidence:
                continue
            issues.append(QualityCheckIssue(
                severity="error",
                code="cross_application_content_leak",
                message=(
                    f"This {document_type.replace('_', ' ')} contains the organisation and position identity "
                    f"from another saved application ({other_company} — {other_title}). Check that content was "
                    "not carried over from that application."
                ),
                document_type=document_type,
            ))
            break

    placeholders = ("[your name]", "[current date]", "[date]", "[company name]", "[hiring manager]")
    cliches = (
        "i am confident", "i am excited", "i am writing to express my interest", "i am writing to apply",
        "i am comfortable learning", "adapt quickly", "learn quickly",
        "proven track record", "dynamic professional", "passionate about",
        "leverage my skills", "well placed",
    )
    self_deprecating_phrases = (
        "although i have not", "while i have not", "even though i have not",
        "despite not having", "despite lacking", "i lack", "i currently lack",
        "i do not have direct experience", "i do not have experience in",
        "i have limited experience in", "i have no direct experience",
    )
    american_spellings = ("organized", "organization", "prioritize", "behavior", "labor")
    unsupported_comparisons = (
        "comparable in value", "comparable in scale", "comparable in complexity",
        "value and complexity comparable", "equivalent in scale", "similar in scale",
    )
    for document_type, content in content_to_check.items():
        lowered = content.lower()
        for finding in delivery_issues(content, document_type, profile, aggregate, current_ckb):
            issues.append(QualityCheckIssue(severity="error", code=finding["code"],
                message=finding["message"] + (" " + finding["location"] if finding["location"] else ""), document_type=document_type))
        if any(placeholder in lowered for placeholder in placeholders):
            issues.append(QualityCheckIssue(
                severity="error",
                code="placeholder_text",
                message="Unresolved placeholder text remains in this document.",
                document_type=document_type,
            ))
        found_cliches = [phrase for phrase in cliches if phrase in lowered]
        if found_cliches:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="generic_ai_wording",
                message=f"Generic wording detected ({', '.join(found_cliches[:3])}). Replace it with direct evidence where practical.",
                document_type=document_type,
            ))
        found_self_deprecating = (
            [phrase for phrase in self_deprecating_phrases if phrase in lowered]
            if document_type in {"cover_letter", "selection_criteria"} else []
        )
        if found_self_deprecating:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="self_deprecating_wording",
                message=(
                    "The document foregrounds an evidence gap in the applicant's own voice "
                    f"({', '.join(found_self_deprecating[:2])}). State the supported transferable evidence "
                    "positively without implying direct experience."
                ),
                document_type=document_type,
            ))
        found_us_spellings = [word for word in american_spellings if re.search(rf"\b{word}\b", lowered)]
        if found_us_spellings:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="american_spelling",
                message=f"Check Australian spelling for: {', '.join(found_us_spellings)}.",
                document_type=document_type,
            ))
        found_comparisons = [phrase for phrase in unsupported_comparisons if phrase in lowered]
        if found_comparisons:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="unsupported_project_comparison",
                message="The document compares project value, scale or complexity. Keep this only when both the resume and job advertisement provide facts supporting the comparison.",
                document_type=document_type,
            ))
        if "translate directly to managing" in lowered or "directly transferable to managing" in lowered:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="jd_duty_as_experience",
                message="A job requirement may be presented as direct experience. Rephrase it as transferable capability unless the Master Resume confirms the duty.",
                document_type=document_type,
            ))
        for finding in availability_issues(content, profile.availability_notice if profile else "not_specified"):
            issues.append(QualityCheckIssue(
                severity="error", code=finding["type"],
                message=finding["description"] + " " + finding["recommended_action"],
                document_type=document_type,
            ))
        for code, message in find_writing_quality_issues(content):
            issues.append(QualityCheckIssue(
                severity="warning",
                code=code,
                message=message,
                document_type=document_type,
            ))

    if profile:
        for document_type in ("tailored_resume", "cover_letter"):
            content = content_to_check.get(document_type, "")
            profile_phone = "".join(character for character in profile.phone if character.isdigit())
            document_phone_text = "".join(character for character in content if character.isdigit())
            phone_variants = {profile_phone}
            if profile_phone.startswith("61"):
                phone_variants.add("0" + profile_phone[2:])
            elif profile_phone.startswith("0"):
                phone_variants.add("61" + profile_phone[1:])
            phone_found = bool(profile_phone) and any(value in document_phone_text for value in phone_variants)
            full_name = f"{profile.first_name} {profile.last_name}".strip()
            if content and full_name and full_name.lower() not in content.lower():
                issues.append(QualityCheckIssue(
                    severity="error",
                    code="name_mismatch",
                    message="The saved applicant name is missing from this document.",
                    document_type=document_type,
                ))
            if content and not phone_found:
                issues.append(QualityCheckIssue(
                    severity="error",
                    code="phone_mismatch",
                    message="The saved profile phone number is missing from this document.",
                    document_type=document_type,
                ))
            if content and profile.email.lower() not in content.lower():
                issues.append(QualityCheckIssue(
                    severity="error",
                    code="email_mismatch",
                    message="The saved profile email is missing from this document.",
                    document_type=document_type,
                ))
    else:
        issues.append(QualityCheckIssue(
            severity="warning",
            code="profile_missing",
            message="Save an Applicant Profile to check contact details automatically.",
        ))

    if cover:
        lowered_cover = cover.lower()
        speculative_relationships = (
            "may be coordinating this recruitment on behalf of",
            "may be recruiting on behalf of",
            "may be acting on behalf of",
            "whichever entity manages the process",
        )
        relationship_evidence = ("on behalf of", "our client", "recruitment agency", "recruitment company")
        relationship_is_explicit = any(phrase in application.job_description.lower() for phrase in relationship_evidence)
        if not relationship_is_explicit and any(phrase in lowered_cover for phrase in speculative_relationships):
            issues.append(QualityCheckIssue(
                severity="warning",
                code="speculative_employer_relationship",
                message="The cover letter speculates about a recruiter, client or employer relationship. Remove it unless the job advertisement states that relationship explicitly.",
                document_type="cover_letter",
            ))
        generic_salutations = ("dear hiring manager", "dear recruitment team", "dear sir or madam")
        if any(salutation in lowered_cover for salutation in generic_salutations) and "yours sincerely" in lowered_cover:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="salutation_signoff_mismatch",
                message="A generic salutation should normally close with 'Yours faithfully' rather than 'Yours sincerely'.",
                document_type="cover_letter",
            ))
        word_count = len(cover.split())
        if word_count < 220:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="cover_letter_short",
                message=f"The cover letter has about {word_count} words and may not provide enough role-specific evidence.",
                document_type="cover_letter",
            ))
        elif word_count > 600:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="cover_letter_length",
                message=f"The cover letter has about {word_count} words and may be longer than a concise one-page letter.",
                document_type="cover_letter",
            ))

    if tailored_resume:
        required_resume_headings = ("professional summary", "key skills", "work experience")
        missing_resume_headings = [
            heading for heading in required_resume_headings
            if not re.search(rf"(?im)^\s*#*\s*{re.escape(heading)}\s*$", tailored_resume)
        ]
        if missing_resume_headings:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="resume_structure",
                message=f"The CV is missing standard sections: {', '.join(missing_resume_headings)}.",
                document_type="tailored_resume",
            ))
        resume_word_count = len(tailored_resume.split())
        if resume_word_count > 900:
            issues.append(QualityCheckIssue(
                severity="warning",
                code="resume_length",
                message=f"The CV has about {resume_word_count} words and may run beyond two pages.",
                document_type="tailored_resume",
            ))

    unique_issues = {}
    for issue in issues:
        issue.blocks_release = issue.blocks_release or issue.severity == "error"
        key = (issue.document_type, issue.code, " ".join(issue.message.split()).casefold(), issue.location, issue.evidence)
        previous = unique_issues.get(key)
        if previous is None or (issue.blocks_release and not previous.blocks_release):
            unique_issues[key] = issue
    issues = list(unique_issues.values())
    return QualityCheckResponse(
        ready=not any(issue.blocks_release for issue in issues),
        issues=issues,
        checked_documents=sorted(content_to_check),
    )


@app.post("/applications/{application_id}/release-confirmation")
def confirm_release_details(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    if not application:
        raise HTTPException(404, "Application not found.")
    if profile_missing_fields(profile) or not application.company.strip() or not application.position_title.strip():
        raise HTTPException(409, "Complete the applicant, job and contact details before confirming them.")
    state = load_release_state(application.release_state_json)
    state["schema_version"] = "1.0"
    state["details_confirmation"] = {"fingerprint": details_fingerprint(application, profile)}
    application.release_state_json = json.dumps(state, ensure_ascii=False)
    session.add(application); session.commit()
    return {"confirmed": True}


@app.get("/applications/{application_id}/release-checklist")
def release_checklist(
    application_id: int,
    format: str = Query(default="docx", pattern="^(docx|pdf)$"),
    template: str = Query(default="classic", pattern="^(classic|modern|traditional|career_modern)$"),
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    required = required_generated_documents(requirements)
    latest = current_required_documents(session, application, user_id, profile=profile)
    final = quality_check(application_id, session, user_id)
    state = load_release_state(application.release_state_json)
    details_current = (state.get("details_confirmation") or {}).get("fingerprint") == details_fingerprint(application, profile)
    pack_key = pack_fingerprint(application, profile, {key: value for key, value in latest.items() if key in required})
    stored_pack = (state.get("pack_review") or {}).get("result") or {}
    pack_current = pack_review_is_current(state, pack_key)
    resume = latest.get("tailored_resume")
    stored_ats = (state.get("ats") or {}).get("result") or {}
    ats_current = bool(resume and ats_is_current(state, resume, format, template))
    required_confirmations = (
        criteria_requiring_confirmation(json.loads(application.selection_plan_json or "{}"))
        if standalone_selection_criteria_required(requirements) else set()
    )
    confirmed = set(json.loads(application.selection_confirmations_json or "[]"))
    selection_ready = not (required_confirmations - confirmed)
    warnings = [item.model_dump() for item in final.issues if not item.blocks_release]
    if (state.get("pack_review") or {}).get("fingerprint") == pack_key:
        warnings.extend(
            {"code": issue.get("type", "pack_review_advisory"), "message": issue.get("description", "Pack Review advisory."), "document_type": result.get("document_type")}
            for result in stored_pack.get("results") or [] for issue in result.get("issues") or [] if not issue.get("blocks_release")
        )
    if resume and (state.get("ats") or {}).get("document_id") == resume.id and (state.get("ats") or {}).get("content_sha256") == fingerprint(resume.content):
        warnings.extend(
            {"code": item.get("code", "ats_warning"), "message": item.get("message", "ATS warning."), "document_type": "tailored_resume"}
            for item in stored_ats.get("checks") or [] if item.get("state") == "warning"
        )
        warnings.extend(
            {"code": "ats_keyword", "message": f"{item.get('term')}: {item.get('message')}", "document_type": "tailored_resume"}
            for item in stored_ats.get("keywords") or [] if item.get("advisory") and item.get("status") != "covered"
        )
    checks = {
        "documents": {"ready": all(key in latest for key in required), "required": required},
        "details_confirmation": {"ready": details_current},
        "selection_confirmations": {"ready": selection_ready},
        "final_check": {"ready": final.ready, "issues": [item.model_dump() for item in final.issues]},
        "pack_review": {"ready": pack_current, "current": (state.get("pack_review") or {}).get("fingerprint") == pack_key, "result": stored_pack},
        "ats": {"ready": ats_current, "document_id": resume.id if resume else None, "format": format, "template": template, "result": stored_ats if ats_current else None},
    }
    if any((load_release_state(item.trace_json).get("versions") or {}).get("prompt") in {"2.0", "3.0", "3.1"} for item in latest.values()):
        exports = state.get("exports") or {}
        exported = exports.get("documents") or {}
        checks["exports"] = {"ready": exports.get("format") == format and exports.get("template") == template and all(
            key in latest and exported.get(key, {}).get("document_id") == latest[key].id
            and exported.get(key, {}).get("content_sha256") == fingerprint(latest[key].content)
            and exported.get(key, {}).get("result", {}).get("ready") is True for key in required)}
    ready = all(item["ready"] for item in checks.values())
    release_status = "applied" if application.status == "applied" else "ready_to_apply" if ready else "artifact_verified" if ats_current else "content_reviewed" if pack_current else "needs_attention" if latest else "draft"
    return {"schema_version": "1.0", "status": release_status, "ready": ready, "checks": checks, "warnings": warnings}


@app.post("/applications/{application_id}/pack-review")
def pack_review(
    application_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    final_check = quality_check(application_id, session, user_id)
    if not final_check.ready:
        raise HTTPException(409, detail={
            "message": "Resolve deterministic Final Check issues before semantic pack review.",
            "issues": [item.model_dump() for item in final_check.issues if item.blocks_release],
        })
    application = get_for_user(session, JobApplication, application_id, user_id)
    latest = latest_application_documents(session, application_id, user_id)
    documents = {}
    for document_type in final_check.checked_documents:
        document = latest[document_type]
        try:
            structured = json.loads(document.structured_content_json or "{}")
            used = json.loads(document.used_experiences_json or "[]")
        except (json.JSONDecodeError, TypeError) as error:
            raise HTTPException(409, "Document evidence metadata is invalid.") from error
        documents[document_type] = {
            "content": document.content, "structured": structured, "used_evidence_ids": used,
        }
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    master_resume = application_master_resume(session, application, user_id)
    try:
        ckb = json.loads((master_resume.ckb_json if master_resume else "[]") or "[]")
        decision = json.loads(application.application_decision_json or "{}")
    except json.JSONDecodeError as error:
        raise HTTPException(409, "Application evidence or decision metadata is invalid.") from error
    package = build_pack_review_payload(documents, ckb, decision, {
        "applicant_name": f"{profile.first_name} {profile.last_name}".strip() if profile else "",
        "company": application.company,
        "position_title": application.position_title.split(" - ", 1)[0].strip(),
    })
    if package is None:
        result = {
            "schema_version": "1.0", "status": "pass", "skipped": True,
            "skip_reason": "No cross-document semantic comparison candidates.",
            "results": [], "blocks_release": False,
        }
    else:
        try:
            result = review_application_pack(package)
        except AIServiceError as error:
            operations.warning(json.dumps({
                "event": "pack_review_failed", "application_id": application.id,
                "provider": settings.ai_provider,
                "model": settings.deepseek_model if settings.ai_provider == "deepseek" else settings.openai_model,
                "failure_category": "review_output_invalid",
            }, separators=(",", ":")))
            raise HTTPException(502, "The application consistency review could not be completed. Try again.") from error
    state = load_release_state(application.release_state_json)
    state["schema_version"] = "1.0"
    state["pack_review"] = {
        "fingerprint": pack_fingerprint(application, profile, {key: latest[key] for key in final_check.checked_documents}),
        "result": result,
    }
    application.release_state_json = json.dumps(state, ensure_ascii=False)
    session.add(application); session.commit()
    return result


@app.patch("/documents/{document_id}", response_model=GeneratedDocument)
def update_generated_document(
    document_id: int,
    payload: GeneratedDocumentUpdate,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    document = get_for_user(session, GeneratedDocument, document_id, user_id)
    if not document:
        raise HTTPException(404, "Generated document not found.")
    if document.content == payload.content:
        return document
    trace = load_release_state(document.trace_json)
    trace["parent_document_id"] = document.id
    trace["version_kind"] = "user_edit"
    trace["review"] = {"status": "pending"}
    document = GeneratedDocument(
        user_id=document.user_id, application_id=document.application_id,
        document_type=document.document_type, content=payload.content,
        structured_content_json=document.structured_content_json,
        trace_json=json.dumps(trace, ensure_ascii=False),
        reviewer_json=json.dumps({"status": "pending", "state": "pending"}),
        used_experiences_json=document.used_experiences_json,
        closing_styles_json=document.closing_styles_json,
    )
    session.add(document)
    if document.document_type == "selection_criteria":
        application = get_for_user(session, JobApplication, document.application_id, user_id)
        if not application:
            raise HTTPException(404, "Application not found.")
        application.selection_confirmations_json = "[]"
        application.updated_at = utc_now()
        session.add(application)
    session.commit(); session.refresh(document)
    return document


def _selection_bundle_with_edited_content(structured: dict, content: str) -> dict:
    plan_items = (structured.get("selection_plan") or {}).get("items") or []
    sections = {
        re.sub(r"\s+", " ", match.group(1)).strip(): match.group(2).strip()
        for match in re.finditer(r"(?ms)^##\s+(.+?)\s*$\n(.*?)(?=^##\s+|\Z)", content)
    }
    if not plan_items or any(str(item.get("criteria_text") or "").strip() not in sections for item in plan_items):
        raise ValueError("Keep every Selection Criteria heading unchanged before re-reviewing edits.")
    responses = {str(item.get("criteria_id")): dict(item) for item in structured.get("responses") or []}
    if any(str(item.get("criteria_id")) not in responses for item in plan_items):
        raise ValueError("The Selection Criteria review metadata is incomplete. Regenerate the document.")
    for item in plan_items:
        response = responses[str(item.get("criteria_id"))]
        response["final_response"] = sections[str(item.get("criteria_text") or "").strip()]
        response["word_count"] = actual_word_count(response["final_response"])
    ordered = [responses[str(item.get("criteria_id"))] for item in plan_items]
    return {**structured, "content": content, "responses": ordered, "actual_total_word_count": sum(item["word_count"] for item in ordered)}


@app.post("/documents/{document_id}/review", response_model=GeneratedDocument)
def review_edited_document(
    document_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    document = get_for_user(session, GeneratedDocument, document_id, user_id)
    if not document:
        raise HTTPException(404, "Generated document not found.")
    application = get_for_user(session, JobApplication, document.application_id, user_id)
    master_resume = application_master_resume(session, application, user_id) if application else None
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    if not application or not master_resume or document.id != getattr(current_required_documents(session, application, user_id, master_resume, profile).get(document.document_type), "id", None):
        raise HTTPException(409, "This document is historical or no longer required. Regenerate the current application documents.")
    try:
        structured = json.loads(document.structured_content_json or "{}")
        ckb_json = master_resume.ckb_json or "[]"
        current_ckb = json.loads(ckb_json)
        aggregate = aggregate_experience(current_ckb)
        profile_text = (applicant_profile_prompt(profile) if profile else "") + "\nCALCULATED EMPLOYMENT AGGREGATE (only allowed total; never infer relevant years):\n" + json.dumps(aggregate, ensure_ascii=False)
        if document.document_type == "tailored_resume":
            review = review_tailored_resume(ckb_json, application.job_model_json, json.dumps(structured), document.content, profile_text)
            review = add_resume_quality_status(review, document.content, structured)
        elif document.document_type == "cover_letter":
            review = review_cover_letter(ckb_json, application.job_model_json, json.dumps(structured), profile_text, document.content)
        else:
            requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
            if not standalone_selection_criteria_required(requirements):
                raise ValueError("A standalone Selection Criteria document is not required.")
            structured = _selection_bundle_with_edited_content(structured, document.content)
            review = review_selection_criteria_batch(ckb_json, json.dumps(structured.get("selection_plan") or {}), structured)
            document.structured_content_json = json.dumps(structured, ensure_ascii=False)
        apply_delivery_review(review, delivery_issues(document.content, document.document_type, profile, aggregate, current_ckb))
        review = normalise_saved_review(review, content=document.content, ckb=current_ckb,
                                        plan=structured if document.document_type == "tailored_resume" else {})
        document.reviewer_json = json.dumps(review, ensure_ascii=False)
        trace = json.loads(document.trace_json or "{}")
        trace["aggregate_experience"] = aggregate
        trace["review"] = {
            "status": str(review.get("status") or "not_run"),
            "factual_status": str(review.get("factual_status") or review.get("status") or "not_run"),
            "quality_status": str(review.get("quality_status") or "not_run"),
            "finding_count": sum(len(item.get("issues") or []) for item in review.get("results") or []),
        }
        trace["runtime"] = {
            **trace.get("runtime", {}),
            "status": "completed_low_confidence" if review.get("quality_status") == "fail" else "completed",
        }
        document.trace_json = json.dumps(trace, ensure_ascii=False)
    except (ValueError, json.JSONDecodeError) as error:
        raise HTTPException(409, str(error)) from error
    except AIServiceError as error:
        document.reviewer_json = json.dumps({
            "status": "provider_failed", "state": "provider_failed",
            "message": "The automatic review could not be completed.",
        })
        session.add(document); session.commit()
        operations.warning(json.dumps({
            "event": "document_review_retry_failed", "application_id": application.id,
            "document_id": document.id, "document_type": document.document_type,
            "provider": settings.ai_provider,
            "model": settings.deepseek_model if settings.ai_provider == "deepseek" else settings.openai_model,
            "failure_category": "review_output_invalid",
        }, separators=(",", ":")))
        raise HTTPException(502, detail={
            "message": "The automatic review could not be completed. Your draft is still saved. Retry Review before continuing.",
            "document_id": document.id, "document_type": document.document_type,
        }) from error
    session.add(document); session.commit(); session.refresh(document)
    return document


@app.get("/documents/{document_id}/export")
def export_generated_document(
    document_id: int,
    format: str = Query(pattern="^(docx|pdf)$"),
    template: str = Query(default="classic", pattern="^(classic|modern|traditional|career_modern)$"),
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    document = get_for_user(session, GeneratedDocument, document_id, user_id)
    if not document:
        raise HTTPException(404, "Generated document not found.")
    application = get_for_user(session, JobApplication, document.application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    market = profile.country if profile else None
    label = {
        "tailored_resume": "Tailored_Resume",
        "cover_letter": "Cover_Letter",
        "selection_criteria": "Selection_Criteria",
    }.get(document.document_type, document.document_type)
    filename = safe_filename(f"{application.position_title}_{label}_Draft_v{document.id}")
    if format == "docx":
        payload = create_docx(document.content, label.replace("_", " "), template, market)
        media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    else:
        payload = create_pdf(document.content, label.replace("_", " "), template, market)
        media_type = "application/pdf"
    integrity = verify_document_export(document.content, payload, format)
    if not integrity["ready"]:
        raise HTTPException(409, "Export integrity check failed. Your saved text is unchanged; try another format or correct the document.")
    record_export(document, format, template, integrity, payload, session)
    session.commit()
    return Response(payload, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}.{format}"'})


@app.post("/documents/{document_id}/ats-check")
def ats_check_generated_resume(
    document_id: int,
    payload: AtsCheckRequest,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    document = get_for_user(session, GeneratedDocument, document_id, user_id)
    if not document:
        raise HTTPException(404, "Generated document not found.")
    if document.document_type != "tailored_resume":
        raise HTTPException(422, "ATS artifact verification is available only for a tailored resume.")
    application = get_for_user(session, JobApplication, document.application_id, user_id)
    master_resume = application_master_resume(session, application, user_id) if application else None
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    if not application or not master_resume or not profile:
        raise HTTPException(409, "The Resume, applicant profile, or parent application is unavailable.")
    try:
        plan = json.loads(document.structured_content_json or "{}")
        reviewer = saved_document_review(document)
        decision = json.loads(application.application_decision_json or "{}")
        job_model = json.loads(application.job_model_json or "{}")
        ckb = json.loads(master_resume.ckb_json or "[]")
    except (json.JSONDecodeError, TypeError) as error:
        raise HTTPException(409, "Resume verification metadata is invalid.") from error
    if plan.get("schema_version") not in SUPPORTED_RESUME_PLAN_SCHEMA_VERSIONS or not isinstance(plan.get("roles"), list):
        raise HTTPException(409, "Generate the Resume with a valid current Resume Plan before ATS verification.")
    if reviewer.get("status") != "pass":
        raise HTTPException(409, "Review the current Resume before ATS verification.")
    inputs = decision_inputs(
        job_model,
        load_application_requirements(application.application_requirements_json, application.selection_criteria),
        ckb,
        profile,
    )
    if not decision_is_current(decision, inputs) or decision.get("status") != "ready" or any(
        item.get("hard_gate_status") in {"fail", "unverified"} for item in decision.get("requirements") or []
    ):
        raise HTTPException(409, "The application diagnosis is stale or blocked. Diagnose the application again before ATS verification.")
    final = quality_check(application.id, session, user_id)
    if not final.ready:
        raise HTTPException(409, "Complete Final Check before ATS verification.")
    latest = latest_application_documents(session, application.id, user_id)
    state = load_release_state(application.release_state_json)
    if not pack_review_is_current(
        state, pack_fingerprint(application, profile, {key: latest[key] for key in final.checked_documents})
    ):
        raise HTTPException(409, "Complete the current Pack Review before ATS verification.")
    result = verify_resume_artifact(document.content, payload.format, payload.template, plan, profile, ckb, job_model, decision, profile.country)
    result["document_id"] = document.id
    state["schema_version"] = "1.0"
    state["ats"] = {
        "document_id": document.id,
        "content_sha256": fingerprint(document.content),
        "format": payload.format,
        "template": payload.template,
        "result": result,
    }
    exports = {}
    for kind in final.checked_documents:
        selected_document = latest[kind]
        title = {"tailored_resume": "Tailored Resume", "cover_letter": "Cover Letter", "selection_criteria": "Selection Criteria"}.get(kind, kind)
        try:
            render = create_docx if payload.format == "docx" else create_pdf
            artifact = render(selected_document.content, title, payload.template, profile.country)
            integrity = verify_document_export(selected_document.content, artifact, payload.format)
            record_export(selected_document, payload.format, payload.template, integrity, artifact, session)
        except Exception:
            integrity = {"ready": False, "message": "Export could not be completed."}
        exports[kind] = {"document_id": selected_document.id, "content_sha256": fingerprint(selected_document.content), "result": integrity}
    state["exports"] = {"format": payload.format, "template": payload.template, "documents": exports}
    application.release_state_json = json.dumps(state, ensure_ascii=False)
    session.add(application); session.commit()
    return result


@app.get("/documents/{document_id}/trace")
def export_document_trace(
    document_id: int,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    document = get_for_user(session, GeneratedDocument, document_id, user_id)
    if not document:
        raise HTTPException(404, "Generated document not found.")
    bundle = build_trace_bundle(document)
    filename = safe_filename(f"{document.document_type}_{document.run_id or document.id}_Trace")
    return Response(
        json.dumps(bundle, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}.json"'},
    )


@app.get("/applications/{application_id}/export-pack")
def export_application_pack(
    application_id: int,
    format: str = Query(pattern="^(docx|pdf)$"),
    template: str = Query(default="classic", pattern="^(classic|modern|traditional|career_modern)$"),
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    required_types = list(required_generated_documents(requirements))
    latest = current_required_documents(session, application, user_id)
    if any(document_type not in latest for document_type in required_types):
        raise HTTPException(400, "Generate all required application documents before downloading the pack.")

    archive_stream = BytesIO()
    labels = {
        "tailored_resume": "Tailored_Resume",
        "cover_letter": "Cover_Letter",
        "selection_criteria": "Selection_Criteria",
    }
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    market = profile.country if profile else None
    with ZipFile(archive_stream, "w", ZIP_DEFLATED) as archive:
        for document_type in required_types:
            document = latest[document_type]
            label = labels[document_type]
            payload = create_docx(document.content, label.replace("_", " "), template, market) if format == "docx" else create_pdf(document.content, label.replace("_", " "), template, market)
            integrity = verify_document_export(document.content, payload, format)
            if not integrity["ready"]:
                raise HTTPException(409, f"{label.replace('_', ' ')} export failed its integrity check. Saved documents are unchanged.")
            record_export(document, format, template, integrity, payload, session)
            archive.writestr(f"{safe_filename(application.position_title)}_{label}_Draft_v{document.id}.{format}", payload)
    session.commit()
    filename = safe_filename(f"{application.position_title}_Application_Pack_{format.upper()}")
    return Response(archive_stream.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{filename}.zip"'})


def save_generation_request(session, application_id, key, value, *, reserve=False):
    # Compare-and-swap protects concurrent workers without holding a transaction during AI calls.
    for _ in range(3):
        session.expire_all()
        application = session.get(JobApplication, application_id)
        if not application:
            raise HTTPException(404, "Application not found.")
        previous = application.release_state_json
        state = load_release_state(previous)
        requests = state.setdefault("generation_requests", {})
        if reserve and key in requests:
            return requests[key]
        requests[key] = value
        result = session.execute(update(JobApplication).where(JobApplication.id == application_id, JobApplication.release_state_json == previous).values(release_state_json=json.dumps(state, ensure_ascii=False)))
        session.commit()
        if result.rowcount:
            return None
    raise HTTPException(409, "Another application update is in progress. Please retry.")


def pack_credit_cost(requirements: dict) -> int:
    return 2 if standalone_selection_criteria_required(requirements) else 1


def reserve_generation_pack(session: Session, payload: GenerateRequest, user_id: UUID | None) -> bool:
    if settings.deployment_mode.strip().lower() != "online":
        return False
    if user_id is None or payload.pack_id is None:
        raise HTTPException(400, "A generation pack identifier is required in online mode.")
    application = get_for_user(session, JobApplication, payload.application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    expire_pack_reservations(session)
    requirements = load_application_requirements(
        application.application_requirements_json, application.selection_criteria,
    )
    reservation = reserve_pack_credits(
        session, user_id, payload.pack_id, pack_credit_cost(requirements),
        settings.monthly_pack_limit_global,
    )
    if reservation.status == "insufficient_credits":
        session.rollback()
        raise HTTPException(402, detail={
            "code": "pack_credits_insufficient",
            "message": "Not enough Pack credits remain for this application.",
        })
    if reservation.status == "global_limit":
        session.rollback()
        operations.warning("Global monthly Pack generation limit reached: limit=%s", settings.monthly_pack_limit_global)
        raise HTTPException(429, detail={
            "code": "global_pack_limit_reached",
            "message": "Generation is temporarily paused. Please contact support.",
        })
    usage = session.exec(select(GenerationUsage).where(
        GenerationUsage.user_id == user_id, GenerationUsage.pack_id == payload.pack_id,
    )).first()
    if reservation.status == "existing" and (not usage or usage.status != "reserved"):
        session.rollback()
        raise HTTPException(409, detail={
            "code": "pack_reservation_closed",
            "message": "This Pack credit reservation is closed. Start a new generation request.",
        })
    if usage and usage.application_id is None:
        usage.application_id = application.id
        session.add(usage)
    session.commit()
    return bool(usage and usage.status == "reserved")


def complete_generation_pack_if_ready(
    session: Session, payload: GenerateRequest, user_id: UUID | None,
) -> None:
    if settings.deployment_mode.strip().lower() != "online" or user_id is None or payload.pack_id is None:
        return
    application = get_for_user(session, JobApplication, payload.application_id, user_id)
    if not application:
        return
    requirements = load_application_requirements(
        application.application_requirements_json, application.selection_criteria,
    )
    required = set(required_generated_documents(requirements))
    prefix = f"{payload.pack_id}:"
    requests = load_release_state(application.release_state_json).get("generation_requests", {})
    completed_in_pack = {
        key.removeprefix(prefix) for key, value in requests.items()
        if key.startswith(prefix) and value.get("status") == "completed"
    }
    completed_in_pack.add(payload.document_type)
    if required <= completed_in_pack and required <= set(current_required_documents(session, application, user_id)):
        complete_pack_credits(session, user_id, payload.pack_id)
        session.commit()


def finish_generation_request(payload, session, user_id, key):
    reservation_active = False
    try:
        reservation_active = reserve_generation_pack(session, payload, user_id)
        document = generate_document(payload, session, user_id)
    except Exception as error:
        session.rollback()
        if reservation_active and user_id is not None and payload.pack_id is not None:
            release_pack_credits(session, user_id, payload.pack_id)
            session.commit()
        detail = getattr(error, "detail", None)
        message = (detail.get("message") if isinstance(detail, dict) else detail) if isinstance(error, HTTPException) else None
        failure = {
            "status": "failed", "document_id": detail.get("document_id") if isinstance(detail, dict) else None,
            "message": message or "Generation failed. Existing drafts are saved; please retry.",
        }
        if isinstance(error, HTTPException) and isinstance(detail, dict):
            failure["detail"] = detail
        save_generation_request(session, payload.application_id, key, failure)
        raise
    complete_generation_pack_if_ready(session, payload, user_id)
    document_id = document.id
    save_generation_request(session, payload.application_id, key, {"status": "completed", "document_id": document_id})
    return get_for_user(session, GeneratedDocument, document_id, user_id)


def run_generation_request(payload, user_id, key, bind):
    # ponytail: in-process beta worker; a durable queue is needed to resume across server restarts.
    with Session(bind) as session:
        try:
            finish_generation_request(payload, session, user_id, key)
        except Exception:
            operations.exception("Generation failed: application=%s type=%s request=%s", payload.application_id, payload.document_type, key)


@app.get("/applications/{application_id}/generation-requests/{pack_id}/{document_type}")
def generation_request_status(application_id: int, pack_id: UUID, document_type: str, session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user)):
    statement = select(JobApplication.release_state_json).where(JobApplication.id == application_id)
    if user_id is not None:
        statement = statement.where(JobApplication.user_id == user_id)
    row = session.execute(statement).first()
    if row is None:
        raise HTTPException(404, "Application not found.")
    state = load_release_state(row[0]).get("generation_requests", {}).get(f"{pack_id}:{document_type}")
    if not state:
        raise HTTPException(404, "Generation request not found.")
    result = dict(state)
    if state.get("document_id"):
        document = get_for_user(session, GeneratedDocument, state["document_id"], user_id)
        if document:
            result["document"] = document
    return result


@app.post("/generate", response_model=GeneratedDocument)
def generate(payload: GenerateRequest, background_tasks: BackgroundTasks, background: bool = False, session: Session = Depends(get_session), user_id: UUID | None = Depends(get_current_user)):
    application = get_for_user(session, JobApplication, payload.application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    if payload.pack_id is None:
        if background:
            raise HTTPException(400, "A generation pack identifier is required.")
        return generate_document(payload, session, user_id)
    key = f"{payload.pack_id}:{payload.document_type}"
    previous = save_generation_request(session, application.id, key, {"status": "running", "started_at": datetime.utcnow().isoformat()}, reserve=True)
    if background:
        if not previous:
            background_tasks.add_task(run_generation_request, payload, user_id, key, session.get_bind())
        return JSONResponse({"status": (previous or {}).get("status", "running")}, status_code=202)
    if previous:
        if previous.get("document_id"):
            saved = get_for_user(session, GeneratedDocument, previous["document_id"], user_id)
            if saved:
                return saved
        raise HTTPException(409, "This generation request is running or was interrupted. Existing drafts are kept; use Retry to start a new request.")
    return finish_generation_request(payload, session, user_id, key)



def generate_document(
    payload: GenerateRequest,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    feature = generation_feature_status(payload.document_type, {
        setting: bool(getattr(settings, setting)) for setting in GENERATION_FEATURES.values()
    })
    if not feature["supported"]:
        raise HTTPException(400, "Unsupported document type.")
    if not feature["enabled"]:
        raise HTTPException(503, f"{payload.document_type.replace('_', ' ').title()} generation is temporarily unavailable. Existing documents remain available.")
    generation_started = perf_counter()
    generation_started_at = datetime.now(timezone.utc)
    application = get_for_user(session, JobApplication, payload.application_id, user_id)
    master_resume = application_master_resume(session, application, user_id, auto_update_pristine=True) if application else None
    if not application or not master_resume:
        raise HTTPException(400, "Create a Master Resume and job application first.")
    if not application.job_description.strip():
        raise HTTPException(400, "Add a job description before generating documents.")
    require_current_resume_snapshot(session, application, user_id)
    integrity_issue = master_resume_integrity_issue(master_resume)
    if integrity_issue:
        raise HTTPException(409, stale_resume_snapshot_detail(session, application, user_id)
                            or master_resume_review_detail(master_resume) or integrity_issue)
    expanded_company = expand_abbreviated_company(application.company, application.job_description)
    if expanded_company != application.company:
        application.company = expanded_company
        session.add(application)
        session.commit()
    profile = session.exec(select_for_user(ApplicantProfile, user_id).order_by(ApplicantProfile.id)).first()
    used_experiences = "[]"
    used_closing_styles = "[]"
    profile_text = applicant_profile_prompt(profile) if profile else None
    current_ckb, ckb_status = application_ckb(session, application, master_resume, user_id)
    aggregate = aggregate_experience(current_ckb)
    profile_text = (profile_text or "") + "\nCALCULATED EMPLOYMENT AGGREGATE (only allowed total; never infer relevant years):\n" + json.dumps(aggregate, ensure_ascii=False)
    ckb_source_json = json.dumps(current_ckb, ensure_ascii=False)
    stored_requirements = load_application_requirements(
        application.application_requirements_json, application.selection_criteria
    )
    if payload.document_type == "selection_criteria" and not standalone_selection_criteria_required(stored_requirements):
        raise HTTPException(409, "A standalone Selection Criteria document is not required for this application.")
    job_model_json = (
        application.job_model_json or "{}"
        if stored_requirements.get("source") == "source_aware_parser"
        else serialise_job_model(
            application.job_description, application.selection_criteria, application.position_title, application.company
        )
    )
    if job_model_json != (application.job_model_json or "{}"):
        application.job_model_json = job_model_json
        application.evidence_matches_json = "{}"
        application.application_decision_json = "{}"
        application.selection_plan_json = "{}"
        application.selection_confirmations_json = "[]"
        session.add(application)
        session.commit()
    decision = json.loads(application.application_decision_json or "{}")
    started_fingerprint = generation_inputs_fingerprint(application, master_resume, profile)
    current_inputs = decision_inputs(
        json.loads(job_model_json), stored_requirements, json.loads(ckb_source_json), profile,
    )
    evidence_matches_json = application.evidence_matches_json or "{}"
    try:
        parsed_ckb = json.loads(ckb_source_json)
        parsed_job_model = json.loads(job_model_json)
        parsed_matches = json.loads(evidence_matches_json or "{}")
        provider = settings.ai_provider.strip().lower()
        contract = configured_evidence_match_contract()
        match_max_tokens = evidence_match_max_tokens(contract)
        if not match_cache_is_current(
            parsed_matches, parsed_job_model, parsed_ckb,
            prompt_version=EVIDENCE_MATCH_PROMPT_VERSION, contract_version=f"{contract}-v1", provider=provider,
            model=settings.deepseek_model if provider == "deepseek" else settings.openai_model,
        ):
            try:
                with diagnosis_lock(session, user_id, application.id):
                    session.refresh(application, attribute_names=["evidence_matches_json"])
                    locked_matches = json.loads(application.evidence_matches_json or "{}")
                    if match_cache_is_current(
                        locked_matches, parsed_job_model, parsed_ckb,
                        prompt_version=EVIDENCE_MATCH_PROMPT_VERSION, contract_version=f"{contract}-v1", provider=provider,
                        model=settings.deepseek_model if provider == "deepseek" else settings.openai_model,
                    ):
                        evidence_matches_json = application.evidence_matches_json
                    else:
                        evidence_matches_json = json.dumps(normalise_match_result(
                            match_evidence_batch(
                                ckb_source_json, job_model_json,
                                run_id=str(uuid4()), application_id=application.id,
                                contract=contract, max_tokens=match_max_tokens,
                            ),
                            parsed_job_model, parsed_ckb,
                        ), ensure_ascii=False)
                        application.evidence_matches_json = evidence_matches_json
                        application.selection_plan_json = "{}"
                        application.selection_confirmations_json = "[]"
                        session.add(application)
                        session.commit()
            except DiagnosisAlreadyRunning as error:
                raise HTTPException(409, detail={
                    "code": "diagnosis_already_running",
                    "message": "A diagnosis for this job is already running. Wait for it to finish, then check the result. No Pack credit was charged.",
                }) from error
            decision = build_application_decision(
                parsed_job_model, stored_requirements, json.loads(evidence_matches_json), parsed_ckb, profile, decision,
            )
            application.application_decision_json = json.dumps(decision, ensure_ascii=False)
            session.add(application)
            session.commit()
            started_fingerprint = generation_inputs_fingerprint(application, master_resume, profile)
        outcome_learning = (
            build_outcome_signals(
                session.exec(select_for_user(JobApplication, user_id)).all(), application.id,
                profile.country if profile else None, application.position_title, json.loads(ckb_source_json),
            )
            if payload.document_type == "tailored_resume" else None
        )
        resume_limit = (stored_requirements.get("documents", {}).get("resume", {}).get("limit") or {})
        maximum_words = 750
        maximum_words_source = "product_default"
        maximum_words_source_text = ""
        if resume_limit.get("scope") == "document" and resume_limit.get("constraint") in {"maximum", "exact"}:
            if resume_limit.get("unit") == "words":
                maximum_words = int(resume_limit["value"])
                maximum_words_source = "employer_explicit"
                maximum_words_source_text = str(resume_limit.get("source_text") or "")
        resume_plan = build_resume_curation_plan(
            json.loads(job_model_json), json.loads(evidence_matches_json), json.loads(ckb_source_json),
            application_decision=decision, outcome_learning=outcome_learning, aggregate_experience=aggregate,
            maximum_words=maximum_words, maximum_words_source=maximum_words_source,
            maximum_words_source_text=maximum_words_source_text,
        )
        if (resume_limit.get("scope") == "document" and resume_limit.get("constraint") in {"maximum", "exact"}
                and resume_limit.get("unit") == "pages"):
            resume_plan["maximum_pages"] = resume_limit["value"]
        selection_plan_json = application.selection_plan_json or "{}"
        if not selection_criteria_context_required(stored_requirements):
            selection_plan_json = '{"schema_version":"1.0","items":[]}'
            application.selection_plan_json = "{}"
        elif selection_plan_json.strip() in {"", "{}"}:
            selection_plan_json = json.dumps(build_selection_plan(
                json.loads(job_model_json), json.loads(evidence_matches_json), json.loads(ckb_source_json),
                settings.default_sc_word_target,
            ), ensure_ascii=False)
            application.selection_plan_json = selection_plan_json
            session.add(application)
            session.commit()
        evidence_allocation = build_evidence_allocation(
            resume_plan, json.loads(selection_plan_json), json.loads(ckb_source_json), decision,
        )
        selection_plan_json = json.dumps(
            apply_selection_allocation(json.loads(selection_plan_json), evidence_allocation), ensure_ascii=False,
        )
        selection_bundle = None
        selection_review = None
        cover_letter_plan = None
        cover_letter_review = None
        resume_review = None
        removed_key_skill_labels: list[str] = []
        if payload.document_type == "selection_criteria":
            missing_evidence = [item.get("criteria_id") for item in json.loads(selection_plan_json).get("items", []) if not item.get("matched_evidence")]
            if missing_evidence:
                raise HTTPException(409, detail={"status": "insufficient_evidence", "criteria_ids": missing_evidence,
                    "message": "Add or confirm supporting experience for these criteria, then diagnose again. No placeholder document was generated."})
            selection_bundle = generate_selection_criteria_bundle(ckb_source_json, selection_plan_json)
            selection_bundle = persist_selection_contract(
                selection_bundle, json.loads(selection_plan_json), evidence_allocation
            )
            content = selection_bundle["content"]
        else:
            if payload.document_type == "cover_letter":
                cover_letter_plan = build_cover_letter_plan(
                    json.loads(job_model_json), json.loads(evidence_matches_json), json.loads(ckb_source_json), profile,
                    evidence_allocation=evidence_allocation, aggregate_experience=aggregate,
                )
            content = generate_draft(
                master_resume.source_text,
                application.job_description,
                payload.document_type,
                application.selection_criteria,
                profile_text,
                application.position_title,
                application.company,
                ckb_source_json,
                used_experiences,
                used_closing_styles,
                job_model_json,
                evidence_matches_json,
                selection_plan_json,
                json.dumps(cover_letter_plan or {}, ensure_ascii=False),
                json.dumps(resume_plan or {}, ensure_ascii=False),
            )
        raw_draft = content
        availability_corrections = availability_issues(content, profile.availability_notice if profile else "not_specified")
        if profile and payload.document_type in {"tailored_resume", "cover_letter"}:
            content = enforce_profile_contact(content, profile, payload.document_type)
        if payload.document_type == "tailored_resume":
            content = polish_availability(auto_polish_tailored_resume(content, include_references=bool(re.search(r"(?i)\b(?:references|referees)\b", application.job_description + " " + (profile.preferences_notes or "" if profile else "")))), "not_specified")
            content = ensure_resume_summary_contract(content, resume_plan or {})
        if payload.document_type == "cover_letter":
            content = auto_polish_cover_letter(content, profile, application.job_description, application.company)
            content = ensure_cover_letter_opening(content, cover_letter_plan or {})
    except EvidenceMatchDiagnosticError as error:
        status_code, detail = evidence_error_detail(error, error.run_id or str(uuid4()))
        raise HTTPException(status_code, detail=detail)
    except (RuntimeError, ValueError) as error:
        raise HTTPException(400, str(error))
    except AIServiceError as error:
        raise HTTPException(502, str(error))
    metadata = {
        "used_experiences": selection_bundle["used_experiences"] if selection_bundle else [],
        "closing_styles": [],
    }
    if payload.document_type in {"cover_letter", "tailored_resume"}:
        match = re.search(r"<!--\s*GENERATION_META\s+(\{.*?\})\s*-->", content, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(1))
                metadata["used_experiences"] = parsed.get("used_experiences", [])
                metadata["closing_styles"] = parsed.get("closing_styles", [])
            except (json.JSONDecodeError, AttributeError):
                pass
            content = content[:match.start()].rstrip()
    if payload.document_type in {"selection_criteria", "cover_letter", "tailored_resume"}:
        parsed_matches = json.loads(evidence_matches_json or "{}")
        allowed_evidence_ids = {
            str(evidence_id)
            for item in parsed_matches.get("matches") or []
            for evidence_id in item.get("matched_evidence") or []
        }
        if payload.document_type == "cover_letter" and cover_letter_plan:
            allowed_evidence_ids = permitted_cover_letter_evidence_ids(cover_letter_plan)
        if payload.document_type == "tailored_resume" and resume_plan:
            allowed_evidence_ids = selected_resume_evidence_ids(resume_plan)
        invalid_evidence_ids = set(metadata["used_experiences"]) - allowed_evidence_ids
        if invalid_evidence_ids:
            metadata["used_experiences"] = [
                evidence_id for evidence_id in metadata["used_experiences"]
                if evidence_id in allowed_evidence_ids
            ]
    if payload.document_type == "tailored_resume":
        content = repair_missing_timeline(content, resume_plan or {})
        content, removed_labels = filter_unsupported_key_skill_labels(content, resume_plan or {})
        removed_key_skill_labels.extend(removed_labels)
        validation = validate_resume_content(content, resume_plan or {}, metadata["used_experiences"])
        # Structural failures remain inspectable drafts; the final review blocks release.
    generation_provider = provider_response_telemetry()
    run_id = str(uuid4())
    provider = generation_provider.get("provider") or settings.ai_provider.strip().lower()
    model_name = generation_provider.get("model") or (settings.deepseek_model if provider == "deepseek" else settings.openai_model)
    trace = build_generation_trace(
        run_id=run_id,
        document_type=payload.document_type,
        application_id=application.id,
        resume_id=master_resume.id,
        provider=provider,
        model=model_name,
        evidence_ids=[str(value) for value in metadata["used_experiences"]],
        latency_ms=round((perf_counter() - generation_started) * 1000),
        input_fingerprint=started_fingerprint,
    )
    trace["inputs"] = {"resume": master_resume.source_text, "ckb": current_ckb, "job_model": json.loads(job_model_json), "profile": profile_text, "profile_snapshot": {"id": profile.id if profile else None, "updated_at": str(profile.updated_at) if profile else None, "availability_notice": profile.availability_notice if profile else "not_specified"}}
    trace["draft"] = raw_draft
    trace["availability_corrections"] = availability_corrections
    trace["aggregate_experience"] = aggregate
    trace["runtime"]["generation_provider"] = generation_provider
    trace["runtime"]["status"] = "review_pending"
    trace["runtime"]["ckb_status"] = ckb_status
    document = GeneratedDocument(
        user_id=user_id,
        application_id=application.id,
        document_type=payload.document_type,
        content=content,
        structured_content_json=json.dumps(selection_bundle or cover_letter_plan or resume_plan or {}, ensure_ascii=False),
        reviewer_json=json.dumps({"status": "pending", "state": "pending"}),
        run_id=run_id,
        created_at=generation_started_at,
        trace_json=json.dumps(trace, ensure_ascii=False),
        used_experiences_json=json.dumps(metadata["used_experiences"]),
        closing_styles_json=json.dumps(metadata["closing_styles"]),
    )
    session.add(document); session.commit(); session.refresh(document)

    def reviewer_failed(error: Exception) -> None:
        provider_response = provider_response_telemetry()
        document.reviewer_json = json.dumps({
            "status": "provider_failed", "state": "provider_failed",
            "message": "The automatic review could not be completed.",
        })
        failed_trace = json.loads(document.trace_json or "{}")
        failed_trace["runtime"] = {**failed_trace.get("runtime", {}), "status": "review_provider_failed"}
        failed_trace["review"] = {"status": "provider_failed", "finding_count": 0}
        if provider_response:
            failed_trace["runtime"]["provider_response"] = provider_response
        document.trace_json = json.dumps(failed_trace, ensure_ascii=False)
        session.add(document); session.commit()
        operations.warning(json.dumps({
            "event": "document_review_failed", "application_id": application.id,
            "document_id": document.id, "document_type": document.document_type,
            "provider": provider, "model": model_name, "failure_category": "review_output_invalid",
            "provider_response": provider_response,
        }, separators=(",", ":")))

    if payload.document_type == "tailored_resume":
        try:
            content, resume_review = repair_tailored_resume(
                content, ckb_source_json, job_model_json,
                json.dumps(resume_plan or {}, ensure_ascii=False),
                profile_text,
            )
            if profile:
                content = enforce_profile_contact(content, profile, "tailored_resume")
            content = ensure_resume_summary_contract(content, resume_plan or {})
            repaired_validation = validate_resume_content(content, resume_plan or {}, metadata["used_experiences"])
            if not repaired_validation["valid"]:
                resume_review = reconcile_resume_structure_findings(
                    resume_review, resume_plan or {}, repaired_validation["issues"], content,
                )
        except ValueError as error:
            raise HTTPException(400, str(error))
        except AIServiceError as error:
            reviewer_failed(error)
            raise HTTPException(502, detail={
                "message": "The document was generated, but its automatic review could not be completed. Your draft has been kept. Retry Review before continuing.",
                "document_id": document.id, "document_type": document.document_type,
            }) from error
    if payload.document_type == "cover_letter":
        try:
            content, cover_letter_review = repair_cover_letter(
                content, ckb_source_json, job_model_json,
                json.dumps(cover_letter_plan or {}, ensure_ascii=False), profile_text,
            )
            content = auto_polish_cover_letter(content, profile, application.job_description, application.company)
            content = ensure_cover_letter_opening(content, cover_letter_plan or {})
        except ValueError as error:
            raise HTTPException(400, str(error))
        except AIServiceError as error:
            reviewer_failed(error)
            raise HTTPException(502, detail={
                "message": "The document was generated, but its automatic review could not be completed. Your draft has been kept. Retry Review before continuing.",
                "document_id": document.id, "document_type": document.document_type,
            }) from error
    if payload.document_type == "selection_criteria":
        try:
            selection_bundle, selection_review = repair_selection_criteria_bundle(
                ckb_source_json, selection_plan_json, selection_bundle or {}
            )
            content = selection_bundle["content"]
        except (ValueError, json.JSONDecodeError) as error:
            raise HTTPException(400, str(error)) from error
        except AIServiceError as error:
            reviewer_failed(error)
            raise HTTPException(502, detail={
                "message": "The document was generated, but its automatic review could not be completed. Your draft has been kept. Retry Review before continuing.",
                "document_id": document.id, "document_type": document.document_type,
            }) from error
    if payload.document_type == "selection_criteria" and profile:
        content = f"{profile.first_name} {profile.last_name}\n{profile.phone} | {profile.email}\n\n{content}"
        selection_bundle["content"] = content
    review_result = selection_review or cover_letter_review or resume_review or {}
    content = repair_sentence_spacing(content)
    if payload.document_type == "tailored_resume":
        content, removed_labels = filter_unsupported_key_skill_labels(content, resume_plan or {})
        removed_key_skill_labels.extend(removed_labels)
        removed_key_skill_labels = list(dict.fromkeys(removed_key_skill_labels))
        if removed_key_skill_labels:
            review_result = remove_stale_skill_findings(review_result, removed_key_skill_labels, content)
            review_result.setdefault("results", []).append({
                "criteria_id": "resume_key_skills",
                "status": "pass",
                "issues": [{
                    "type": "key_skill_label_removed",
                    "severity": "advisory",
                    "blocks_release": False,
                    "description": "Unsupported Key Skills labels were removed before the resume was saved.",
                    "evidence": "; ".join(removed_key_skill_labels),
                    "location": "Key Skills",
                    "recommended_action": "Review the remaining supported labels; no release-blocking action is required.",
                }],
            })
    hard_findings = delivery_issues(content, payload.document_type, profile, aggregate, current_ckb)
    apply_delivery_review(review_result, hard_findings)
    if payload.document_type == "tailored_resume":
        review_result = add_resume_quality_status(review_result, content, resume_plan or {})
    review_result = normalise_saved_review(review_result, content=content, ckb=current_ckb,
                                         plan=(resume_plan or {}) if payload.document_type == "tailored_resume" else {})
    retry_count = int((selection_bundle or {}).get("telemetry", {}).get("generator_retries", 0))
    retry_count += int(review_result.get("telemetry", {}).get("reviewer_retries", 0))
    trace = build_generation_trace(
        run_id=run_id,
        document_type=payload.document_type,
        application_id=application.id,
        resume_id=master_resume.id,
        provider=provider,
        model=model_name,
        evidence_ids=[str(value) for value in metadata["used_experiences"]],
        reviewer=review_result,
        latency_ms=round((perf_counter() - generation_started) * 1000),
        retry_count=retry_count,
        input_fingerprint=started_fingerprint,
    )
    initial_trace = json.loads(document.trace_json or "{}")
    trace["inputs"] = initial_trace.get("inputs", {})
    trace["draft"] = initial_trace.get("draft", "")
    trace["availability_corrections"] = initial_trace.get("availability_corrections", [])
    trace["aggregate_experience"] = aggregate
    trace["runtime"]["generation_provider"] = generation_provider
    trace["runtime"]["ckb_status"] = ckb_status
    if provider != settings.ai_provider.strip().lower():
        review_result["status"] = "pending"
        review_result["state"] = "pending"
        review_result["message"] = "A fallback generation service was used. Review this draft before use."
        trace["runtime"]["fallback_used"] = True
    if review_result.get("quality_status") == "fail":
        trace["runtime"]["status"] = "completed_low_confidence"
    document.content = content
    document.structured_content_json = json.dumps(selection_bundle or cover_letter_plan or resume_plan or {}, ensure_ascii=False)
    document.reviewer_json = json.dumps(normalise_saved_review(review_result, content=content, ckb=current_ckb,
                                                              plan=(resume_plan or {}) if payload.document_type == "tailored_resume" else {}), ensure_ascii=False)
    document.trace_json = json.dumps(trace, ensure_ascii=False)
    session.add(document)
    if payload.document_type == "selection_criteria":
        application.selection_confirmations_json = "[]"
        session.add(application)
    session.commit(); session.refresh(document)
    return document


@app.post("/applications/{application_id}/selection-confirmations", response_model=JobApplication)
def save_selection_confirmations(
    application_id: int,
    payload: SelectionCriteriaConfirmationRequest,
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application:
        raise HTTPException(404, "Application not found.")
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    if not standalone_selection_criteria_required(requirements):
        application.selection_confirmations_json = "[]"
        session.add(application); session.commit(); session.refresh(application)
        return application
    try:
        plan = json.loads(application.selection_plan_json or "{}")
    except json.JSONDecodeError as error:
        raise HTTPException(400, "Selection Criteria plan is invalid. Regenerate the document.") from error
    review_required = criteria_requiring_confirmation(plan)
    confirmed = sorted(set(payload.criteria_ids) & review_required)
    application.selection_confirmations_json = json.dumps(confirmed)
    application.updated_at = utc_now()
    session.add(application)
    session.commit()
    session.refresh(application)
    return application


@app.post("/applications/{application_id}/prepare-submission")
def prepare_submission(
    application_id: int,
    format: str = Query(default="docx", pattern="^(docx|pdf)$"),
    template: str = Query(default="classic", pattern="^(classic|modern|traditional|career_modern)$"),
    session: Session = Depends(get_session),
    user_id: UUID | None = Depends(get_current_user),
):
    application = get_for_user(session, JobApplication, application_id, user_id)
    if not application or not application.job_url:
        raise HTTPException(400, "A job URL is required before preparing a submission.")
    release = release_checklist(application_id, format, template, session, user_id)
    if not release["ready"]:
        raise HTTPException(409, {"message": "Complete the release checklist before opening the employer application.", "checklist": release})
    requirements = load_application_requirements(application.application_requirements_json, application.selection_criteria)
    if not standalone_selection_criteria_required(requirements):
        return {"mode": "user_confirmed", "job_url": application.job_url, "message": "Open the job URL, review every field and submit it yourself. CAPTCHA and final submission are never automated."}
    try:
        plan = json.loads(application.selection_plan_json or "{}")
        confirmed = set(json.loads(application.selection_confirmations_json or "[]"))
    except json.JSONDecodeError as error:
        raise HTTPException(400, "Selection Criteria review state is invalid. Regenerate and review it again.") from error
    required_confirmations = criteria_requiring_confirmation(plan)
    if required_confirmations - confirmed:
        raise HTTPException(400, "Review and confirm every Transferable or Weak Selection Criterion before continuing.")
    # V1 deliberately returns an explicit user-confirmed task. Platform-specific Playwright adapters come in phase 5.
    return {"mode": "user_confirmed", "job_url": application.job_url, "message": "Open the job URL, review every field and submit it yourself. CAPTCHA and final submission are never automated."}
