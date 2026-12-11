import json
import unittest
from datetime import date
from types import SimpleNamespace

from app.cover_letter_plan import COVER_LETTER_PLAN_SCHEMA_VERSION, build_cover_letter_plan, cover_letter_contract_issues, cover_letter_evidence_pack, cover_letter_identity_issues, selected_cover_letter_evidence_ids
from app.evidence_allocation import build_evidence_allocation


class CoverLetterPlanTests(unittest.TestCase):
    def test_verified_identity_fields_have_tiered_deterministic_findings(self):
        identity = {"department_full_name": "Department of Fictional Services", "role_title": "Project Officer",
                    "position_number": "POS-12345", "location": "Example City"}
        content = "PROJECT OFFICER — DEPARTMENT OF FICTIONAL SERVICES\nI am applying for the role."

        issues = cover_letter_identity_issues(content, identity)

        self.assertEqual({issue["field"] for issue in issues}, {"position_number", "location"})
        self.assertTrue(all(not issue["blocks_release"] for issue in issues))
        complete = "Project Officer, Department of Fictional Services, POS 12345, Example City"
        self.assertEqual(cover_letter_identity_issues(complete, identity), [])

        blocking = cover_letter_identity_issues("Unrelated application", identity)
        self.assertEqual({issue["field"] for issue in blocking if issue["blocks_release"]}, {"department_full_name", "role_title"})
    def test_structural_employer_and_tense_checks(self):
        ckb = [{"evidence_id": "FIN", "source_section": "Work Experience > Department of Communities > Officer",
                "time_period": {"end": "Aug 2026"}}]
        selected = {"selected_evidence": [{"evidence_id": "FIN"}]}
        probes = [
            "At Department of Communities, I support financial operations.",
            "I coordinate monthly reporting at Department of Communities.",
            "I, within Department of Communities, oversee supplier reconciliations.",
            "Across the team at Department of Communities, we regularly streamline reporting.",
            "In my current role at Department of Communities, I manage records.",
            "At Department of Communities, I currently work on reporting.",
            "At Department of\nCommunities, I support reporting.",
        ]
        for text in probes:
            for plan, expected in (({}, {"contradiction", "unmatched_evidence_used"}), (selected, {"contradiction"})):
                with self.subTest(text=text, selected=bool(plan)):
                    issues = cover_letter_contract_issues(text, ckb, plan, date(2026, 9, 4))
                    self.assertEqual({i["type"] for i in issues if i["type"] != "opening_contains_role_detail"}, expected)
        for text in [
            "At Department of Communities, I supported financial operations.",
            "At Department of Communities, I led reporting and wrote summaries.",
            "At Department of Communities, I was responsible for reports.",
            "At Department of Communities, I've supported reporting.",
            "At Department of Communities, I would support reporting.",
            "At Department of Communities, I worked on reports. I manage a different team now.",
        ]:
            with self.subTest(past=text):
                self.assertFalse(any(i["type"] != "opening_contains_role_detail" for i in cover_letter_contract_issues(text, ckb, selected, date(2026, 9, 4))))
        text = probes[0]
        for end, as_of, conflict in [
            ("Present", date(2026, 9, 4), False), ("ongoing", date(2026, 9, 4), False),
            ("current", date(2026, 9, 4), False), ("now", date(2026, 9, 4), False),
            ("Aug 2026", date(2026, 8, 15), False), ("2026", date(2026, 9, 4), False),
            ("2026-09-04", date(2026, 9, 4), False), ("2026-09-03", date(2026, 9, 4), True),
            ("August 2026", date(2026, 9, 4), True), ("2026-08", date(2026, 9, 4), True),
            ("2025", date(2026, 9, 4), True), ("", date(2026, 9, 4), False),
        ]:
            ckb[0]["time_period"]["end"] = end
            with self.subTest(end=end, as_of=as_of):
                self.assertEqual(any(i["type"] != "opening_contains_role_detail" for i in cover_letter_contract_issues(text, ckb, selected, as_of)), conflict)

    def test_employer_whitelist_uses_body_and_longest_whole_name(self):
        ckb = [{"evidence_id": name, "organization": name} for name in ("ABC", "ABC Services", "Art")]
        plan = {"selected_evidence": [{"evidence_id": "ABC Services"}]}
        for text in ["ABC Services is mentioned in passing.", "I enjoy participating in events.",
                     "ABC\nDear Hiring Manager,\nABC Services is mentioned.\nYours faithfully,\nArt"]:
            with self.subTest(text=text):
                self.assertFalse(any(i["type"] != "opening_contains_role_detail" for i in cover_letter_contract_issues(text, ckb, plan)))
        for text in ["ABC is mentioned in passing.", "An aside about ABC: reporting matters.", "ART provides services."]:
            with self.subTest(text=text):
                self.assertEqual([i["type"] for i in cover_letter_contract_issues(text, ckb, plan) if i["type"] != "opening_contains_role_detail"], ["unmatched_evidence_used"])

    def test_no_selection_criteria_context_still_selects_grounded_differentiator(self):
        resume = {"selected_evidence": [{"evidence_id": "EV1", "curation_action": "feature", "evidence_framing": "direct"}]}
        decision = {"requirements": [{"criteria_id": "C1", "importance": "essential", "evidence_classification": "verified_match", "matched_evidence": ["EV1"]}]}
        allocation = build_evidence_allocation(resume, {"items": []}, self.ckb, decision)
        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, evidence_allocation=allocation)
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EV1", "EV2"])

    def setUp(self):
        self.job_model = {"criteria": [
            {"criteria_id": "C1", "criteria_text": "Stakeholder engagement", "criteria_type": "essential"},
            {"criteria_id": "C2", "criteria_text": "Government reporting", "criteria_type": "essential"},
            {"criteria_id": "C3", "criteria_text": "Procurement", "criteria_type": "desirable"},
        ]}
        self.matches = {"matches": [
            {"criteria_id": "C1", "matched_evidence": ["EV1"], "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "C2", "matched_evidence": ["EV2"], "match_type": "direct", "coverage": "partial"},
            {"criteria_id": "C3", "matched_evidence": [], "match_type": "insufficient", "coverage": "weak"},
        ]}
        self.ckb = [
            {"evidence_id": "EV1", "source_section": "Work Experience > Agency > Officer"},
            {"evidence_id": "EV2", "source_section": "Project > Reporting improvement"},
        ]

    def test_plan_prioritises_strong_requirements_and_selects_at_most_two_evidence_items(self):
        profile = SimpleNamespace(
            target_direction="Government project roles", motivation="Improve public services",
            writing_tone="concise_direct", preferences_notes="One page",
        )

        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, profile)

        self.assertEqual(COVER_LETTER_PLAN_SCHEMA_VERSION, "2.0")
        self.assertEqual(plan["priorities"][0]["criteria_id"], "C1")
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EV1", "EV2"])
        self.assertEqual(plan["evidence_gaps"], ["C3"])
        self.assertLessEqual(sum(item["sentence_budget"] for item in plan["narrative_plan"]), 15)
        self.assertEqual(plan["declared_intent"]["source"], "user_declared_intent_not_career_evidence")
        self.assertEqual(selected_cover_letter_evidence_ids(plan), {"EV1", "EV2"})

    def test_plan_prefers_evidence_not_already_detailed_in_selection_criteria(self):
        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, evidence_already_detailed=["EV1"])

        self.assertEqual(plan["selected_evidence"][0]["evidence_id"], "EV2")
        self.assertFalse(plan["selected_evidence"][0]["previously_detailed"])

    def test_plan_prefers_specific_case_before_recency_when_priority_coverage_is_equal(self):
        job_model = {"criteria": [{
            "criteria_id": "C1", "criteria_text": "Stakeholder communication", "criteria_type": "essential",
        }]}
        matches = {"matches": [{
            "criteria_id": "C1", "matched_evidence": ["RECENT", "SPECIFIC"],
            "match_type": "direct", "coverage": "strong",
        }]}
        ckb = [{
            "evidence_id": "RECENT", "source_group_id": "recent", "source_section": "Recent role",
            "source_text": "Communicated with clients.", "time_period": {"end": "August 2026"},
        }, {
            "evidence_id": "SPECIFIC", "source_group_id": "specific", "source_section": "Earlier role",
            "source_text": "Liaised with government, healthcare, legal and supplier stakeholders while coordinating an international delegation.",
            "time_period": {"end": "January 2019"},
        }]

        plan = build_cover_letter_plan(job_model, matches, ckb)

        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["SPECIFIC", "RECENT"])

    def test_plan_keeps_independent_work_case_for_time_management_priorities(self):
        job_model = {"criteria": [
            {"criteria_id": "TIME", "criteria_text": "Excellent time management and organisational skills.", "criteria_type": "essential"},
            {"criteria_id": "MULTI", "criteria_text": "Ability to multitask.", "criteria_type": "essential"},
            {"criteria_id": "COMMS", "criteria_text": "Communication with diverse stakeholders.", "criteria_type": "essential"},
        ]}
        matches = {"matches": [
            {"criteria_id": key, "matched_evidence": ["EXEC", "INDEPENDENT"], "match_type": "direct", "coverage": "strong"}
            for key in ("TIME", "MULTI", "COMMS")
        ]}
        ckb = [
            {"evidence_id": "EXEC", "source_group_id": "exec", "source_section": "Avaintec",
             "source_text": "Coordinated internal and external meetings, workshops and events, prepared agendas and minutes, and planned a three-month international visit for ten delegates while liaising with government, hospital and supplier stakeholders."},
            {"evidence_id": "INDEPENDENT", "source_group_id": "mable", "source_section": "Mable",
             "source_text": "Managed scheduling and direct client communication independently while maintaining professional service records."},
        ]

        plan = build_cover_letter_plan(job_model, matches, ckb)

        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["INDEPENDENT", "EXEC"])

    def test_plan_prioritises_role_aligned_project_administration_evidence(self):
        job_model = {
            "job_identity": {"role_title": "Project Administrator / Document Controller"},
            "criteria": [
                {"criteria_id": "TIME", "criteria_text": "Excellent time management and organisational skills."},
                {"criteria_id": "MULTI", "criteria_text": "Ability to multitask."},
                {"criteria_id": "COMMS", "criteria_text": "Communication with diverse stakeholders."},
            ],
        }
        matches = {"matches": [
            {"criteria_id": "TIME", "matched_evidence": ["MABLE", "PRATT", "AVAINTEC"], "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "MULTI", "matched_evidence": ["PRATT", "MABLE", "AVAINTEC"], "match_type": "direct", "coverage": "partial"},
            {"criteria_id": "COMMS", "matched_evidence": ["AVAINTEC", "CCCC", "CHEVRON", "MABLE"], "match_type": "direct", "coverage": "strong"},
        ]}
        ckb = [
            {"evidence_id": "AVAINTEC", "source_group_id": "avaintec", "role_title": "Executive Assistant", "source_text": "Coordinated meetings and stakeholder communication."},
            {"evidence_id": "MABLE", "source_group_id": "mable", "role_title": "Support Worker", "source_text": "Worked independently and managed scheduling."},
            {"evidence_id": "CCCC", "source_group_id": "cccc", "role_title": "Project Administration Officer", "source_text": "Supported infrastructure project reporting and records."},
            {"evidence_id": "CHEVRON", "source_group_id": "chevron", "role_title": "Project Administration Officer", "source_text": "Supported project documentation and stakeholder engagement."},
            {"evidence_id": "PRATT", "source_group_id": "pratt", "role_title": "Project Assistant", "source_text": "Supported multiple engineering projects and supplier schedules."},
        ]

        plan = build_cover_letter_plan(job_model, matches, ckb)

        self.assertEqual(
            [item["evidence_id"] for item in plan["selected_evidence"]],
            ["CCCC", "CHEVRON", "PRATT"],
        )
        close = next(item for item in plan["narrative_plan"] if item["section"] == "motivation_and_close")
        self.assertIn("without adding a new capability or recap", close["purpose"])
        self.assertNotIn("Connect role fit", close["purpose"])
        self.assertIn("separate sentence", close["purpose"])

    def test_plan_forbids_invented_values_when_motivation_is_missing(self):
        profile = SimpleNamespace(
            target_direction="", motivation="", writing_tone="natural_professional", preferences_notes="",
        )

        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, profile)

        alignment = next(item for item in plan["narrative_plan"] if item["section"] == "motivation_and_close")
        self.assertEqual(alignment["motivation_source"], "neutral_close")
        self.assertIn("without inventing applicant motivation", alignment["purpose"])

    def test_distinct_primary_does_not_fill_second_slot_with_reused_evidence(self):
        allocation = {"items": [
            {"evidence_id": "EV1", "cover_letter": {"use": "allowed_if_needed", "purpose": "differentiator"}, "selection_criteria": [{"use": "primary"}]},
            {"evidence_id": "EV2", "cover_letter": {"use": "primary", "purpose": "differentiator"}, "selection_criteria": [{"use": "secondary"}]},
        ]}
        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, evidence_allocation=allocation)
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EV1", "EV2"])
        self.assertEqual(plan["selected_evidence"][1]["allocation_use"], "primary")

    def test_two_distinct_primary_differentiators_may_both_be_selected(self):
        allocation = {"items": [
            {"evidence_id": "EV1", "cover_letter": {"use": "primary", "purpose": "differentiator"}, "selection_criteria": [{"criteria_id": "C1"}]},
            {"evidence_id": "EV2", "cover_letter": {"use": "primary", "purpose": "differentiator"}, "selection_criteria": [{"criteria_id": "C2"}]},
        ]}
        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, evidence_allocation=allocation)
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EV1", "EV2"])

    def test_sole_reused_strong_evidence_remains_selectable(self):
        allocation = {"items": [{"evidence_id": "EV1", "cover_letter": {"use": "allowed_if_needed", "purpose": "differentiator"}, "selection_criteria": [{"criteria_id": "C1", "use": "primary"}]}]}
        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, evidence_allocation=allocation)
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EV1", "EV2"])

    def test_distinct_primary_can_add_bridge_for_different_requirement(self):
        allocation = {"items": [
            {"evidence_id": "EV1", "cover_letter": {"use": "primary", "purpose": "differentiator"}, "selection_criteria": [{"criteria_id": "C1"}]},
            {"evidence_id": "EV2", "cover_letter": {"use": "allowed_if_needed", "purpose": "bridge"}, "selection_criteria": [{"criteria_id": "C2"}]},
        ]}
        plan = build_cover_letter_plan(self.job_model, self.matches, self.ckb, evidence_allocation=allocation)
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EV1", "EV2"])

    def test_cover_letter_allocation_never_selects_more_than_two(self):
        ckb = self.ckb + [{"evidence_id": "EV3", "source_section": "Project > Third"}]
        matches = {"matches": [
            {"criteria_id": "C1", "matched_evidence": ["EV1", "EV2", "EV3"], "match_type": "direct", "coverage": "strong"},
            *self.matches["matches"][1:],
        ]}
        allocation = {"items": [{"evidence_id": value, "cover_letter": {"use": "primary", "purpose": "differentiator"}, "selection_criteria": []} for value in ("EV1", "EV2", "EV3")]}
        plan = build_cover_letter_plan(self.job_model, matches, ckb, evidence_allocation=allocation)
        self.assertEqual(len(plan["selected_evidence"]), 2)

    def test_cover_letter_pack_contains_only_plan_selected_evidence(self):
        pack = cover_letter_evidence_pack(json.dumps(self.ckb), json.dumps({"selected_evidence": [{"evidence_id": "EV2"}]}))
        self.assertEqual([item["evidence_id"] for item in pack], ["EV2"])

    def test_strong_tool_priority_selects_explicit_skill_evidence_and_requires_applicant_coverage(self):
        job_model = {"criteria": [
            {"criteria_id": "ORG", "criteria_text": "Excellent organisational and time-management skills."},
            {"criteria_id": "TOOLS", "criteria_text": "Adequate computer literacy skills: Excel, Outlook and Word."},
        ]}
        matches = {"matches": [
            {"criteria_id": "ORG", "matched_evidence": ["ROLE"], "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "TOOLS", "matched_evidence": ["ROLE", "SKILLS"], "match_type": "direct", "coverage": "strong"},
        ]}
        ckb = [
            {"evidence_id": "ROLE", "source_group_id": "role", "source_section": "Department role",
             "source_text": "Collated reports and maintained records."},
            {"evidence_id": "SKILLS", "source_group_id": "skills", "source_section": "SKILLS",
             "evidence_type": "skill", "source_text": "Microsoft Excel (Advanced), Word, Outlook and Teams."},
        ]

        plan = build_cover_letter_plan(job_model, matches, ckb)
        self.assertIn("SKILLS", selected_cover_letter_evidence_ids(plan))
        tools = next(item for item in plan["priorities"] if item["criteria_id"] == "TOOLS")
        self.assertIn("SKILLS", tools["selected_evidence_ids"])

        jd_only = "The advertised role calls for adequate computer literacy skills in Excel, Outlook and Word."
        issue_types = {item["type"] for item in cover_letter_contract_issues(jd_only, ckb, plan)}
        self.assertIn("requirement_omission", issue_types)
        applicant_fact = "My confirmed technical skills include Microsoft Excel, Outlook and Word."
        self.assertNotIn("requirement_omission", {item["type"] for item in cover_letter_contract_issues(applicant_fact, ckb, plan)})


if __name__ == "__main__":
    unittest.main()
