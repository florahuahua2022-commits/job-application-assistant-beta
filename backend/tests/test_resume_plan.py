import json
import unittest

from app.ckb import build_career_knowledge_base
from app.resume_plan import SUPPORTED_RESUME_PLAN_SCHEMA_VERSIONS
from app.resume_plan import RESUME_PLAN_SCHEMA_VERSION, build_resume_curation_plan, compare_resume_plans, evaluate_resume_quality, filter_unsupported_key_skill_labels, repair_missing_timeline, resume_evidence_pack, selected_resume_evidence_ids, validate_resume_content
from app.resume_timeline import timeline_text


def evidence(evidence_id, section, action="Grounded work", *, period=None, result="", thin=False):
    return {"evidence_id": evidence_id, "evidence_type": "experience", "source_section": section, "source_text": action,
            "source_paragraph": action if thin else f"{action} Verified source context also records the work scope, systems, stakeholders and supporting employment detail.",
            "time_period": period or {"start": None, "end": None}, "action": action, "evidence_quality": "medium", "result": result}


class ResumeCurationPlanTests(unittest.TestCase):
    @staticmethod
    def _key_skill_filter_plan():
        return {
            "selected_evidence": [{"evidence_id": "EV_MEETINGS"}],
            "source_groups": [
                {
                    "evidence_ids": ["EV_MEETINGS"],
                    "source_detail": "Coordinated internal meetings and prepared agendas.",
                },
                {
                    "evidence_ids": ["EV_REPORTS"],
                    "source_detail": "Prepared monthly reports for managers.",
                },
            ],
        }

    def test_key_skill_filter_keeps_label_supported_by_one_selected_source(self):
        content = "## Key Skills\n- Internal meeting coordination\n\n## Work Experience\nExperience"

        filtered, removed = filter_unsupported_key_skill_labels(content, self._key_skill_filter_plan())

        self.assertEqual(filtered, content)
        self.assertEqual(removed, [])

    def test_key_skill_filter_removes_label_combining_multiple_sources(self):
        plan = self._key_skill_filter_plan()
        plan["selected_evidence"].append({"evidence_id": "EV_REPORTS"})
        content = "## Key Skills\n- Internal meeting coordination\n- Meeting coordination and report preparation\n\n## Work Experience\nExperience"

        filtered, removed = filter_unsupported_key_skill_labels(content, plan)

        self.assertIn("- Internal meeting coordination", filtered)
        self.assertNotIn("Meeting coordination and report preparation", filtered)
        self.assertEqual(removed, ["Meeting coordination and report preparation"])

    def test_key_skill_filter_ignores_support_from_unselected_evidence(self):
        content = "## Key Skills\n- Internal meeting coordination\n- Monthly report preparation\n\n## Work Experience\nExperience"

        filtered, removed = filter_unsupported_key_skill_labels(content, self._key_skill_filter_plan())

        self.assertNotIn("Monthly report preparation", filtered)
        self.assertEqual(removed, ["Monthly report preparation"])

    def test_key_skill_filter_accepts_ordinary_grammatical_variants(self):
        content = "## Key Skills\n- Coordinating internal meetings\n\n## Work Experience\nExperience"

        filtered, removed = filter_unsupported_key_skill_labels(content, self._key_skill_filter_plan())

        self.assertEqual(filtered, content)
        self.assertEqual(removed, [])

    def test_key_skill_filter_preserves_original_when_every_label_would_be_removed(self):
        content = "## Key Skills\n- Invented leadership\n\n## Work Experience\nExperience"

        filtered, removed = filter_unsupported_key_skill_labels(content, self._key_skill_filter_plan())

        self.assertEqual(filtered, content)
        self.assertEqual(removed, [])

    def test_repairs_missing_timeline_without_expanding_thin_role(self):
        plan = {"timeline": {"groups": [{"entries": ["Core Color, E-commerce Operations | 2022"]}]}}
        content = "## Work Experience\nCurrent role\n\n## Education & Qualifications\nBachelor of Arts"

        repaired = repair_missing_timeline(content, plan)

        self.assertIn("## Additional Experience\n\nCore Color, E-commerce Operations | 2022", repaired)
        self.assertNotIn("Processed supplier orders", repaired)
        self.assertLess(repaired.index("## Additional Experience"), repaired.index("## Education & Qualifications"))

    def test_timeline_entries_are_plain_lines_not_bullets(self):
        plan = {"timeline": {"groups": [{"entries": ["Core Color, E-commerce Operations | 2022"]}]}}

        repaired = repair_missing_timeline(
            "## Work Experience\nCurrent role\n\n## Additional Experience\n- Core Color, E-commerce Operations | 2022",
            plan,
        )

        self.assertIn("\nCore Color, E-commerce Operations | 2022", repaired)
        self.assertNotIn("\n- Core Color, E-commerce Operations | 2022", repaired)

    def test_existing_additional_experience_is_replaced_by_canonical_timeline(self):
        plan = {"timeline": {"groups": [{"entries": [
            "Support Worker — My Support | Aug 2024 - Aug 2025",
            "Core Color, E-commerce Operations | 2022",
        ]}]}}
        content = """## Work Experience
Current role

## Additional Experience
My Support, Support Worker | Aug 2024 - Aug 2025
E-commerce Operations - Core Color | 2022

## Technical Skills
- Dayforce"""

        repaired = repair_missing_timeline(content, plan)

        additional = repaired.split("## Additional Experience\n", 1)[1].split("## Technical Skills", 1)[0]
        self.assertEqual(
            additional.strip(),
            "Support Worker — My Support | Aug 2024 - Aug 2025; Core Color, E-commerce Operations | 2022",
        )
        self.assertNotIn("My Support, Support Worker", repaired)
        self.assertNotIn("E-commerce Operations - Core Color", repaired)

    def test_existing_additional_experience_is_moved_after_work_experience(self):
        plan = {"timeline": {"groups": [{"entries": ["Core Color, E-commerce Operations | 2022"]}]}}
        content = """## Work Experience
Current role

## Education & Qualifications
Bachelor of Arts

## Technical Skills
- Microsoft Excel

## Additional Experience
Core Color, E-commerce Operations | 2022"""

        repaired = repair_missing_timeline(content, plan)

        self.assertLess(repaired.index("## Work Experience"), repaired.index("## Additional Experience"))
        self.assertLess(repaired.index("## Additional Experience"), repaired.index("## Education & Qualifications"))

    def test_empty_additional_experience_is_removed_when_plan_has_no_timeline(self):
        content = """## Work Experience
Current role

## Additional Experience

## Education & Qualifications
Bachelor of Arts"""

        repaired = repair_missing_timeline(content, {"timeline": {"groups": []}})

        self.assertNotIn("## Additional Experience", repaired)
        self.assertIn("## Education & Qualifications", repaired)

    def test_default_plan_sets_a_firm_resume_word_ceiling(self):
        plan = build_resume_curation_plan({"criteria": []}, {"matches": []}, [])

        self.assertEqual(plan["target_words"], 650)
        self.assertEqual(plan["maximum_words"], 750)

    def test_plan_preserves_shared_job_model_requirement_match_coverage(self):
        matches = {"matches": [{
            "criteria_id": "C1F4EAD92BF", "match_type": "inferred", "coverage": "partial",
            "matched_evidence": ["EV_ADMIN"],
        }]}

        plan = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "C1F4EAD92BF", "criteria_type": "desirable"}]},
            matches, [evidence("EV_ADMIN", "Work > Administration")],
        )

        self.assertEqual(plan["requirement_matches"], [{
            "criteria_id": "C1F4EAD92BF", "match_type": "inferred", "coverage": "partial",
            "evidence_ids": ["EV_ADMIN"],
        }])

    @staticmethod
    def _multi_employer_plan():
        return {"roles": [
            {"employer_marker": "Avaintec", "source_section": "Work > Avaintec"},
            {"employer_marker": "China Communications Construction Company - Kenya Branch", "source_section": "Work > CCCC"},
            {"employer_marker": "Self-employed via Mable", "source_section": "Work > Mable"},
            {"employer_marker": "My Support", "source_section": "Work > My Support"},
            {"employer_marker": "Pratt & Whitney", "source_section": "Work > Pratt & Whitney"},
            {"employer_marker": "Chevron CDB Project", "source_section": "Work > Chevron"},
        ], "source_groups": [
            {"source_section": "Work > Avaintec", "evidence_ids": ["A"], "source_detail": "Coordinated internal and external meetings."},
            {"source_section": "Work > CCCC", "evidence_ids": ["C"], "source_detail": "Maintained project records and databases."},
            {"source_section": "Work > Mable", "evidence_ids": ["M"], "source_detail": "Managed scheduling and direct client communication independently."},
            {"source_section": "Work > My Support", "evidence_ids": ["S"], "source_detail": "Delivered individualised support with daily living and appointments."},
            {"source_section": "Work > Pratt & Whitney", "evidence_ids": ["P"], "source_detail": "Managed competing priorities and coordinated three to five suppliers against project schedules."},
            {"source_section": "Work > Chevron", "evidence_ids": ["H"], "source_detail": "Maintained project records and tracking databases."},
        ], "selected_evidence": [{"evidence_id": value} for value in "ACMSPH"]}

    def test_summary_contract_rejects_generic_role_opening_and_shared_cross_employer_attribution(self):
        plan = self._multi_employer_plan()
        generic = """## Professional Summary
Finance Administration Officer with the Department of Communities, providing administrative support across reporting and records management.
## Key Skills
Records
## Work Experience
Experience
"""
        mixed = """## Professional Summary
Earlier roles at Avaintec and China Communications Construction Company - Kenya Branch involved coordinating meetings, supplier liaison and maintaining project records and databases.
## Key Skills
Records
## Work Experience
Experience
"""

        self.assertNotIn("ai_tone", {item["type"] for item in evaluate_resume_quality(generic, plan)["issues"]})
        self.assertIn("unsupported_inference", {item["type"] for item in evaluate_resume_quality(mixed, plan)["issues"]})

    def test_summary_contract_accepts_clause_scoped_multiple_employers(self):
        plan = self._multi_employer_plan()
        summaries = [
            "Managed scheduling and direct client communication independently at Self-employed via Mable, and delivered individualised support with daily living and appointments at My Support.",
            "Coordinated three to five suppliers against project schedules at Pratt & Whitney, alongside project records and tracking databases at Chevron CDB Project.",
        ]
        for summary in summaries:
            content = f"""## Professional Summary
{summary}
## Key Skills
Records
## Work Experience
Experience
"""
            with self.subTest(summary=summary):
                issue_types = {item["type"] for item in evaluate_resume_quality(content, plan)["issues"]}
                self.assertFalse({"ai_tone", "unsupported_inference"} & issue_types)

    def test_summary_contract_rejects_inherited_action_unsupported_by_employer(self):
        content = """## Professional Summary
Coordinated meetings at Avaintec, and maintained project records.
## Key Skills
Meeting coordination
## Work Experience
Experience
"""

        issues = evaluate_resume_quality(content, self._multi_employer_plan())["issues"]

        self.assertTrue(any(item["type"] == "unsupported_inference" and "project records" in item["location"] for item in issues))

    def test_key_skills_require_one_selected_source_to_support_every_material_term(self):
        plan = self._multi_employer_plan()
        content = """## Professional Summary
Managed scheduling at Self-employed via Mable.
## Key Skills
- Competing priority management
- Competing task prioritisation
- Internal stakeholder liaison and query resolution
- Independent scheduling and client communication
- Accurate data entry and records maintenance
- Attention to detail
- Written and verbal communication
## Work Experience
Experience
"""
        plan["source_groups"].append({
            "source_section": "Work > Department", "evidence_ids": ["D"],
            "source_detail": "Liaised with internal stakeholders to resolve queries. Assisted in prioritising competing tasks and maintained records.",
        })
        plan["selected_evidence"].append({"evidence_id": "D"})

        issues = [item for item in evaluate_resume_quality(content, plan)["issues"] if item["type"] == "unsupported_claim"]

        self.assertEqual(
            {item["location"] for item in issues},
            {"Accurate data entry and records maintenance", "Attention to detail", "Written and verbal communication"},
        )

    def test_explicit_dates_control_presentation_while_relevance_controls_budget(self):
        ckb = [
            evidence("OLD", "Work > Older Relevant", "Executive support", period={"start": "2018", "end": "2020"}),
            evidence("NEW", "Work > Newer Role", "Administration", period={"start": "2023", "end": "2025"}),
        ]
        plan = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]},
            {"matches": [{"criteria_id": "C1", "matched_evidence": ["OLD"], "match_type": "direct", "coverage": "strong"}]},
            ckb,
        )
        self.assertEqual([role["source_section"] for role in plan["roles"]], ["Work > Newer Role", "Work > Older Relevant"])
        self.assertEqual(plan["roles"][1]["curation_action"], "promote")
        self.assertEqual(plan["roles"][0]["display_period"], "2023 - 2025")

    def test_single_year_role_is_sorted_by_its_start_year(self):
        ckb = [
            evidence("YEAR", "Work > Core Color > E-commerce Operations", period={"start": "2022", "end": None}),
            evidence("OLDER", "Work > Avaintec > Executive Assistant", period={"start": "2017", "end": "2019"}),
        ]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["YEAR", "OLDER"], "match_type": "direct"}]}

        plan = build_resume_curation_plan({"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}, matches, ckb)

        self.assertEqual([role["employer_marker"] for role in plan["roles"]], ["Core Color", "Avaintec"])

    def test_single_thin_action_is_timeline_only_but_multiple_actions_remain_full(self):
        thin = evidence("THIN", "Work > Core Color > E-commerce Operations",
                        "Processed supplier orders through a CRM system.", period={"start": "2022", "end": None}, thin=True)
        rich = [
            evidence("R1", "Work > Example Logistics > Warehouse Administrator",
                     "Processed inbound supplier orders.", period={"start": "2023", "end": "2024"}, thin=True),
            evidence("R2", "Work > Example Logistics > Warehouse Administrator",
                     "Maintained warehouse dispatch records.", period={"start": "2023", "end": "2024"}, thin=True),
        ]
        ckb = [thin, *rich]
        matches = {"matches": [{
            "criteria_id": "C1", "matched_evidence": ["THIN", "R1", "R2"],
            "match_type": "direct", "coverage": "strong",
        }]}

        plan = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}, matches, ckb,
        )

        thin_role = next(role for role in plan["roles"] if role["employer_marker"] == "Core Color")
        rich_role = next(role for role in plan["roles"] if role["employer_marker"] == "Example Logistics")
        self.assertEqual((thin_role["display_mode"], thin_role["include_role_header"]), ("timeline_only", False))
        self.assertEqual((rich_role["display_mode"], rich_role["include_role_header"]), ("full", True))
        self.assertEqual(timeline_text(plan), "Core Color, E-commerce Operations | 2022")
        self.assertNotIn("THIN", selected_resume_evidence_ids(plan))
        self.assertIn("THIN", plan["timeline_evidence_ids"])
        self.assertNotIn("THIN", plan["omitted_evidence_ids"])
        self.assertNotIn("THIN", plan["omission_reasons"])
        self.assertTrue({"R1", "R2"}.issubset(selected_resume_evidence_ids(plan)))

    def test_updated_kenya_period_reorders_plan_ahead_of_avaintec(self):
        ckb = [
            evidence("A", "Work Experience > Avaintec > Executive Assistant", period={"start": "Nov 2017", "end": "Jan 2019"}),
            evidence("K", "Work Experience > CCCC Kenya > Project Administration Officer", period={"start": "Jan 2016", "end": "Aug 2019"}),
        ]
        plan = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]},
            {"matches": [{"criteria_id": "C1", "matched_evidence": ["A", "K"], "match_type": "direct"}]},
            ckb,
        )

        self.assertEqual([role["employer_marker"] for role in plan["roles"]], ["CCCC Kenya", "Avaintec"])
        self.assertEqual([role["display_period"] for role in plan["roles"]], ["Jan 2016 - Aug 2019", "Nov 2017 - Jan 2019"])

    def test_unknown_dates_keep_source_fallback_and_reliable_period_is_validated(self):
        ckb = [evidence("A", "Work > First"), evidence("B", "Work > Second")]
        plan = build_resume_curation_plan({"criteria": []}, {"matches": []}, ckb)
        self.assertEqual([role["source_section"] for role in plan["roles"]], ["Work > First", "Work > Second"])
        dated = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]},
            {"matches": [{"criteria_id": "C1", "matched_evidence": ["A"], "match_type": "direct", "coverage": "strong"}]},
            [evidence("A", "Work > Officer", period={"start": "2022", "end": "2024"})],
        )
        result = validate_resume_content("## Professional Summary\nX\n## Key Skills\nX\n## Work Experience\nOfficer", dated, ["A"])
        self.assertIn("missing_role_period", [item["code"] for item in result["issues"]])

    def test_employment_period_must_be_inside_its_role_block(self):
        plan = {"required_sections": [], "selected_evidence": [], "roles": [
            {"role_marker": "Current Officer", "include_role_header": True, "display_period": "Feb 2026 - Present"},
            {"role_marker": "Earlier Officer", "include_role_header": True, "display_period": "Nov 2017 - Jan 2019"},
        ]}
        correct = validate_resume_content("Current Officer\nFeb 2026 – Present\nEarlier Officer\nNov 2017 – Jan 2019", plan, [])
        misplaced = validate_resume_content("Current Officer\nEarlier Officer\nFeb 2026 – Present\nNov 2017 – Jan 2019", plan, [])
        reversed_roles = validate_resume_content("Earlier Officer\nNov 2017 – Jan 2019\nCurrent Officer\nFeb 2026 – Present", plan, [])

        self.assertTrue(correct["valid"])
        self.assertIn("missing_role_period", [item["code"] for item in misplaced["issues"]])
        self.assertIn("role_order_mismatch", [item["code"] for item in reversed_roles["issues"]])

    def test_bennco_five_role_plan_validates_identity_dates_and_chronology(self):
        roles = [
            ("Finance Administration Officer", "Department of Communities – Disability Services", "Feb 2026 – Present"),
            ("Executive Assistant to Board Member", "Avaintec", "Nov 2017 – Jan 2019"),
            ("Project Administration Officer", "CCCC Kenya", "Jan 2016 – Aug 2017"),
            ("Project Administration Officer", "Chevron CDB Project", "Aug 2012 – Dec 2015"),
            ("Project Assistant", "Pratt & Whitney", "Oct 2007 – Aug 2012"),
        ]
        ckb = [
            evidence(
                f"BENNCO{index}", f"Work Experience > {organisation} > {role}",
                f"Provided distinct grounded support for employment role {index}.",
                period={"start": period.split(" – ")[0], "end": period.split(" – ")[1]},
            )
            for index, (role, organisation, period) in enumerate(roles)
        ]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [item["evidence_id"] for item in ckb], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}, matches, ckb)

        self.assertEqual([item["time_period"]["end"] for item in ckb], ["Present", "Jan 2019", "Aug 2017", "Dec 2015", "Aug 2012"])
        self.assertEqual([role["display_period"] for role in plan["roles"]], [period.replace("–", "-") for _, _, period in roles])
        self.assertEqual([role["chronology_order"] for role in plan["roles"]], list(range(5)))
        self.assertEqual(
            [(role["employer_marker"], role["role_marker"]) for role in plan["roles"]],
            [(organisation, role) for role, organisation, _ in roles],
        )
        generated = """## Professional Summary
Grounded support.
## Key Skills
Administration
## Work Experience
### Department of Communities – Disability Services | Finance Administration Officer
Feb 2026 – Present
**Executive Assistant to Board Member**
**Avaintec**
Nov 2017 – Jan 2019
- Grounded executive support.
CCCC Kenya — Project Administration Officer
Jan 2016 - Aug 2017
Project Administration Officer | Chevron CDB Project
Aug 2012 — Dec 2015
Pratt & Whitney
Project Assistant
Oct 2007 - Aug 2012
"""
        self.assertTrue(validate_resume_content(generated, plan, [item["evidence_id"] for item in ckb])["valid"])

    def test_structured_role_headers_accept_layout_variants_without_fuzzy_titles(self):
        role = {
            "employer_marker": "Avaintec", "role_marker": "Executive Assistant to Board Member",
            "include_role_header": True, "display_period": "Nov 2017 - Jan 2019",
        }
        plan = {"required_sections": [], "selected_evidence": [], "roles": [role]}
        valid_headers = [
            "Avaintec — Executive Assistant to Board Member",
            "Executive Assistant to Board Member | Avaintec",
            "Avaintec\nExecutive Assistant to Board Member",
            "**Executive Assistant to Board Member**\n**Avaintec**",
            "### Avaintec - Executive Assistant to Board Member",
        ]
        for header in valid_headers:
            with self.subTest(header=header):
                self.assertTrue(validate_resume_content(f"{header}\nNov 2017 – Jan 2019", plan, [])["valid"])
        changed = validate_resume_content("Avaintec\nExecutive Assistant – Board Member\nNov 2017 – Jan 2019", plan, [])
        self.assertIn("missing_role_header", [item["code"] for item in changed["issues"]])

    def test_duplicate_titles_are_bound_to_employer_date_and_chronology(self):
        plan = {"required_sections": [], "selected_evidence": [], "roles": [
            {"employer_marker": "CCCC Kenya", "role_marker": "Project Administration Officer", "include_role_header": True, "display_period": "Jan 2016 - Aug 2017"},
            {"employer_marker": "Chevron CDB Project", "role_marker": "Project Administration Officer", "include_role_header": True, "display_period": "Aug 2012 - Dec 2015"},
        ]}
        correct = "CCCC Kenya\nProject Administration Officer\nJan 2016 – Aug 2017\nChevron CDB Project\nProject Administration Officer\nAug 2012 – Dec 2015"
        wrong_date = "CCCC Kenya\nProject Administration Officer\nAug 2012 – Dec 2015\nChevron CDB Project\nProject Administration Officer\nJan 2016 – Aug 2017"
        reversed_roles = "Chevron CDB Project\nProject Administration Officer\nAug 2012 – Dec 2015\nCCCC Kenya\nProject Administration Officer\nJan 2016 – Aug 2017"
        missing_employer = "Project Administration Officer\nJan 2016 – Aug 2017\nChevron CDB Project\nProject Administration Officer\nAug 2012 – Dec 2015"

        self.assertTrue(validate_resume_content(correct, plan, [])["valid"])
        self.assertIn("missing_role_period", [item["code"] for item in validate_resume_content(wrong_date, plan, [])["issues"]])
        self.assertIn("role_order_mismatch", [item["code"] for item in validate_resume_content(reversed_roles, plan, [])["issues"]])
        self.assertIn("missing_role_header", [item["code"] for item in validate_resume_content(missing_employer, plan, [])["issues"]])

    def test_omitted_or_ambiguous_structured_role_is_rejected(self):
        role = {"employer_marker": "Avaintec", "role_marker": "Executive Assistant to Board Member", "include_role_header": True, "display_period": ""}
        plan = {"required_sections": [], "selected_evidence": [], "roles": [role]}
        omitted = validate_resume_content("Other Employer\nExecutive Assistant", plan, [])
        repeated = validate_resume_content(
            "Avaintec | Executive Assistant to Board Member\nOther text\nAvaintec\nExecutive Assistant to Board Member", plan, [],
        )
        self.assertIn("missing_role_header", [item["code"] for item in omitted["issues"]])
        self.assertIn("ambiguous_role_header", [item["code"] for item in repeated["issues"]])

    def test_summary_role_mentions_do_not_duplicate_work_experience_headers(self):
        plan = {"required_sections": [], "selected_evidence": [], "roles": [{
            "employer_marker": "Pratt & Whitney",
            "role_marker": "Project Assistant",
            "display_period": "October 2007 - August 2012",
            "include_role_header": True,
        }]}
        content = """## Professional Summary
As Project Assistant at Pratt & Whitney (October 2007-August 2012), provided project support.
## Work Experience
### Project Assistant
Pratt & Whitney | October 2007 - August 2012
- Provided project support.
## Education
Bachelor of Arts"""

        result = validate_resume_content(content, plan, [])

        self.assertTrue(result["valid"], result["issues"])

    def test_omitted_role_and_full_plan_order_are_checked_deterministically(self):
        plan = {"required_sections": [], "selected_evidence": [], "roles": [
            {"employer_marker": "CCCC Kenya", "role_marker": "Project Administration Officer", "include_role_header": True},
            {"employer_marker": "Avaintec", "role_marker": "Executive Assistant", "include_role_header": True},
            {"employer_marker": "Old Employer", "role_marker": "Omitted Officer", "include_role_header": False},
        ]}
        content = """Avaintec | Executive Assistant
Nov 2017 - Jan 2019
CCCC Kenya | Project Administration Officer
Jan 2016 - Aug 2019
Old Employer | Omitted Officer
Jan 2010 - Dec 2010"""

        codes = {issue["code"] for issue in validate_resume_content(content, plan, [])["issues"]}

        self.assertEqual(codes, {"role_order_mismatch", "omitted_role_expanded"})

    def test_date_uncertainty_is_explicit_and_no_date_is_fabricated(self):
        uncertain = build_career_knowledge_base("", json.dumps([{
            "role_title": "Officer", "organization": "Example", "responsibility": "Administration",
            "source_text": "Officer at Example, approximately 2018",
        }]))[0]
        undated = build_career_knowledge_base("", json.dumps([{
            "role_title": "Assistant", "organization": "Example", "responsibility": "Administration",
            "source_text": "Assistant at Example",
        }]))[0]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [uncertain["evidence_id"], undated["evidence_id"]], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}, matches, [uncertain, undated])

        self.assertEqual((uncertain["time_period_status"], uncertain["time_period"]), ("uncertain", {"start": None, "end": None}))
        self.assertEqual((undated["time_period_status"], undated["time_period"]), ("not_provided", {"start": None, "end": None}))
        self.assertEqual({role["date_status"] for role in plan["roles"]}, {"uncertain", "not_provided"})

    def test_relevance_controls_budget_while_source_order_controls_chronology(self):
        ckb = [
            evidence("FIN", "Work > Current Finance", "Processed accounts", period={"start": "2024", "end": "Present"}),
            evidence("EA1", "Work > Executive Assistant", "Managed executive diary", result="Reduced clashes"),
            evidence("EA2", "Work > Executive Assistant", "Coordinated board papers"),
            evidence("EA3", "Work > Executive Assistant", "Liaised with senior stakeholders"),
        ]
        model = {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["EA1", "EA2", "EA3"], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan(model, matches, ckb)
        self.assertEqual(RESUME_PLAN_SCHEMA_VERSION, "3.0")
        self.assertEqual([role["source_section"] for role in plan["roles"]], ["Work > Current Finance", "Work > Executive Assistant"])
        self.assertEqual((plan["roles"][0]["curation_action"], plan["roles"][0]["max_bullets"]), ("omit", 0))
        self.assertEqual(plan["roles"][0]["selected_evidence_ids"], [])
        self.assertEqual(plan["roles"][1]["curation_action"], "promote")
        self.assertIsInstance(plan["roles"][1]["max_bullets"], int)
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["EA1", "EA2", "EA3"])
        self.assertEqual([item["evidence_id"] for item in resume_evidence_pack(json.dumps(ckb), json.dumps(plan))], ["EA1", "EA2", "EA3"])

    def test_current_plan_version_is_supported_by_ats(self):
        self.assertIn(RESUME_PLAN_SCHEMA_VERSION, SUPPORTED_RESUME_PLAN_SCHEMA_VERSIONS)

    def test_finance_target_promotes_current_finance_role(self):
        ckb = [evidence("FIN", "Work > Finance", "Prepared reconciliations", period={"start": "2024", "end": "Current"}), evidence("EA", "Work > EA")]
        plan = build_resume_curation_plan({"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]},
            {"matches": [{"criteria_id": "C1", "matched_evidence": ["FIN"], "match_type": "direct", "coverage": "strong"}]}, ckb)
        self.assertEqual(plan["roles"][0]["curation_action"], "promote")
        self.assertEqual(plan["roles"][0]["evidence_framing"], "direct")

    def test_inferred_match_strength_promotes_only_top_two_roles(self):
        ckb = [
            evidence(f"{role}{index}", f"Work > Role {role}", f"Distinct duty {role}-{index}")
            for role in "ABC" for index in range(3)
        ]
        criteria = [{"criteria_id": f"C{index}", "criteria_type": "inferred"} for index in range(3)]
        matches = {"matches": [{
            "criteria_id": f"C{index}", "matched_evidence": [f"{role}{index}" for role in "ABC"],
            "match_type": "direct", "coverage": "strong",
        } for index in range(3)]}

        plan = build_resume_curation_plan({"criteria": criteria}, matches, ckb)
        promoted = [role for role in plan["roles"] if role["curation_action"] == "promote"]

        self.assertEqual(len(promoted), 2)
        self.assertTrue(all(type(role["max_bullets"]) is int and role["max_bullets"] > 0 for role in promoted))

    def test_objective_quality_gate_flags_the_audited_failure_shape(self):
        plan = {"target_words": 650, "roles": [
            {"include_role_header": True, "max_bullets": 1} for _ in range(5)
        ]}
        content = "## Work Experience\n" + "\n".join(
            f"### Role {index}\n- Provided administrative and project support." for index in range(5)
        )

        quality = evaluate_resume_quality(content, plan)

        self.assertEqual(quality["status"], "pass")
        self.assertEqual({item["type"] for item in quality["issues"]}, {
            "concise_but_relevant", "resume_repetitive_opening",
        })

    def test_mixed_support_promotes_finance_without_upgrading_adjacent_evidence(self):
        section = "Work Experience > Department of Communities > Finance Administration Officer"
        ckb = [evidence(f"FIN{i}", section, f"Distinct source duty {i}") for i in range(3)]
        for kinds in (("direct", "direct", "inferred"), ("inferred",) * 3):
            matches = {"matches": [
                {"criteria_id": f"C{i}", "matched_evidence": [f"FIN{i}"], "match_type": kind}
                for i, kind in enumerate(kinds)
            ]}
            plan = build_resume_curation_plan({"criteria": []}, matches, ckb)
            self.assertEqual(plan["roles"][0]["curation_action"], "promote")
            self.assertIsInstance(plan["roles"][0]["max_bullets"], int)
            adjacent = next(item for item in plan["selected_evidence"] if item["evidence_id"] == "FIN2")
            self.assertEqual((adjacent["curation_action"], adjacent["evidence_framing"]), ("feature", "adjacent"))
        for match in matches["matches"]:
            match["criteria_id"] = "SAME"
        plan = build_resume_curation_plan({"criteria": []}, matches, ckb)
        self.assertEqual(plan["roles"][0]["curation_action"], "keep")

    def test_word_quality_gate_at_trace_size_and_threshold(self):
        for words, expected in ((228, "pass"), (454, "pass"), (455, "pass")):
            quality = evaluate_resume_quality(" ".join(["word"] * words), {"target_words": 650})
            self.assertEqual(quality["word_count"], words)
            self.assertEqual(quality["status"], expected)

    def test_short_resume_attributes_source_density_and_names_experience(self):
        section = "Work Experience > Example Department > Finance Administration Officer"
        matches = {"matches": [{"criteria_id": "C1", "match_type": "direct", "matched_evidence": ["FIN"]}]}
        thin_plan = build_resume_curation_plan(
            {"criteria": []}, matches, [evidence("FIN", section, "负责日常行政工作", thin=True)],
        )
        self.assertEqual(thin_plan["roles"][0]["display_mode"], "timeline_only")
        self.assertEqual(evaluate_resume_quality("Short draft.", thin_plan)["status"], "pass")

        detailed = "Reconciled weekly invoices in the finance system, checked supplier details against purchase orders, investigated discrepancies with business units and maintained an audit register for monthly reporting."
        detailed_plan = build_resume_curation_plan(
            {"criteria": []}, matches, [evidence("FIN", section, detailed, thin=True)],
        )
        issue = evaluate_resume_quality("Short draft.", detailed_plan)["issues"][0]
        self.assertEqual(issue["type"], "concise_but_relevant")
        self.assertFalse(issue["blocks_release"])
        self.assertNotIn("new application", issue["recommended_action"])

    def test_split_duties_use_combined_role_detail_for_quality_gate(self):
        section = "Work Experience > Example Department > Project Officer"
        paragraph = "\n".join([
            "Project Officer", "Example Department", "January 2023 - December 2024",
            "Prepared project reports.", "Coordinated stakeholder meetings.",
            "Maintained governance records.", "Tracked actions and deadlines.",
            "Supported procurement documentation.", "Updated finance and project systems.",
            "Responded to stakeholder enquiries.",
        ])
        ckb = [
            {**evidence(f"E{i}", section, duty), "source_paragraph": paragraph}
            for i, duty in enumerate(("Prepared project reports.", "Coordinated stakeholder meetings.", "Maintained governance records."))
        ]
        matches = {"matches": [{"criteria_id": "C1", "match_type": "direct", "matched_evidence": [item["evidence_id"] for item in ckb]}]}
        plan = build_resume_curation_plan({"criteria": []}, matches, ckb)

        quality = evaluate_resume_quality("Short draft.", plan)

        self.assertEqual(quality["status"], "pass")
        self.assertEqual(quality["issues"][0]["type"], "concise_but_relevant")

    def test_current_role_with_no_bullet_content_stays_visible_without_filler(self):
        current = evidence("NOW", "Work > Current Role", "", period={"start": "2025", "end": "Present"})
        plan = build_resume_curation_plan({"criteria": []}, {"matches": []}, [current])
        self.assertEqual(plan["roles"][0]["display_mode"], "timeline_only")
        self.assertEqual(plan["roles"][0]["max_bullets"], 0)
        self.assertFalse(plan["roles"][0]["include_role_header"])
        self.assertEqual(plan["roles"][0]["selected_evidence_ids"], [])
        self.assertNotIn("NOW", selected_resume_evidence_ids(plan))

    def test_omit_role_header_semantics_are_explicit(self):
        plan = build_resume_curation_plan({"criteria": []}, {"matches": []}, [evidence("OLD", "Work > Old Role")])
        self.assertEqual(plan["roles"][0]["curation_action"], "omit")
        self.assertFalse(plan["roles"][0]["include_role_header"])

    def test_direct_outranks_adjacent_and_adjacent_stays_explicit(self):
        model = {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}, {"criteria_id": "C2", "criteria_type": "essential"}]}
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["ADJ"], "match_type": "inferred", "coverage": "strong"},
                               {"criteria_id": "C2", "matched_evidence": ["DIR"], "match_type": "direct", "coverage": "partial"}]}
        ckb = [evidence("ADJ", "Work > Adjacent", "Transferable coordination"), evidence("DIR", "Work > Direct", "Direct delivery")]
        plan = build_resume_curation_plan(model, matches, ckb)
        by_id = {item["evidence_id"]: item for item in plan["selected_evidence"]}
        self.assertEqual((by_id["ADJ"]["evidence_framing"], by_id["DIR"]["evidence_framing"]), ("adjacent", "direct"))
        self.assertEqual(next(role for role in plan["roles"] if role["source_section"] == "Work > Direct")["curation_action"], "promote")
        constrained = build_resume_curation_plan(model, matches, ckb, max_evidence=1)
        self.assertEqual([item["evidence_id"] for item in constrained["selected_evidence"]], ["DIR"])

    def test_24_generic_only_mable_and_core_color_stay_timeline_only(self):
        model = {
            "position_title": "Administration & Warehouse Assistant",
            "criteria": [
                {"criteria_id": "C493EC45DAE", "criteria_text": "Has excellent organisational and time-management skills", "criteria_type": "inferred"},
                {"criteria_id": "C1F4EAD92BF", "criteria_text": "A strong background in admin and warehouse knowledge would be beneficial.", "criteria_type": "inferred"},
            ],
        }
        mable = evidence(
            "EV2572ECCB036E", "Work Experience > Self-employed via Mable > Independent Support Worker",
            "Managed scheduling and direct client communication independently while maintaining professional service records. Provided individual support to independently sourced clients through Mable, including community participation, appointments and assistance with daily living.",
            period={"start": "August 2025", "end": "January 2026"},
        )
        core_actions = [
            "Lead the planning and implementation marketing strategy across a range of digital channels and mediums, including social media and SEO.",
            "Provides strategy of digital marketing both for online and offline events promotion.",
            "Developing and executing brand, content and advertising through social media posts and scheduling post, coordination of content schedules for event plans, product launches and membership programmes.",
            "Building and managing an influencer network and managing an influencer budget.",
        ]
        core = [evidence(
            evidence_id, "Work Experience > Core Color > E-commerce Operations", action,
            period={"start": "2022", "end": None},
        ) for evidence_id, action in zip(
            ("EVA8C08DFAD1DD", "EV55515206D28C", "EV99B6E0838BD4", "EVCA6E198E80A7"), core_actions,
        )]
        department = evidence(
            "EVA37A578823CE", "Work Experience > Department of Communities > Finance Administration Officer",
            "Provided administrative and operational support, financial administration and records management.",
            period={"start": "February 2026", "end": "August 2026"},
        )
        matches = {"matches": [
            {"criteria_id": "C493EC45DAE", "matched_evidence": [mable["evidence_id"], *[item["evidence_id"] for item in core]], "match_type": "direct", "coverage": "strong"},
            {"criteria_id": "C1F4EAD92BF", "matched_evidence": [department["evidence_id"]], "match_type": "inferred", "coverage": "partial"},
        ]}

        plan = build_resume_curation_plan(model, matches, [department, mable, *core])
        roles = {role["employer_marker"]: role for role in plan["roles"]}

        self.assertEqual((roles["Self-employed via Mable"]["curation_action"], roles["Self-employed via Mable"]["relevance_tier"], roles["Self-employed via Mable"]["display_mode"], roles["Self-employed via Mable"]["max_bullets"]), ("omit", "low", "timeline_only", 0))
        self.assertEqual((roles["Core Color"]["curation_action"], roles["Core Color"]["relevance_tier"], roles["Core Color"]["display_mode"], roles["Core Color"]["max_bullets"]), ("omit", "low", "timeline_only", 0))
        self.assertEqual((roles["Department of Communities"]["relevance_tier"], roles["Department of Communities"]["display_mode"]), ("core", "full"))

    def test_generic_only_requires_two_independent_criteria_for_one_condensed_bullet(self):
        model = {"position_title": "Warehouse Assistant", "criteria": [
            {"criteria_id": "ORG", "criteria_text": "Organisational skills", "criteria_type": "inferred"},
            {"criteria_id": "COMM", "criteria_text": "Communication skills", "criteria_type": "inferred"},
        ]}
        item = evidence(
            "GENERIC", "Work Experience > Example > Support Worker",
            "Managed appointment scheduling for clients. Communicated directly with clients about service arrangements.",
            period={"start": "2024", "end": "2025"},
        )
        matches = {"matches": [
            {"criteria_id": "ORG", "matched_evidence": ["GENERIC"], "match_type": "direct", "coverage": "strong", "support_quotes": {"GENERIC": "Managed appointment scheduling for clients."}},
            {"criteria_id": "COMM", "matched_evidence": ["GENERIC"], "match_type": "direct", "coverage": "strong", "support_quotes": {"GENERIC": "Communicated directly with clients about service arrangements."}},
        ]}

        role = build_resume_curation_plan(model, matches, [item])["roles"][0]

        self.assertEqual((role["curation_action"], role["relevance_tier"], role["display_mode"], role["max_bullets"]), ("keep", "adjacent", "condensed", 1))

    def test_condensed_role_rejects_more_than_its_one_grounded_bullet(self):
        plan = {"required_sections": [], "selected_evidence": [], "roles": [{
            "role_marker": "Support Worker", "employer_marker": "Example", "include_role_header": True,
            "display_period": "2024 - 2025", "display_mode": "condensed", "max_bullets": 1,
        }]}
        content = "Support Worker | Example | 2024 - 2025\n- Managed appointment scheduling.\n- Communicated with clients."

        issues = validate_resume_content(content, plan, [])["issues"]

        self.assertIn("role_bullet_limit_exceeded", {item["code"] for item in issues})

    def test_plan_diff_labels_mable_generic_only_downgrade_as_expected(self):
        section = "Work Experience > Self-employed via Mable > Independent Support Worker"
        previous = {"roles": [{"source_section": section, "curation_action": "keep", "relevance_tier": "core", "display_mode": "full", "max_bullets": None}]}
        current = {"roles": [{"source_section": section, "curation_action": "omit", "relevance_tier": "low", "display_mode": "timeline_only", "max_bullets": 0, "timeline_only_due_to_generic_only": True}]}

        self.assertEqual(compare_resume_plans(previous, current), [{
            "source_section": section,
            "before": {"curation_action": "keep", "relevance_tier": "core", "display_mode": "full", "max_bullets": None},
            "after": {"curation_action": "omit", "relevance_tier": "low", "display_mode": "timeline_only", "max_bullets": 0},
            "classification": "expected_change",
            "reason": "generic-only downgrade",
        }])

    def test_role_specific_atom_does_not_upgrade_keep_action_to_promote(self):
        model = {"position_title": "Administration & Warehouse Assistant", "criteria": [{
            "criteria_id": "ADMIN", "criteria_text": "A strong background in admin and warehouse knowledge would be beneficial.", "criteria_type": "inferred",
        }]}
        item = evidence("ADMIN_EV", "Work Experience > Department > Finance Administration Officer", "Provided financial administration support.")
        matches = {"matches": [{"criteria_id": "ADMIN", "matched_evidence": ["ADMIN_EV"], "match_type": "inferred", "coverage": "partial"}]}

        role = build_resume_curation_plan(model, matches, [item])["roles"][0]

        self.assertEqual((role["curation_action"], role["relevance_tier"], role["display_mode"]), ("keep", "core", "full"))

    def test_plan_diff_marks_action_only_change_as_non_material(self):
        section = "Work Experience > Department > Finance Administration Officer"
        previous = {"roles": [{"source_section": section, "curation_action": "keep", "relevance_tier": "core", "display_mode": "full", "max_bullets": None}]}
        current = {"roles": [{"source_section": section, "curation_action": "promote", "relevance_tier": "core", "display_mode": "full", "max_bullets": None}]}

        difference = compare_resume_plans(previous, current)[0]

        self.assertEqual((difference["classification"], difference["reason"]), ("non_material_change", "priority action changed; presentation unchanged"))

    def test_decision_gaps_and_unsupported_requirements_add_no_evidence(self):
        model = {"criteria": [{"criteria_id": value, "criteria_type": kind} for value, kind in (("G", "essential"), ("U", "essential"), ("D", "desirable"))]}
        matches = {"matches": [{"criteria_id": value, "matched_evidence": [], "match_type": "insufficient", "coverage": "weak"} for value in ("G", "U", "D")]}
        decision = {"application_recommendation": "apply", "requirements": [
            {"criteria_id": "G", "importance": "essential", "evidence_classification": "confirmed_gap", "matched_evidence": []},
            {"criteria_id": "U", "importance": "essential", "evidence_classification": "unverified_possible", "matched_evidence": []},
            {"criteria_id": "D", "importance": "desirable", "evidence_classification": None, "matched_evidence": []}]}
        plan = build_resume_curation_plan(model, matches, [evidence("OTHER", "Work > Other")], application_decision=decision)
        self.assertEqual(plan["selected_evidence"], [])

    def test_duplicate_grounded_content_is_selected_once(self):
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": ["ONE", "TWO"], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}, matches,
            [evidence("ONE", "Work > First", "Prepared monthly reports"), evidence("TWO", "Work > Other", "Prepared monthly reports")])
        self.assertEqual(len(plan["selected_evidence"]), 1)

    def test_page_pressure_caps_evidence_without_reordering_roles(self):
        ckb = [evidence(f"EV{i}", f"Work > Role {i}", f"Distinct work {i}") for i in range(12)]
        matches = {"matches": [{"criteria_id": "C1", "matched_evidence": [item["evidence_id"] for item in reversed(ckb)], "match_type": "direct", "coverage": "strong"}]}
        plan = build_resume_curation_plan({"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]}, matches, ckb, max_evidence=6)
        self.assertEqual(len(plan["selected_evidence"]), 6)
        self.assertEqual([role["chronology_order"] for role in plan["roles"]], list(range(12)))

    def test_qualification_is_retained_and_limit_is_respected(self):
        ckb = [{"evidence_id": f"EV{i}", "evidence_type": "qualification", "source_section": "Qualifications", "source_text": f"Qualification {i}", "evidence_quality": "medium"} for i in range(20)]
        self.assertEqual(len(build_resume_curation_plan({"criteria": []}, {"matches": []}, ckb, max_evidence=6)["selected_evidence"]), 6)

    def test_fallback_qualifications_do_not_displace_current_continuity(self):
        ckb = [evidence("NOW", "Work > Current", "Current grounded duty", period={"start": "2025", "end": "Present"})]
        ckb += [{"evidence_id": f"Q{i}", "evidence_type": "qualification", "source_section": "Qualifications", "source_text": f"Qualification {i}", "evidence_quality": "medium"} for i in range(4)]
        plan = build_resume_curation_plan({"criteria": []}, {"matches": []}, ckb, max_evidence=2)
        self.assertNotIn("NOW", selected_resume_evidence_ids(plan))
        self.assertEqual(len(plan["selected_evidence"]), 2)

    def test_relevant_qualification_survives(self):
        ckb = [{"evidence_id": "RQ", "evidence_type": "qualification", "source_section": "Qualifications", "source_text": "Required certificate", "detail": "Required certificate", "evidence_quality": "medium"}]
        plan = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "C1", "criteria_type": "essential"}]},
            {"matches": [{"criteria_id": "C1", "matched_evidence": ["RQ"], "match_type": "direct", "coverage": "strong"}]}, ckb, max_evidence=1,
        )
        self.assertEqual([item["evidence_id"] for item in plan["selected_evidence"]], ["RQ"])

    def test_distinct_essential_requirements_receive_coverage_before_depth(self):
        ckb = [evidence("A1", "Work > A", "A strongest", result="Result"), evidence("A2", "Work > A", "A depth"), evidence("B1", "Work > B", "B coverage")]
        plan = build_resume_curation_plan(
            {"criteria": [{"criteria_id": "A", "criteria_type": "essential"}, {"criteria_id": "B", "criteria_type": "essential"}]},
            {"matches": [{"criteria_id": "A", "matched_evidence": ["A1", "A2"], "match_type": "direct", "coverage": "strong"}, {"criteria_id": "B", "matched_evidence": ["B1"], "match_type": "direct", "coverage": "strong"}]},
            ckb, max_evidence=2,
        )
        self.assertEqual(selected_resume_evidence_ids(plan), {"A1", "B1"})

    def test_hard_validation_requires_sections_length_and_selected_evidence(self):
        plan = {"maximum_words": 750, "required_sections": ["Professional Summary", "Key Skills", "Work Experience"], "selected_evidence": [{"evidence_id": "EV1"}]}
        valid = "## Professional Summary\nSummary.\n## Key Skills\nSkills.\n## Work Experience\nExperience."
        self.assertTrue(validate_resume_content(valid, plan, ["EV1"])["valid"])
        invalid = validate_resume_content("## Professional Summary\n" + " ".join(["word"] * 751), plan, ["EV2"])
        self.assertEqual({issue["code"] for issue in invalid["issues"]}, {"missing_required_section", "resume_too_long", "unselected_evidence_used"})

    def test_product_word_limit_is_non_blocking_and_employer_limit_retains_source(self):
        content = "## Professional Summary\n" + " ".join(["word"] * 751)
        product = validate_resume_content(content, {
            "maximum_words": 750, "maximum_words_source": "product_default",
            "required_sections": [], "selected_evidence": [],
        }, [])
        issue = product["issues"][0]
        self.assertFalse(issue["blocks_release"])
        self.assertEqual(issue["severity"], "major")
        self.assertIn("product-recommended limit of 750 words", issue["message"])
        self.assertIn("Do not add new content", issue["recommended_action"])

        employer = validate_resume_content(content, {
            "maximum_words": 600, "maximum_words_source": "employer_explicit",
            "maximum_words_source_text": "Resume: maximum 600 words.",
            "required_sections": [], "selected_evidence": [],
        }, [])["issues"][0]
        self.assertTrue(employer["blocks_release"])
        self.assertIn("600", employer["message"])
        self.assertEqual(employer["source_text"], "Resume: maximum 600 words.")


if __name__ == "__main__":
    unittest.main()
