import json
import unittest
from datetime import date
from types import SimpleNamespace

from app.cover_letter_plan import (
    build_cover_letter_plan,
    cover_letter_contract_issues,
    cover_letter_evidence_pack,
    ensure_cover_letter_opening,
)
from app.evidence_allocation import build_evidence_allocation
from app.ai import classify_resume_review_errors, reconcile_cover_letter_plan_findings, reconcile_resume_structure_findings
from app.delivery_checks import aggregate_experience
from app.reviewer_core import normalise_document_review
from app.resume_plan import _apply_bullet_budget, build_resume_curation_plan, ensure_resume_summary_contract, evaluate_resume_quality, validate_resume_content


def evidence(evidence_id, role, text, *, end="Dec 2025", organisation=None):
    return {
        "evidence_id": evidence_id,
        "evidence_type": "experience",
        "source_group_id": role,
        "source_section": f"Work Experience > {organisation or 'Fictional Organisation'} > {role}",
        "organization": organisation or "Fictional Organisation",
        "role_title": role,
        "source_text": text,
        "action": text,
        "time_period": {"start": "Jan 2024", "end": end},
        "evidence_quality": "high",
    }


class BulletBudgetTests(unittest.TestCase):
    def test_recent_and_recent_public_roles_receive_three_bullets_without_exceeding_capacity(self):
        criteria = [
            {"criteria_id": "C1", "criteria_text": "Coordinate fictional records", "criteria_type": "essential"},
            {"criteria_id": "C2", "criteria_text": "Prepare fictional reports", "criteria_type": "essential"},
        ]
        ckb = []
        role_specs = (
            ("Newest Role", "Dec 2026", "Fictional Company", 4),
            ("Public Role", "Dec 2025", "Department of Fictional Services", 4),
            ("Sparse Role", "Dec 2024", "Fictional Company", 2),
            ("Older Role", "Dec 2023", "Fictional Company", 8),
            ("Older Support A", "Dec 2022", "Fictional Company", 8),
            ("Older Support B", "Dec 2021", "Fictional Company", 8),
        )
        for role, end, organisation, count in role_specs:
            ckb.extend(evidence(f"{role}-{index}", role, f"Coordinated fictional record set {index}.", end=end, organisation=organisation)
                       for index in range(count))
        roles = []
        for order, (role, end, organisation, _count) in enumerate(role_specs):
            items = [item for item in ckb if item["role_title"] == role]
            roles.append({"role_marker": role, "source_section": items[0]["source_section"], "display_period": end,
                          "source_order": order, "include_role_header": True,
                          "selected_evidence_ids": [item["evidence_id"] for item in items]})
        evidence_by_id = {item["evidence_id"]: item for item in ckb}
        support = {
            item["evidence_id"]: (
                [("C1", "desirable", "adjacent")]
                if item["role_title"] in {"Newest Role", "Public Role", "Sparse Role"}
                else [("C1", "essential", "direct"), ("C2", "essential", "direct")]
            ) for item in ckb
        }
        capacity, _groups, _disposition = _apply_bullet_budget(roles, evidence_by_id, support, 430)
        caps = {role["role_marker"]: role["max_bullets"] for role in roles}
        self.assertGreaterEqual(caps["Newest Role"], 3)
        self.assertGreaterEqual(caps["Public Role"], 3)
        self.assertLessEqual(caps["Sparse Role"], 2)
        self.assertLessEqual(sum(caps.values()), capacity)
    def test_default_work_budget_assigns_integer_caps_and_records_every_overflow_decision(self):
        criteria = [{"criteria_id": "C1", "criteria_text": "Project coordination", "criteria_type": "essential"}]
        ckb = []
        ids = []
        for role_index in range(6):
            for fact_index in range(5):
                evidence_id = f"E{role_index}-{fact_index}"
                text = (f"Coordinated 25 project records in Atlas for team {role_index}." if fact_index == 0 else
                        f"Coordinated project task {fact_index} for team {role_index}.")
                ckb.append(evidence(evidence_id, f"Project Role {role_index}", text, end=f"Dec {2025-role_index}"))
                ids.append(evidence_id)
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ids, "match_type": "direct", "coverage": "strong"}]}

        plan = build_resume_curation_plan({"job_identity": {"role_title": "Project Officer"}, "criteria": criteria}, matches, ckb)

        visible = [role for role in plan["roles"] if role["include_role_header"]]
        self.assertTrue(all(type(role["max_bullets"]) is int for role in visible))
        self.assertEqual(sum(role["max_bullets"] for role in visible), 20)
        self.assertEqual(set(plan["evidence_disposition"]), set(ids))
        self.assertTrue(all(item["status"] in {"retained", "compressed", "omitted"} for item in plan["evidence_disposition"].values()))
        numeric = [value for key, value in plan["evidence_disposition"].items() if key.endswith("-0")]
        self.assertTrue(all(item["status"] != "omitted" for item in numeric))
        self.assertTrue(all(item.get("reason_code") for item in plan["evidence_disposition"].values() if item["status"] != "retained"))

    def test_incompatible_actions_are_not_combined_and_total_bullets_are_validated(self):
        ckb = [
            evidence("REPORT", "Coordinator", "Prepared monthly project reports."),
            evidence("TRAVEL", "Coordinator", "Arranged international travel and transport."),
        ]
        model = {"job_identity": {"role_title": "Coordinator"}, "criteria": [{"criteria_id": "C1", "criteria_text": "Project coordination", "criteria_type": "essential"}]}
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["REPORT", "TRAVEL"], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan(model, matches, ckb)
        self.assertFalse(any(set(group["evidence_ids"]) == {"REPORT", "TRAVEL"} for group in plan["bullet_groups"]))

        plan["work_experience_bullet_limit"] = 1
        content = "## Professional Summary\nCoordinator\n## Key Skills\n- Reports\n## Work Experience\n### Coordinator\nFictional Organisation | Jan 2024 - Dec 2025\n- Prepared reports.\n- Arranged travel."
        issues = validate_resume_content(content, plan, ["REPORT", "TRAVEL"])["issues"]
        self.assertIn("work_experience_bullet_limit_exceeded", {item["code"] for item in issues})

    def test_relevance_precedes_recency_and_sparse_input_is_not_padded(self):
        criteria = [
            {"criteria_id": "ESS", "criteria_text": "Project coordination", "criteria_type": "essential"},
            {"criteria_id": "ADJ", "criteria_text": "Transferable administration", "criteria_type": "desirable"},
        ]
        ckb = []
        direct_ids, adjacent_ids = [], []
        for role, bucket, end in (("Recent Direct", direct_ids, "Dec 2026"), ("Recent Adjacent", adjacent_ids, "Dec 2026"),
                                  ("Earlier Direct A", direct_ids, "Dec 2020"), ("Earlier Direct B", direct_ids, "Dec 2018")):
            for index in range(8):
                evidence_id = f"{role}-{index}"
                bucket.append(evidence_id)
                ckb.append(evidence(evidence_id, role, f"Coordinated distinct project item {index} for {role}.", end=end))
        matches = {"matches": [
            {"criteria_id": "ESS", "matched_evidence": direct_ids, "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "ADJ", "matched_evidence": adjacent_ids, "match_type": "inferred", "coverage": "partial"},
        ]}
        plan = build_resume_curation_plan({"job_identity": {"role_title": "Project Officer"}, "criteria": criteria}, matches, ckb)
        caps = {role["role_marker"]: role["max_bullets"] for role in plan["roles"]}
        self.assertGreater(caps["Recent Direct"], caps["Recent Adjacent"])

        sparse = build_resume_curation_plan(
            {"job_identity": {"role_title": "Officer"}, "criteria": criteria[:1]},
            {"matches": [{"criteria_id": "ESS", "matched_evidence": ["ONE"], "match_type": "direct", "coverage": "strong"}]},
            [evidence("ONE", "Only Role", "Coordinated one supported project fact across supplier schedules, records, meetings and action tracking.")],
        )
        self.assertEqual(sum(role["max_bullets"] for role in sparse["roles"]), 1)

    def test_employer_word_limit_recalculates_capacity(self):
        criteria = [{"criteria_id": "C1", "criteria_text": "Coordinate projects", "criteria_type": "essential"}]
        ckb = [evidence(f"E{i}", f"Role {i // 5}", f"Coordinated project records number {i}.") for i in range(30)]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [item["evidence_id"] for item in ckb], "match_type": "direct", "coverage": "strong"}]}
        default = build_resume_curation_plan({"job_identity": {"role_title": "Officer"}, "criteria": criteria}, matches, ckb)
        employer = build_resume_curation_plan(
            {"job_identity": {"role_title": "Officer"}, "criteria": criteria}, matches, ckb,
            maximum_words=600, maximum_words_source="employer_explicit", maximum_words_source_text="Maximum 600 words.",
        )
        self.assertLess(employer["work_experience_bullet_limit"], default["work_experience_bullet_limit"])
        self.assertEqual(employer["maximum_words"], 600)

    def test_date_numbers_are_not_distinctive_but_real_quantity_wins(self):
        criteria = [{"criteria_id": "C1", "criteria_text": "Coordinate records", "criteria_type": "essential"}]
        dated = [evidence(f"DATE{i}", "Officer", f"Coordinated records from Jan 2020 to Dec 2025 for case {chr(97 + i)}.") for i in range(21)]
        quantified = evidence("QUANTITY", "Officer", "Coordinated 35 supplier records each week.")
        ckb = dated + [quantified]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [item["evidence_id"] for item in ckb], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"job_identity": {"role_title": "Officer"}, "criteria": criteria}, matches, ckb)
        self.assertEqual(plan["evidence_disposition"]["QUANTITY"]["status"], "retained")

    def test_compression_requires_shared_action_and_object_and_records_no_content(self):
        criteria = [{"criteria_id": "C1", "criteria_text": "Coordinate records", "criteria_type": "essential"}]
        ckb = []
        for role_index in range(9):
            for fact_index in range(7):
                text = f"Coordinated supplier records for case {role_index}-{fact_index}."
                ckb.append(evidence(f"R{role_index}-{fact_index}", f"Role {role_index}", text))
        ckb.append(evidence("INCOMPATIBLE", "Role 0", "Prepared travel bookings for visitors."))
        blank = evidence("NO-CONTENT", "Role 0", "Context only.")
        blank.update(action="", source_text="Context only.")
        ckb.append(blank)
        ids = [item["evidence_id"] for item in ckb]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ids, "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"job_identity": {"role_title": "Officer"}, "criteria": criteria}, matches, ckb)
        disposition = plan["evidence_disposition"]
        self.assertLessEqual(sum(role["max_bullets"] for role in plan["roles"]), 20)
        self.assertTrue(any(value == {"status": "compressed", "reason_code": "compatible_same_role_fact"} for value in disposition.values()))
        self.assertEqual(disposition["INCOMPATIBLE"], {"status": "omitted", "reason_code": "work_experience_capacity"})
        self.assertEqual(disposition["NO-CONTENT"], {"status": "omitted", "reason_code": "no_bullet_content"})

    def test_nine_roles_and_fifty_eight_facts_stay_at_or_below_twenty_bullets(self):
        criteria = [{"criteria_id": "C1", "criteria_text": "Coordinate records", "criteria_type": "essential"}]
        ckb = [evidence(f"E{i}", f"Role {i % 9}", f"Coordinated record group {i} for fictional projects.") for i in range(58)]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [item["evidence_id"] for item in ckb], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"job_identity": {"role_title": "Officer"}, "criteria": criteria}, matches, ckb)
        self.assertLessEqual(sum(role["max_bullets"] for role in plan["roles"]), 20)

    def test_only_role_limit_blocks_and_requires_compression_when_omitted_evidence_is_used(self):
        plan = {
            "required_sections": [], "work_experience_bullet_limit": 2,
            "roles": [{"source_section": "Work > Fictional Organisation > Officer", "role_marker": "Officer", "employer_marker": "Fictional Organisation", "include_role_header": True, "max_bullets": 1}],
            "selected_evidence": [{"evidence_id": "KEEP"}, {"evidence_id": "DROP"}],
            "evidence_disposition": {"KEEP": {"status": "retained"}, "DROP": {"status": "omitted"}},
        }
        content = "## Work Experience\n### Officer\nFictional Organisation\n- First fact.\n- Second fact."
        validation = validate_resume_content(content, plan, ["KEEP", "DROP"])
        codes = {item["code"] for item in validation["issues"]}
        self.assertTrue({"role_bullet_limit_exceeded", "omitted_evidence_used"} <= codes)
        review = reconcile_resume_structure_findings({"results": []}, plan, validation["issues"], content)
        fixes = {item["issue_type"]: item["fix_type"] for item in classify_resume_review_errors(review)}
        self.assertEqual(fixes["role_bullet_limit_exceeded"], "compress_or_delete")
        self.assertNotIn("omitted_evidence_used", fixes)

    def test_summary_authorised_omitted_evidence_is_allowed_and_other_omissions_are_advisory(self):
        plan = {
            "required_sections": [], "roles": [],
            "selected_evidence": [{"evidence_id": value} for value in ("ANCHOR", "ENVIRONMENT", "OTHER")],
            "evidence_disposition": {
                "ANCHOR": {"status": "omitted", "reason_code": "work_experience_capacity"},
                "ENVIRONMENT": {"status": "omitted", "reason_code": "work_experience_capacity"},
                "OTHER": {"status": "omitted", "reason_code": "work_experience_capacity"},
            },
            "summary_contract": {
                "anchors": [{"evidence_ids": ["ANCHOR"]}],
                "work_environment": {"evidence_ids": ["ENVIRONMENT"]},
            },
        }
        allowed = validate_resume_content("## Work Experience\n", plan, ["ANCHOR", "ENVIRONMENT"])["issues"]
        blocked = validate_resume_content("## Work Experience\n", plan, ["OTHER"])["issues"]
        self.assertNotIn("omitted_evidence_used", {item["code"] for item in allowed})
        finding = next(item for item in blocked if item["code"] == "omitted_evidence_used")
        self.assertFalse(finding["blocks_release"])
        self.assertEqual(finding["severity"], "advisory")


class SummaryContractTests(unittest.TestCase):
    def test_tenure_scope_requires_immediate_contract_environment(self):
        claim = "11+ years of total employment experience"
        contract = {"target_role": "Business Administration Manager", "allowed_experience_claim": claim,
                    "work_environment": {"text": "public-sector administration", "evidence_ids": ["PUBLIC"]}}
        plan = {"summary_contract": contract}
        opening = "## Professional Summary\nBusiness Administration Manager with " + claim
        for suffix in (" across public-sector administration and project support.",
                       " across public-sector administration.", " in public-sector administration.",
                       " within public-sector administration."):
            result = evaluate_resume_quality(opening + suffix, plan)
            self.assertEqual(result["status"], "fail")
            self.assertEqual([item["type"] for item in result["issues"]], ["summary_tenure_scope_expanded"])
            self.assertTrue(result["issues"][0]["blocks_release"])
        for suffix in (".", " of public-sector administration.", " across project support.",
                       ", including project and finance administration roles.", " in public-sector administrations.",
                       ". At the Department of Communities - Disability Services, checked invoice amounts and codes against supporting records, entered information into Excel and reviewed entries before uploading journals to the system.",
                       ". At Fictional Authority, maintained registers in public-sector administration."):
            text = opening + suffix
            self.assertEqual(ensure_resume_summary_contract(text, plan), text)
            self.assertEqual(evaluate_resume_quality(text, plan)["issues"], [])
        del contract["work_environment"]
        self.assertEqual(evaluate_resume_quality(opening + " across public-sector administration.", plan)["issues"], [])

    def test_summary_keeps_original_and_supplies_only_missing_contract_parts(self):
        claim = "8+ years of total employment experience"
        role = "Fictional Coordinator"
        plan = {"summary_contract": {"target_role": role, "allowed_experience_claim": claim}}
        for body in (f"I bring {claim}.", f"Targeting {role} roles. Coordinated events.",
                     f"Targeting {role} roles. I bring {claim}."):
            original = "## Professional Summary\n" + body
            fixed = ensure_resume_summary_contract(original, plan)
            self.assertIn(body, fixed)
            self.assertEqual(fixed.count(claim), 1)
            self.assertEqual(fixed.count(role), 1)
            self.assertEqual(ensure_resume_summary_contract(fixed, plan), fixed)
            self.assertFalse(evaluate_resume_quality(fixed, plan)["issues"])

    def test_summary_contract_sentence_is_inserted_once_without_rewriting_model_text(self):
        plan = {"summary_contract": {"target_role": "Fictional Project Officer",
                                      "allowed_experience_claim": "11+ years of total employment experience"}}
        original = "## Professional Summary\nExperienced in fictional coordination.\n## Work Experience\n- Kept unchanged."
        fixed = ensure_resume_summary_contract(original, plan)
        self.assertIn("Targeting Fictional Project Officer roles with 11+ years of total employment experience.\nExperienced", fixed)
        self.assertEqual(ensure_resume_summary_contract(fixed, plan), fixed)
        self.assertEqual(ensure_resume_summary_contract(original, {"summary_contract": {}}), original)

    def test_summary_contract_checks_first_sentence_length_and_bullet_copying(self):
        plan = {"summary_contract": {"target_role": "Fictional Project Officer",
                                      "allowed_experience_claim": "11+ years of total employment experience"},
                "roles": [], "source_groups": [], "selected_evidence": []}
        cases = {
            "missing_role": "## Professional Summary\n11+ years of total employment experience supporting projects.",
            "role_second": "## Professional Summary\n11+ years of total employment experience supporting projects. Fictional Project Officer.",
            "missing_tenure": "## Professional Summary\nFictional Project Officer supporting projects.",
        }
        self.assertIn("summary_target_role_missing", {x["type"] for x in evaluate_resume_quality(cases["missing_role"], plan)["issues"]})
        self.assertIn("summary_target_role_missing", {x["type"] for x in evaluate_resume_quality(cases["role_second"], plan)["issues"]})
        self.assertIn("summary_experience_claim_missing", {x["type"] for x in evaluate_resume_quality(cases["missing_tenure"], plan)["issues"]})
        long_summary = "## Professional Summary\nFictional Project Officer with 11+ years of total employment experience " + " ".join(["supported"] * 65)
        long_issue = next(x for x in evaluate_resume_quality(long_summary, plan)["issues"] if x["type"] == "summary_too_long")
        self.assertFalse(long_issue["blocks_release"])
        copied = ("## Professional Summary\nFictional Project Officer with 11+ years of total employment experience coordinated fictional monthly project records accurately.\n"
                  "## Work Experience\n### Officer\nFictional Organisation\n- Coordinated fictional monthly project records accurately.")
        copy_issue = next(x for x in evaluate_resume_quality(copied, plan)["issues"] if x["type"] == "summary_bullet_repetition")
        self.assertFalse(copy_issue["blocks_release"])
        good = "## Professional Summary\nFictional Project Officer with 11+ years of total employment experience supporting evidence-based coordination."
        guarded = {"summary_target_role_missing", "summary_experience_claim_missing", "summary_too_long", "summary_bullet_repetition"}
        self.assertFalse(guarded & {x["type"] for x in evaluate_resume_quality(good, plan)["issues"]})
    def test_deterministic_resume_limits_survive_review_normalisation(self):
        raw = {"status": "fail", "issues": [
            {"type": name, "description": "Synthetic deterministic failure.",
             "recommended_action": "Compress or delete.", "blocks_release": True}
            for name in ("omitted_evidence_used", "work_experience_bullet_limit_exceeded", "role_bullet_limit_exceeded")
        ]}
        review = normalise_document_review(raw, "tailored_resume")
        findings = review["results"][0]["issues"]
        self.assertEqual([item["type"] for item in findings], [
            "omitted_evidence_used", "work_experience_bullet_limit_exceeded", "role_bullet_limit_exceeded",
        ])
        self.assertFalse(findings[0]["blocks_release"])
        self.assertTrue(all(item["blocks_release"] for item in findings[1:]))

    def test_summary_contract_uses_verified_identity_exact_aggregate_and_supported_anchors(self):
        ckb = [evidence("ADMIN", "Executive Support Officer", "Coordinated project records and stakeholder reports, maintained action registers, prepared meeting papers, and followed up agreed actions with internal teams.", organisation="Department of Fictional Projects")]
        model = {"job_identity": {"role_title": "Executive Support Officer"}, "criteria": [
            {"criteria_id": "C1", "criteria_text": "Coordinate project records", "criteria_type": "essential"},
        ]}
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["ADMIN"], "match_type": "direct", "coverage": "strong"}]}
        aggregate = {"allowed_claim": "11+ years of total employment experience"}
        plan = build_resume_curation_plan(model, matches, ckb, aggregate_experience=aggregate)

        contract = plan["summary_contract"]
        self.assertEqual(contract["target_role"], "Executive Support Officer")
        self.assertEqual(contract["allowed_experience_claim"], aggregate["allowed_claim"])
        self.assertEqual(len(contract["anchors"]), 1)
        self.assertEqual(contract["work_environment"]["evidence_ids"], ["ADMIN"])

        good = "## Professional Summary\nExecutive Support Officer with 11+ years of total employment experience coordinating project records."
        bad = "## Professional Summary\nExecutive Support Officer with 12 years of Executive Support Officer experience coordinating project records."
        self.assertFalse({"summary_target_role_missing", "summary_experience_claim_changed", "summary_tenure_attached_to_title"} &
                         {issue["type"] for issue in evaluate_resume_quality(good, plan)["issues"]})
        bad_types = {issue["type"] for issue in evaluate_resume_quality(bad, plan)["issues"]}
        self.assertTrue({"summary_experience_claim_changed", "summary_tenure_attached_to_title"} <= bad_types)
        word_types = {issue["type"] for issue in evaluate_resume_quality(
            "## Professional Summary\nExecutive Support Officer with eleven years of Executive Support Officer experience.", plan,
        )["issues"]}
        self.assertTrue({"summary_experience_claim_changed", "summary_tenure_attached_to_title"} <= word_types)

    def test_uncertain_aggregate_omits_tenure(self):
        plan = build_resume_curation_plan({"job_identity": {"role_title": "Officer"}, "criteria": []}, {"matches": []}, [], aggregate_experience={"allowed_claim": None})
        self.assertNotIn("allowed_experience_claim", plan["summary_contract"])
        self.assertNotIn("work_environment", plan["summary_contract"])
        self.assertEqual(plan["summary_contract"]["tenure_omitted_reason"], "aggregate_claim_unavailable")

    def test_missing_verified_job_title_has_no_target_and_does_not_block(self):
        plan = build_resume_curation_plan({"position_title": "Unverified Saved Title", "criteria": []}, {"matches": []}, [])
        self.assertNotIn("target_role", plan["summary_contract"])
        issues = evaluate_resume_quality("## Professional Summary\nEvidence-backed summary.", plan)["issues"]
        self.assertNotIn("summary_target_role_missing", {item["type"] for item in issues})

    def test_real_aggregate_output_enters_both_contracts(self):
        ckb = [evidence("TENURE", "Project Officer", "Coordinated fictional project records.")]
        ckb[0]["time_period"] = {"start": "Jan 2010", "end": "Dec 2021"}
        aggregate = aggregate_experience(ckb, today=date(2026, 12, 9))
        model = {"job_identity": {"role_title": "Project Officer"}, "criteria": [{"criteria_id": "C1", "criteria_text": "Coordinate records", "criteria_type": "essential"}]}
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["TENURE"], "match_type": "direct", "coverage": "strong"}]}
        resume = build_resume_curation_plan(model, matches, ckb, aggregate_experience=aggregate)
        letter = build_cover_letter_plan(model, matches, ckb, aggregate_experience=aggregate)
        self.assertEqual(aggregate["allowed_claim"], "11+ years of total employment experience")
        self.assertEqual(resume["summary_contract"]["allowed_experience_claim"], aggregate["allowed_claim"])
        self.assertEqual(letter["opening_contract"]["allowed_experience_claim"], aggregate["allowed_claim"])


class CoverLetterNarrativeTests(unittest.TestCase):
    def test_opening_identity_is_inserted_without_rewriting_role_detail(self):
        plan = {"job_identity": {"role_title": "Fictional Officer", "organisation_display_name": "Fictional Agency"},
                "opening_contract": {"allowed_job_identity_fields": ["role_title", "hiring_organisation"]}}
        original = ("Dear Hiring Manager\n\nI bring 11+ years of total employment experience, including support at "
                    "Example Corp from November 2017 to January 2019.\n\nI coordinated fictional records.")
        fixed = ensure_cover_letter_opening(original, plan)
        self.assertIn("Please consider my application for the Fictional Officer position at Fictional Agency.\nI bring", fixed)
        self.assertIn(original.split("\n\n", 1)[1], fixed)
        self.assertEqual(ensure_cover_letter_opening(fixed, plan), fixed)

    def test_closed_date_range_is_not_current_employment_but_current_phrases_still_block(self):
        ckb = [evidence("PAST", "Executive Support", "Supported fictional leaders.", end="Jan 2019", organisation="Example Corp")]
        ckb[0]["time_period"]["start"] = "Nov 2017"
        plan = {"selected_evidence": [{"evidence_id": "PAST"}], "priorities": [], "job_identity": {}}
        closed = ("I bring 11+ years of total employment experience, including executive support at "
                  "Example Corp from November 2017 to January 2019.")
        self.assertNotIn("contradiction", {item["type"] for item in cover_letter_contract_issues(closed, ckb, plan, date(2026, 12, 11))})
        for sentence in ("I currently work at Example Corp.", "I am working at Example Corp.", "My current role at Example Corp involves support."):
            self.assertIn("contradiction", {item["type"] for item in cover_letter_contract_issues(sentence, ckb, plan, date(2026, 12, 11))})
        self.assertIn("contradiction", {item["type"] for item in cover_letter_contract_issues("I currently work at Example Corp from November 2017.", ckb, plan, date(2026, 12, 11))})
        self.assertIn("contradiction", {item["type"] for item in cover_letter_contract_issues("I work at Example Corp from November 2017 to February 2019.", ckb, plan, date(2026, 12, 11))})

    def test_opening_role_detail_is_advisory_and_preserved(self):
        ckb = [evidence("PAST", "Support Officer", "Supported fictional records.", end="Jan 2019", organisation="Example Corp")]
        plan = {"selected_evidence": [{"evidence_id": "PAST"}], "priorities": [], "job_identity": {}}
        content = "I supported Example Corp from November 2017 to January 2019.\n\nI coordinated records."
        issue = next(item for item in cover_letter_contract_issues(content, ckb, plan, date(2026, 12, 11)) if item["type"] == "opening_contains_role_detail")
        self.assertFalse(issue["blocks_release"])
        self.assertEqual(issue["recommended_action"], "The opening paragraph contains role detail; consider moving it to the matching experience paragraph.")

    def test_unmatched_priority_is_recorded_without_forcing_an_unrelated_slot(self):
        model = {"job_identity": {"role_title": "Officer"}, "criteria": [{"criteria_id": "C1", "criteria_text": "Prepare fictional correspondence", "criteria_type": "essential"}]}
        ckb = [evidence("E1", "Officer", "Coordinated internal meetings and actions.")]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [], "match_type": "insufficient", "coverage": "weak"}]}
        plan = build_cover_letter_plan(model, matches, ckb)
        self.assertEqual(plan["unassigned_priority_ids"], ["C1"])
        self.assertFalse(any(slot.get("assigned_priority_ids") for slot in plan["narrative_plan"]))
        issue = next(item for item in cover_letter_contract_issues("I coordinated internal meetings.", ckb, plan)
                     if item.get("requirement_id") == "C1")
        self.assertFalse(issue["blocks_release"])

    def test_cover_letter_length_and_requirement_recap_are_advisory(self):
        plan = {"priorities": [{"criteria_id": "C1", "requirement": "Maintain fictional records accurately",
                                  "match_type": "direct", "coverage": "strong", "selected_evidence_ids": []}],
                "selected_evidence": [], "job_identity": {}}
        long_letter = " ".join(["word"] * 451)
        issue = next(x for x in cover_letter_contract_issues(long_letter, [], plan) if x["type"] == "cover_letter_too_long")
        self.assertFalse(issue["blocks_release"])
        for opening in ("The advertised role requires", "The role requires", "The position requires"):
            issues = cover_letter_contract_issues(f"Dear Hiring Manager\n\n{opening} careful coordination.", [], plan)
            repeated = next(x for x in issues if x["type"] == "jd_wording_repeated")
            self.assertFalse(repeated["blocks_release"])
        quoted = cover_letter_contract_issues('Dear Hiring Manager\n\nThe advertisement states "The role requires careful coordination".', [], plan)
        normal = cover_letter_contract_issues("Dear Hiring Manager\n\nI coordinated fictional records for a project team.", [], plan)
        self.assertNotIn("jd_wording_repeated", {x["type"] for x in quoted})
        self.assertNotIn("jd_wording_repeated", {x["type"] for x in normal})
    def setUp(self):
        self.model = {"job_identity": {
            "role_title": "Project Officer", "department_full_name": "Department of Fictional Services",
            "position_number": "POS-100", "location": "Example City",
        }, "criteria": [
            {"criteria_id": "C1", "criteria_text": "Coordinate stakeholder meetings and actions", "criteria_type": "essential"},
            {"criteria_id": "C2", "criteria_text": "Maintain accurate project records", "criteria_type": "essential"},
            {"criteria_id": "C3", "criteria_text": "Prepare clear reports", "criteria_type": "essential"},
        ]}
        self.ckb = [
            evidence("STRONG", "Project Coordinator", "Coordinated stakeholder meetings and action registers.", end="Dec 2025", organisation="Fictional Projects"),
            evidence("GOV", "Administration Officer", "Maintained project records in a public-sector department.", end="Nov 2026", organisation="Department of Fictional Administration"),
            evidence("EARLY", "Reporting Assistant", "Prepared clear monthly reports.", end="Dec 2020", organisation="Fictional Reports"),
        ]
        self.matches = {"matches": [
            {"criteria_id": "C1", "matched_evidence": ["STRONG"], "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "C2", "matched_evidence": ["GOV"], "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "C3", "matched_evidence": ["EARLY"], "match_type": "direct", "coverage": "strong"},
        ]}

    def test_six_ordered_slots_assign_top_priorities_and_distinct_recent_public_source(self):
        resume = {"selected_evidence": [{"evidence_id": value, "curation_action": "feature", "evidence_framing": "direct"} for value in ("STRONG", "GOV", "EARLY")]}
        allocation = build_evidence_allocation(resume, {"items": []}, self.ckb, {"requirements": []})
        profile = SimpleNamespace(target_direction="", motivation="", writing_tone="natural_professional", preferences_notes="")
        plan = build_cover_letter_plan(self.model, self.matches, self.ckb, profile, evidence_allocation=allocation,
                                       aggregate_experience={"allowed_claim": "9+ years of total employment experience"})
        slots = plan["narrative_plan"]
        self.assertEqual([slot["section"] for slot in slots], [
            "opening", "strongest_relevant_experience", "stakeholder_coordination",
            "recent_public_sector_experience", "earlier_experience", "motivation_and_close",
        ])
        self.assertTrue(all("required" in slot and "selected_evidence_ids" in slot and "allowed_job_identity_fields" in slot and "sentence_budget" in slot for slot in slots))
        self.assertEqual(next(slot for slot in slots if slot["section"] == "recent_public_sector_experience")["selected_evidence_ids"], ["GOV"])
        self.assertNotEqual(next(slot for slot in slots if slot["section"] == "strongest_relevant_experience")["selected_evidence_ids"], ["GOV"])
        assigned = [criterion for slot in slots for criterion in slot.get("assigned_priority_ids", [])]
        self.assertEqual(sorted(assigned), ["C1", "C2", "C3"])
        priority_by_id = {item["criteria_id"]: item for item in plan["priorities"]}
        self.assertTrue(all(
            set(slot["selected_evidence_ids"]) & set(priority_by_id[criterion]["candidate_evidence_ids"])
            for slot in slots for criterion in slot.get("assigned_priority_ids", [])
        ))
        self.assertEqual(plan["opening_contract"]["allowed_experience_claim"], "9+ years of total employment experience")

    def test_copied_job_wording_is_advisory_and_applicant_fact_instruction_is_used(self):
        plan = build_cover_letter_plan(self.model, self.matches, self.ckb)
        copied = "I coordinate stakeholder meetings and actions for the advertised role."
        issues = cover_letter_contract_issues(copied, self.ckb, plan)
        repeated = [item for item in issues if item["type"] == "jd_wording_repeated"]
        self.assertEqual(len(repeated), 1)
        self.assertFalse(repeated[0]["blocks_release"])
        self.assertIn("applicant fact", repeated[0]["recommended_action"].lower())
        quoted = 'The advertisement states "coordinate stakeholder meetings and actions".'
        self.assertNotIn("jd_wording_repeated", {item["type"] for item in cover_letter_contract_issues(quoted, self.ckb, plan)})

    def test_cover_letter_tenure_cannot_be_attached_to_a_title(self):
        plan = build_cover_letter_plan(
            self.model, self.matches, self.ckb,
            aggregate_experience={"allowed_claim": "9+ years of total employment experience"},
        )
        good = "I offer 9+ years of total employment experience."
        bad = "I offer 9+ years of Project Officer experience."
        self.assertFalse(any("duration" in item["description"] for item in cover_letter_contract_issues(good, self.ckb, plan)))
        self.assertTrue(any("specific title" in item["description"] for item in cover_letter_contract_issues(bad, self.ckb, plan)))

    def test_tenure_checks_opening_only_and_recognises_number_words(self):
        plan = build_cover_letter_plan(
            self.model, self.matches, self.ckb,
            aggregate_experience={"allowed_claim": "11+ years of total employment experience"},
        )
        late_body = "I offer 11+ years of total employment experience.\n\nA referee described eleven years of service in another context."
        bad_opening = "I offer eleven years of Project Officer experience.\n\nI coordinated fictional records."
        self.assertFalse(any("specific title" in item["description"] for item in cover_letter_contract_issues(late_body, self.ckb, plan)))
        self.assertTrue(any("specific title" in item["description"] for item in cover_letter_contract_issues(bad_opening, self.ckb, plan)))

    def test_public_sector_detection_uses_employer_and_prefers_current_record(self):
        private = evidence("PRIVATE", "Coordinator", "Liaised with Department of Fictional Services while coordinating schedules, records, reports, and action registers.", organisation="Fictional Private Ltd")
        older = evidence("OLD-GOV", "Officer", "Maintained records, prepared reports, coordinated meetings, and followed up actions.", end="Dec 2024", organisation="Department of Fictional Records")
        current = evidence("CURRENT-GOV", "Officer", "Coordinated actions, maintained registers, prepared reports, and followed up stakeholder decisions.", end="", organisation="Fictional Public Service")
        ckb = [private, older, current]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["PRIVATE", "OLD-GOV", "CURRENT-GOV"], "match_type": "direct", "coverage": "strong"}]}
        model = {"job_identity": {"role_title": "Officer"}, "criteria": [{"criteria_id": "C1", "criteria_text": "Coordinate actions", "criteria_type": "essential"}]}
        plan = build_cover_letter_plan(model, matches, ckb)
        slot = next(item for item in plan["narrative_plan"] if item["section"] == "recent_public_sector_experience")
        self.assertEqual(slot["selected_evidence_ids"], ["CURRENT-GOV"])
        self.assertNotIn("PRIVATE", slot["selected_evidence_ids"])
        resume = build_resume_curation_plan(model, matches, ckb)
        self.assertNotIn("PRIVATE", resume["summary_contract"]["work_environment"]["evidence_ids"])
        self.assertIn("CURRENT-GOV", resume["summary_contract"]["work_environment"]["evidence_ids"])
        mixed = build_resume_curation_plan(model, matches, [private, current])
        self.assertEqual(mixed["summary_contract"]["work_environment"]["evidence_ids"], ["CURRENT-GOV"])

    def test_no_public_employer_marks_recent_slot_not_available(self):
        private = evidence("PRIVATE", "Coordinator", "Worked with Department of Fictional Services.", organisation="Fictional Private Ltd")
        model = {"job_identity": {"role_title": "Officer"}, "criteria": [{"criteria_id": "C1", "criteria_text": "Coordinate actions", "criteria_type": "essential"}]}
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["PRIVATE"], "match_type": "direct", "coverage": "strong"}]}
        plan = build_cover_letter_plan(model, matches, [private])
        slot = next(item for item in plan["narrative_plan"] if item["section"] == "recent_public_sector_experience")
        self.assertEqual(slot["status"], "not_available")
        self.assertEqual(slot["selected_evidence_ids"], [])

    def test_long_public_employer_name_is_detected_from_organization_or_source_section(self):
        employer = "Department of Fictional Communities - Disability Services, Example State Government"
        explicit = evidence("EXPLICIT", "Finance Admin", "Maintained finance records and reconciled fictional invoices.", organisation=employer)
        section_only = evidence("SECTION", "Finance Admin", "Prepared finance reports and tracked fictional payments.", organisation=employer)
        section_only["organization"] = ""
        section_only["source_section"] = f"Work Experience > {employer} > Finance Admin"
        model = {"job_identity": {"role_title": "Project Officer"}, "criteria": [
            {"criteria_id": "C1", "criteria_text": "Maintain accurate finance records", "criteria_type": "essential"},
        ]}
        for item in (explicit, section_only):
            with self.subTest(evidence_id=item["evidence_id"]):
                matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [item["evidence_id"]], "match_type": "direct", "coverage": "strong"}]}
                plan = build_cover_letter_plan(model, matches, [item])
                slot = next(value for value in plan["narrative_plan"] if value["section"] == "recent_public_sector_experience")
                self.assertEqual(slot["selected_evidence_ids"], [item["evidence_id"]])


class CrossDocumentEvidenceTests(unittest.TestCase):
    def test_policy_labels_relevant_resume_candidate_and_pack_exposes_only_permitted_ids(self):
        model = {"criteria": [{"criteria_id": "C1", "criteria_text": "Stakeholder coordination", "criteria_type": "essential"}]}
        ckb = [evidence("SELECTED", "Officer", "Coordinated stakeholders across project meetings and documented actions."), evidence("OTHER", "Coordinator", "Coordinated stakeholder actions across supplier and team meetings."), evidence("CANDIDATE", "Assistant", "Coordinated stakeholders."), evidence("UNRELATED", "Clerk", "Filed archives.")]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["SELECTED", "OTHER", "CANDIDATE"], "match_type": "direct", "coverage": "strong"}]}
        resume = {"selected_evidence": [{"evidence_id": "CANDIDATE", "curation_action": "feature", "evidence_framing": "direct"}]}
        allocation = build_evidence_allocation(resume, {"items": []}, ckb, {"requirements": []})
        plan = build_cover_letter_plan(model, matches, ckb, evidence_allocation=allocation)
        policy = plan["document_evidence_policy"]
        self.assertIn("CANDIDATE", policy["candidate"])
        self.assertIn("UNRELATED", policy["prohibited"])
        pack = cover_letter_evidence_pack(json.dumps(ckb), json.dumps(plan))
        self.assertEqual({item["evidence_id"] for item in pack}, set(policy["selected"]) | set(policy["candidate"]))
        self.assertEqual({item["_document_evidence_status"] for item in pack}, {"selected", "candidate"})

    def test_candidate_use_is_advisory_but_prohibited_use_stays_blocking(self):
        plan = {"priorities": [], "document_evidence_policy": {
            "selected": ["SELECTED"], "candidate": ["CANDIDATE"], "prohibited": ["PROHIBITED"],
        }, "narrative_plan": [{"section": "strongest_relevant_experience", "candidate_evidence_ids": ["CANDIDATE"]}]}
        raw = {"status": "fail", "issues": [
            {"type": "unmatched_evidence_used", "description": "Candidate source used.", "evidence_id": "CANDIDATE", "narrative_slot": "strongest_relevant_experience", "location": "paragraph", "recommended_action": "Remove it."},
            {"type": "unmatched_evidence_used", "description": "Prohibited source used.", "evidence_id": "PROHIBITED", "location": "paragraph", "recommended_action": "Remove it."},
        ]}
        review = reconcile_cover_letter_plan_findings(normalise_document_review(raw, "cover_letter"), plan)
        issues = review["results"][0]["issues"]
        candidate = next(item for item in issues if item.get("evidence_id") == "CANDIDATE")
        prohibited = next(item for item in issues if item.get("evidence_id") == "PROHIBITED")
        self.assertEqual(candidate["type"], "plan_deviation")
        self.assertFalse(candidate["blocks_release"])
        self.assertEqual(prohibited["type"], "unmatched_evidence_used")
        self.assertTrue(prohibited["blocks_release"])

    def test_candidate_used_outside_its_declared_slot_remains_blocking(self):
        plan = {"priorities": [], "document_evidence_policy": {"selected": [], "candidate": ["CANDIDATE"], "prohibited": []},
                "narrative_plan": [{"section": "stakeholder_coordination", "candidate_evidence_ids": ["CANDIDATE"]}]}
        raw = {"status": "fail", "issues": [{
            "type": "unmatched_evidence_used", "description": "Candidate used in another slot.",
            "evidence_id": "CANDIDATE", "narrative_slot": "earlier_experience",
            "location": "paragraph", "recommended_action": "Remove it.",
        }]}
        review = reconcile_cover_letter_plan_findings(normalise_document_review(raw, "cover_letter"), plan)
        issue = review["results"][0]["issues"][0]
        self.assertEqual(issue["type"], "unmatched_evidence_used")
        self.assertTrue(issue["blocks_release"])


if __name__ == "__main__":
    unittest.main()
