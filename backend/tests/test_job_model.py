import unittest

from app.job_model import build_job_model, parse_word_limits, validate_job_model


class SharedJobModelTests(unittest.TestCase):
    def test_private_use_bullets_split_single_line_identity_without_capturing_duty_as_relationship(self):
        text = ("Fictional Role\n**Department of Fictional Parks**\nFixed Term - Full Time "
                "\uf0b7Branch:Directorate \uf0b7Division:Example Division \uf0b7Position number:EX1234567 "
                "\uf0b7Location:Exampletown, Example State \uf0b7Provides a key liaison role across the department "
                "on behalf of the Executive Director.")
        model = build_job_model(text, "", "Fictional Role", "Department of Fictional Parks")
        identity = model["job_identity"]
        self.assertEqual(identity["position_number"], "EX1234567")
        self.assertEqual(identity["location"], "Exampletown, Example State")
        self.assertEqual(identity["division"], "Example Division")
        self.assertEqual(identity["branch"], "Directorate")
        self.assertEqual(identity["department_full_name"], "Department of Fictional Parks")
        self.assertEqual(identity["recruitment_relationship"], "")
    REALISTIC_HEADER = """**Fictional Role Title**

- **Region:**Example Region

- **Department of Fictional Parks, Wildlife and Tourism**

- **Employment type:**Fixed Term - Full Time

- **Closing at:**Jan 01 2030 - 12:00 AWST

- **Levels:**Level 4

- **Branch:**Example Branch

- **Division:**Nature-Based Fictional Division

- **Classification:**Example, Level 4

- **FTE:**1.0

- **Position number:**FIC1234567

- **Location:**Example Suburb, Example Region

- **Occupation:**Example Occupation

All salary information is exclusive of superannuation unless otherwise stated"""

    def test_realistic_markdown_header_extracts_clean_valid_identity(self):
        model = build_job_model(self.REALISTIC_HEADER, None, "Fictional Role Title", "")
        identity = model["job_identity"]
        self.assertEqual(identity["department_full_name"], "Department of Fictional Parks, Wildlife and Tourism")
        self.assertEqual(identity["division"], "Nature-Based Fictional Division")
        self.assertEqual(identity["branch"], "Example Branch")
        self.assertEqual(identity["position_number"], "FIC1234567")
        self.assertEqual(identity["location"], "Example Suburb, Example Region")
        self.assertEqual(identity["role_title"], "Fictional Role Title")
        self.assertFalse(any("*" in identity[field] for field in (
            "department_full_name", "division", "branch", "position_number", "location", "role_title",
        )))
        self.assertEqual(validate_job_model(model), [])

    def test_two_unlabelled_department_candidates_are_not_guessed(self):
        text = self.REALISTIC_HEADER.replace(
            "- **Employment type:**Fixed Term - Full Time",
            "- **Department of Fictional Water and Forests**\n\n- **Employment type:**Fixed Term - Full Time",
        )
        identity = build_job_model(text, None, "Fictional Role Title", "")["job_identity"]
        self.assertEqual(identity["department_full_name"], "")
        self.assertIn("department_full_name", identity["identity_warnings"])

    def test_saved_role_title_absent_from_source_is_not_selected(self):
        identity = build_job_model(self.REALISTIC_HEADER, None, "Different Fictional Role", "")["job_identity"]
        self.assertEqual(identity["role_title"], "")

    def test_parses_explicit_criteria_categories_and_per_criterion_limit(self):
        criteria = """Selection Criteria
1. Demonstrated experience coordinating projects and stakeholder reporting.
2. Desirable: Knowledge of government policy and governance frameworks.
Maximum 350 words per criterion.
"""

        model = build_job_model("Government Project Officer role.", criteria, "Project Officer", "Example Agency")

        self.assertEqual(model["requirement_mode"], "explicit_selection_criteria")
        self.assertEqual(model["limit_scope"], "per_criteria")
        self.assertEqual(model["per_criteria_word_limit"], 350)
        self.assertEqual(len(model["criteria"]), 2)
        self.assertEqual(model["criteria"][0]["criteria_type"], "essential")
        self.assertIn("experience", model["criteria"][0]["criterion_categories"])
        self.assertEqual(model["criteria"][1]["criteria_type"], "desirable")
        self.assertIn("knowledge", model["criteria"][1]["criterion_categories"])
        self.assertEqual(validate_job_model(model), [])

    def test_infers_requirements_when_no_full_criteria_are_supplied(self):
        jd = """Coordinate project schedules and prepare monthly reports.
Build effective stakeholder relationships and communicate written advice.
Applicants must demonstrate knowledge of government policy.
"""

        model = build_job_model(jd, "Focus on stakeholder engagement")

        self.assertEqual(model["requirement_mode"], "inferred_requirements")
        self.assertEqual(model["brief_guidance"], "Focus on stakeholder engagement")
        self.assertTrue(model["criteria"])
        self.assertTrue(all(item["criteria_type"] == "inferred" for item in model["criteria"]))
        self.assertTrue(all(item["source"] == "job_description" for item in model["criteria"]))

    def test_recognises_total_word_limit_without_inventing_per_item_limit(self):
        limits = parse_word_limits("Your complete response must not exceed 1,000 words in total.")

        self.assertEqual(limits["limit_scope"], "total")
        self.assertEqual(limits["total_word_limit"], 1000)
        self.assertIsNone(limits["per_criteria_word_limit"])

    def test_keeps_unknown_word_limit_unspecified(self):
        limits = parse_word_limits("Address the requirements in a concise response.")

        self.assertEqual(limits["limit_scope"], "unspecified")
        self.assertIsNone(limits["total_word_limit"])
        self.assertEqual(limits["limit_instruction"], "")

    def test_organisation_context_preserves_full_name_when_header_is_abbreviated(self):
        model = build_job_model(
            "The Zoological Parks Authority at Perth Zoo is seeking a project coordinator.",
            None,
            "Project Coordinator",
            "ZOO",
        )

        self.assertIn("Zoological Parks Authority at Perth Zoo", model["organisation_context"])

    def test_selection_instructions_are_not_treated_as_criteria(self):
        criteria = """Applicants should address the following four (4) criteria.
These should be addressed in no more than two (2) pages in total.
1. Demonstrated project delivery experience.
2. Strong written communication skills.
3. Ability to coordinate contractors and consultants.
4. Effective planning and prioritisation skills.
"""

        model = build_job_model("Project role.", criteria, "Project Coordinator", "Perth Zoo")

        self.assertEqual(len(model["criteria"]), 4)
        self.assertTrue(all("Applicants should address" not in item["criteria_text"] for item in model["criteria"]))
        self.assertTrue(all("pages in total" not in item["criteria_text"] for item in model["criteria"]))

    def test_values_prose_and_arbitrary_words_do_not_become_competencies(self):
        jd = """About You
Strong planning and organisation skills.
Previous administration experience within construction or mining is preferred.
Our Values
Pride & Commitment – We own our work and get the job done.
Growth & Improvement – We push ourselves to evolve and excel.
Family & Loyalty – We look after our people and create a welcoming team culture.
Trust & Respect – We communicate openly and honour our commitments.
"""

        model = build_job_model(jd)
        competencies = [value for item in model["criteria"] for value in item["key_competencies"]]
        criteria = " ".join(item["criteria_text"] for item in model["criteria"]).lower()

        self.assertEqual(competencies, ["planning and organisation", "construction or mining experience"])
        self.assertNotIn("pride", criteria)
        self.assertNotIn("preferred", competencies)

    def test_unmapped_descriptive_sentence_has_no_fallback_competencies(self):
        model = build_job_model("Applicants must bring curiosity, energy and enthusiasm every day.")

        self.assertEqual(model["criteria"][0]["key_competencies"], [])

    def test_legitimate_technical_and_governance_requirements_remain_mapped(self):
        model = build_job_model("""Technical capability using relevant project systems is required.
Demonstrated knowledge of policy and governance requirements.
""")

        competencies = [value for item in model["criteria"] for value in item["key_competencies"]]
        self.assertIn("technical capability", competencies)
        self.assertIn("policy and governance", competencies)

    def test_bennco_company_profile_and_values_are_not_applicant_requirements(self):
        jd = """About Bennco Group
Bennco Group is a multi-disciplinary building and construction contractor supporting Tier 1 clients across the Pilbara and wider WA. From our beginnings in Tom Price, we’ve grown into a trusted provider delivering high-quality building, plumbing, and electrical projects across regional WA.
About the Role
Project and site administration experience across capital projects.
About You
Strong planning and organisation skills.
Microsoft Office and relevant project systems experience.
Experience in construction or mining (preferred).
Our Values
Pride & Commitment – We own our work and get the job done.
Growth & Improvement – We push ourselves to evolve and excel.
Family & Loyalty – We look after our people and create a welcoming team culture.
Trust & Respect – We communicate openly and honour our commitments.
"""

        model = build_job_model(jd)
        criteria = [item["criteria_text"] for item in model["criteria"]]

        self.assertEqual(criteria, [
            "Strong planning and organisation skills.",
            "Microsoft Office and relevant project systems experience.",
            "Experience in construction or mining (preferred).",
            "Project and site administration experience across capital projects.",
        ])

    def test_extracts_structured_identity_from_realistic_markdown_labels(self):
        jd = """窗体顶端
**Department of Fictional Natural Assets**
- **Position number:**POS-12345
Position title:Executive Support Officer
Division:Nature-Based Tourism Division
Location:Example City
窗体底端
Coordinate fictional administrative services.
"""

        identity = build_job_model(jd, None, "Executive Support Officer", "")['job_identity']

        self.assertEqual(identity['department_full_name'], 'Department of Fictional Natural Assets')
        self.assertEqual(identity['position_number'], 'POS-12345')
        self.assertEqual(identity['role_title'], 'Executive Support Officer')
        self.assertEqual(identity['division'], 'Nature-Based Tourism Division')
        self.assertEqual(identity['location'], 'Example City')
        self.assertNotIn('窗体', str(identity))
        self.assertEqual(validate_job_model(build_job_model(jd, None, "Executive Support Officer", "")), [])

    def test_unlabelled_department_name_allows_comma_parentheses_and_slash(self):
        jd = """**Department of Fictional Parks, Wildlife and Tourism (North/West)**
Position number:POS-34567
Position title:Fictional Services Officer
"""
        identity = build_job_model(jd, None, "Fictional Services Officer", "")["job_identity"]
        self.assertEqual(identity["department_full_name"],
                         "Department of Fictional Parks, Wildlife and Tourism (North/West)")

    def test_conflicting_identity_values_are_not_guessed(self):
        model = build_job_model(
            "Position number:POS-11111\nPosition number:POS-22222\nPosition title:Fictional Officer",
            None, "Fictional Officer", "",
        )
        self.assertEqual(model["job_identity"]["position_number"], "")
        self.assertIn("position_number", model["job_identity"]["identity_warnings"])


if __name__ == "__main__":
    unittest.main()
