import json
import unittest
from io import BytesIO

from docx import Document

from app.ckb import build_career_knowledge_base
from app import ingest
from app.ingest import _extract_scanned_pdf_text, experience_candidate_id, extract_resume_experiences, extract_resume_text, find_uncovered_experience_candidates, mark_resume_experience_risks, normalise_resume_experiences, parse_job_ad_text, parse_job_page, reconcile_experience_exclusions
from app.experience_identity import source_fingerprint
from app.job_model import build_job_model


class IngestTests(unittest.TestCase):
    def test_disordered_employment_headers_use_multiple_identity_signals(self):
        cases = {
            "employer_before_role": (
                "Alpha Logistics Pty Ltd\nWarehouse Supervisor\nMarch 2019 – July 2021\n- Managed daily dispatch operations for a 12-person team.",
                ("Warehouse Supervisor", "Alpha Logistics Pty Ltd", "March 2019 – July 2021"),
            ),
            "multiline_employer": (
                "Senior Coordinator\nDepartment of Health and\nHuman Services, Victoria\n2015 – 2018\n- Coordinated cross-agency reporting.",
                ("Senior Coordinator", "Department of Health and Human Services, Victoria", "2015 – 2018"),
            ),
            "location_between_employer_and_date": (
                "Retail Assistant\nBunnings Warehouse\nJoondalup, WA\nJan 2020 – Dec 2020\n- Assisted customers with product selection.",
                ("Retail Assistant", "Bunnings Warehouse", "Jan 2020 – Dec 2020"),
            ),
            "comma_inline": (
                "Office Administrator, Chevron Australia Pty Ltd | Feb 2016 – Aug 2019\n- Provided administrative support to the finance team.",
                ("Office Administrator", "Chevron Australia Pty Ltd", "Feb 2016 – Aug 2019"),
            ),
            "dash_inline": (
                "Finance Officer – Woolworths Group | 2021 – 2023\n- Reconciled daily transaction reports.",
                ("Finance Officer", "Woolworths Group", "2021 – 2023"),
            ),
            "missing_employer": (
                "Independent Consultant\n2022 – Present\n- Delivered freelance project management services to multiple clients.",
                ("Independent Consultant", "", "2022 – Present"),
            ),
            "missing_role": (
                "Sichuan Trading Company\n2013 – 2015\n- Handled import/export documentation and customs liaison.",
                ("", "Sichuan Trading Company", "2013 – 2015"),
            ),
            "date_first_multiline_employer": (
                "2017 – 2019\nProject Engineer\nGlobal Construction\nSolutions Ltd\n- Oversaw site logistics for infrastructure projects.",
                ("Project Engineer", "Global Construction Solutions Ltd", "2017 – 2019"),
            ),
        }
        for name, (header, expected) in cases.items():
            with self.subTest(name=name):
                records = extract_resume_experiences(f"Work Experience\n{header}\nEducation")
                self.assertEqual(len(records), 1)
                self.assertEqual(
                    (records[0]["role_title"], records[0]["organization"], records[0]["time_period_text"]),
                    expected,
                )
                self.assertNotIn("Joondalup", records[0]["responsibility"])

    def test_identity_confidence_threshold_boundaries_are_explicit(self):
        margin_check = getattr(ingest, "_identity_choice_needs_review", None)
        delimiter_check = getattr(ingest, "_delimiter_split_is_confident", None)
        self.assertIsNotNone(margin_check)
        self.assertIsNotNone(delimiter_check)
        if margin_check is None or delimiter_check is None:
            return

        self.assertFalse(margin_check(10, 8))  # difference exactly 2 is accepted
        self.assertTrue(margin_check(10, 9))   # difference exactly 1 needs review
        self.assertTrue(margin_check(10, 10))  # a tie needs review

        self.assertTrue(delimiter_check(4, 2, 5, 3))   # both sides and total meet the boundary
        self.assertFalse(delimiter_check(3, 1, 6, 2))  # role score misses by one
        self.assertFalse(delimiter_check(5, 4, 5, 3))  # role dominance misses by one
        self.assertFalse(delimiter_check(4, 2, 4, 2))  # complementary total misses by one

    def test_each_identity_field_must_independently_reach_four(self):
        qualify = getattr(ingest, "_qualified_identity_fields", None)
        self.assertIsNotNone(qualify)
        if qualify is None:
            return
        self.assertEqual(qualify("Role", 4, "Weak org", 3), ("Role", ""))
        self.assertEqual(qualify("Weak role", 3, "Organisation", 4), ("", "Organisation"))
        self.assertEqual(qualify("Weak role", 3, "Weak org", 3), ("", ""))
        self.assertEqual(qualify("Role", 4, "Organisation", 4), ("Role", "Organisation"))

    def test_weak_identity_block_is_unparsed_instead_of_fabricated(self):
        for heading in ("Additional Australian experience", "E-commerce operations Adelaide"):
            with self.subTest(heading=heading):
                source = f"Work Experience\n{heading}\nMarch 2023 - May 2023\nHandled customer orders.\nEducation"
                experiences = extract_resume_experiences(source)
                candidates = find_uncovered_experience_candidates(source, experiences)
                self.assertEqual(experiences, [])
                self.assertEqual(len(candidates), 1)
                self.assertEqual(candidates[0]["candidate_type"], "unparsed_block")
                self.assertEqual(candidates[0]["status"], "unresolved")
                self.assertEqual(candidates[0]["review_reasons"], ["insufficient_identity_signals"])

    def test_all_excluded_group_heading_does_not_reopen_as_unparsed(self):
        source = """Work Experience
Sodex / Woolworths / Puma 2023 - 2024
Additional Australian experience
Sodex: Utility, December 2023 - April 2024. Woolworths: Cashier, May 2023 - November 2023.
Puma, Port Hedland: service station work, March 2023 - May 2023.
Education"""
        exclusions = [
            {"status": "excluded_by_user", "organization": "Sodex"},
            {"status": "excluded_by_user", "organization": "Woolworths"},
            {"status": "excluded_by_user", "organization": "Puma, Port Hedland"},
        ]

        candidates = find_uncovered_experience_candidates(source, [], exclusions)

        group = next(item for item in candidates if item["candidate_type"] == "unparsed_block")
        self.assertEqual(group["status"], "excluded_by_user")

    def test_plain_employer_with_operations_role_uses_context_without_lowering_threshold(self):
        source = """Work Experience
Core Color 2022
E-commerce operations
Adelaide
Worked in e-commerce operations for mobile phone cases.
Education"""

        records = extract_resume_experiences(source)

        self.assertEqual(len(records), 1)
        self.assertEqual(
            (records[0]["role_title"], records[0]["organization"], records[0]["time_period_text"]),
            ("E-commerce operations", "Core Color", "2022"),
        )

    def test_weak_colon_header_cannot_borrow_the_next_experiences_role(self):
        source = """Work Experience
Puma, Port Hedland: service station work, March 2023 - May 2023.
Core Color 2022
E-commerce operations
Adelaide
Worked in e-commerce operations for mobile phone cases.
Education"""

        records = extract_resume_experiences(source)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["organization"], "Core Color")
        self.assertEqual(records[0]["role_title"], "E-commerce operations")
        self.assertEqual(records[0]["time_period_text"], "2022")

    def test_source_fingerprint_normalises_formatting_but_not_facts(self):
        plain = "Puma\nConsole Operator\nMarch 2023 - May 2023\n- Served customers."
        formatted = " • Puma\r\nConsole   Operator\r\nMarch 2023 – May 2023\r\n* Served customers. "
        changed = formatted.replace("May 2023", "June 2023")
        self.assertEqual(source_fingerprint(plain), source_fingerprint(formatted))
        self.assertNotEqual(source_fingerprint(plain), source_fingerprint(changed))

    def test_reconcile_preserves_source_anchored_exclusion_when_identity_drifts(self):
        source = "Work Experience\nAlpha Logistics Pty Ltd\nWarehouse Supervisor\nMarch 2019 - July 2021\nManaged dispatch."
        old = {"organization": "Warehouse Supervisor", "role_title": "Alpha Logistics Pty Ltd",
               "time_period_text": "March 2019 - July 2021"}
        block = "Alpha Logistics Pty Ltd\nWarehouse Supervisor\nMarch 2019 - July 2021\nManaged dispatch."
        exclusion = {**old, "status": "excluded_by_user", "source_excerpt": block,
                     "source_fingerprint": source_fingerprint(block), "anchor_version": "source_fingerprint_v1"}
        new = extract_resume_experiences(source)

        self.assertNotEqual(
            experience_candidate_id(old["organization"], old["role_title"], old["time_period_text"]),
            experience_candidate_id(new[0]["organization"], new[0]["role_title"], new[0]["time_period_text"]),
        )
        reconciled = json.loads(reconcile_experience_exclusions(source, new, json.dumps([exclusion])))
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["source_fingerprint"], exclusion["source_fingerprint"])

    def test_reconcile_upgrades_legacy_exclusion_to_source_fingerprint(self):
        block = "Alpha Logistics Pty Ltd\nWarehouse Supervisor\nMarch 2019 - July 2021"
        source = f"Work Experience\n{block}\nManaged dispatch.\nEducation"
        legacy = {
            "candidate_id": "legacy-anchor", "status": "excluded_by_user",
            "organization": "Warehouse Supervisor", "role_title": "Alpha Logistics Pty Ltd",
            "time_period_text": "March 2019 - July 2021", "source_excerpt": block,
        }

        reconciled = json.loads(reconcile_experience_exclusions(source, extract_resume_experiences(source), json.dumps([legacy])))

        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["anchor_version"], "source_fingerprint_v1")
        self.assertEqual(reconciled[0]["source_fingerprint"], source_fingerprint(block))

    def test_candidate_id_changes_only_when_an_anchor_changes(self):
        base = experience_candidate_id("Sodex", "Utility", "December 2023 - April 2024")

        self.assertEqual(base, experience_candidate_id(" sodex ", "Utility", "December 2023 – April 2024"))
        self.assertNotEqual(base, experience_candidate_id("Sodex WA", "Utility", "December 2023 - April 2024"))
        self.assertNotEqual(base, experience_candidate_id("Sodex", "Cleaner", "December 2023 - April 2024"))
        self.assertNotEqual(base, experience_candidate_id("Sodex", "Utility", "January 2024 - April 2024"))

    def test_exclusion_survives_wording_edits_but_not_anchor_changes(self):
        source = """Work Experience
Sodex: Utility, December 2023 - April 2024.
Moved freight and maintained work areas.
Education"""
        candidate = find_uncovered_experience_candidates(source, [])[0]
        exclusions = [{**candidate, "status": "excluded_by_user"}]

        edited = source.replace("Moved freight and maintained work areas.", "Completed revised warehouse duties.")
        self.assertEqual(find_uncovered_experience_candidates(edited, [], exclusions)[0]["status"], "excluded_by_user")

        changed = source.replace("Utility", "Cleaner")
        changed_candidate = find_uncovered_experience_candidates(changed, [], exclusions)[0]
        self.assertEqual(changed_candidate["status"], "unresolved")
        self.assertNotEqual(changed_candidate["candidate_id"], candidate["candidate_id"])
        self.assertEqual(reconcile_experience_exclusions(changed, [], json.dumps(exclusions)), "[]")

    def test_covered_candidate_is_not_uncovered_and_malformed_exclusions_fail_closed(self):
        source = """Work Experience
Sodex: Utility, December 2023 - April 2024.
Education"""
        saved = [{"organization": "Sodex", "role_title": "Utility", "time_period_text": "December 2023 - April 2024"}]

        self.assertEqual(find_uncovered_experience_candidates(source, saved), [])
        self.assertEqual(reconcile_experience_exclusions(source, [], "not-json"), "[]")

    def test_finds_multiple_uncovered_experiences_on_one_source_line(self):
        source = """WORK EXPERIENCE
Sodex: Utility, December 2023 - April 2024. Woolworths: Cashier, May 2023 - November 2023.
EDUCATION"""

        candidates = find_uncovered_experience_candidates(source, [])

        self.assertEqual([
            (item["organization"], item["role_title"], item["time_period_text"])
            for item in candidates
        ], [
            ("Sodex", "Utility", "December 2023 - April 2024"),
            ("Woolworths", "Cashier", "May 2023 - November 2023"),
        ])

    def test_finds_real_resume_roles_missing_from_nonempty_structured_experiences(self):
        source = """WORK EXPERIENCE
Department of Communities - Disability Services, WA State Government February 2026 - August 2026
Finance Administration Officer
Provided administrative and operational support to business units.

Self-employed via Mable August 2025 - January 2026
Independent Support Worker
Managed client scheduling, appointments and direct communication independently, maintaining professional service records.
Provided individual support with daily living and community participation according to each client's needs.
My Support August 2024 - August 2025
Support Worker
Delivered individualised support with daily living, appointments and community access.

Additional Australian employment: October 2022 - April 2024
Service and casual roles
Sodex: Utility, December 2023 - April 2024.
Woolworths: Cashier, May 2023 - November 2023.
Puma, Port Hedland: service station work, March 2023 - May 2023.
SA Health: casual engagement, October 2022 (one month).

Core Color, Adelaide May 2022 - September 2022
E-commerce Operations
Processed supplier orders through a CRM system.
Self-employed - Amazon e-commerce business 2019 - 2022
Self-employed E-commerce Operator
Operated an independent Amazon e-commerce business.
EDUCATION
Bachelor of Arts"""
        saved = [{
            "role_title": "Finance Administration Officer",
            "organization": "Department of Communities - Disability Services, WA State Government",
            "time_period_text": "February 2026 - August 2026",
            "responsibility": "User-edited wording that intentionally differs from the source text.",
        }]

        missing = find_uncovered_experience_candidates(source, saved)

        identities = {(item["organization"], item["role_title"], item["time_period_text"]) for item in missing}
        self.assertIn(("Self-employed via Mable", "Independent Support Worker", "August 2025 - January 2026"), identities)
        self.assertIn(("My Support", "Support Worker", "August 2024 - August 2025"), identities)
        self.assertIn(("Additional Australian employment", "Service and casual roles", "October 2022 - April 2024"), identities)
        self.assertIn(("Core Color, Adelaide", "E-commerce Operations", "May 2022 - September 2022"), identities)
        self.assertIn(("Self-employed - Amazon e-commerce business", "Self-employed E-commerce Operator", "2019 - 2022"), identities)
        self.assertNotIn("Finance Administration Officer", {item["role_title"] for item in missing})

    def test_coverage_ignores_user_edits_to_responsibility_wording(self):
        source = """WORK EXPERIENCE
Self-employed via Mable August 2025 - January 2026
Independent Support Worker
Managed client scheduling and direct client communication independently.
EDUCATION"""
        saved = [{
            "role_title": "Independent Support Worker",
            "organization": "Self-employed via Mable",
            "time_period_text": "August 2025 - January 2026",
            "responsibility": "Completely rewritten wording chosen by the user.",
        }]

        self.assertEqual(find_uncovered_experience_candidates(source, saved), [])

    def test_coverage_does_not_treat_a_short_duty_line_as_a_missing_role(self):
        source = """WORK EXPERIENCE
Example Agency February 2020 - January 2022
Customer service and scheduling
Assisted clients and maintained records.
EDUCATION"""

        self.assertEqual(find_uncovered_experience_candidates(source, []), [])

    def test_ocr_reads_scanned_pdf_pages_and_filters_low_confidence_text(self):
        class FakeImage:
            def close(self):
                pass

        class FakeBitmap:
            def to_pil(self):
                return FakeImage()

            def close(self):
                pass

        class FakePage:
            def render(self, **kwargs):
                self.render_options = kwargs
                return FakeBitmap()

            def close(self):
                pass

        class FakeDocument:
            def __init__(self, payload):
                self.pages = [FakePage(), FakePage()]

            def __len__(self):
                return len(self.pages)

            def __getitem__(self, index):
                return self.pages[index]

            def close(self):
                pass

        class Result:
            txts = ("Alex Morgan", "Project Coordinator", "unreadable")
            scores = (0.99, 0.96, 0.20)

        text = _extract_scanned_pdf_text(
            b"scanned pdf",
            document_factory=FakeDocument,
            ocr_engine=lambda image: Result(),
            image_adapter=lambda image: image,
        )

        self.assertIn("Alex Morgan", text)
        self.assertIn("Project Coordinator", text)
        self.assertNotIn("unreadable", text)

    def test_extracts_master_resume_from_docx(self):
        document = Document()
        document.add_heading("Alex Morgan", level=1)
        document.add_paragraph("Project coordination and administration experience across complex projects.")
        stream = BytesIO()
        document.save(stream)

        text = extract_resume_text("resume.docx", stream.getvalue())

        self.assertIn("Alex Morgan", text)
        self.assertIn("Project coordination", text)

    def test_docx_extraction_preserves_interleaved_paragraph_and_table_order(self):
        document = Document()
        document.add_paragraph("Before table")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Role title"
        table.cell(0, 1).text = "Employer"
        document.add_paragraph("After table")
        stream = BytesIO()
        document.save(stream)

        text = extract_resume_text("resume.docx", stream.getvalue())

        self.assertLess(text.index("Before table"), text.index("Role title"))
        self.assertLess(text.index("Role title"), text.index("Employer"))
        self.assertLess(text.index("Employer"), text.index("After table"))

    def test_rejects_unsupported_resume_file(self):
        with self.assertRaises(ValueError):
            extract_resume_text("resume.png", b"not a supported resume document" * 3)

    def test_extracts_structured_experiences_from_resume(self):
        source_text = """
        Alex Morgan
        alex@example.com | 0412 345 678
        Professional Experience
        Project Coordinator
        Bright Energy Pty Ltd
        January 2022 – Present
        Coordinated project schedules, procurement, document control and monthly reporting.
        Prepared stakeholder briefings and maintained accurate project registers.
        Administration Officer | Example Council
        March 2019 - December 2021
        Supported a multidisciplinary team with correspondence, meetings and records management.
        Education
        Bachelor of Business
        """

        result = extract_resume_experiences(source_text)

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["role_title"], "Project Coordinator")
        self.assertEqual(result[0]["organization"], "Bright Energy Pty Ltd")
        self.assertIn("project schedules", result[0]["responsibility"])
        self.assertTrue(result[0]["evidence_id"].startswith("EV"))
        self.assertIn("Project Coordinator", result[0]["source_text"])
        self.assertEqual(result[0]["fact_verification"], "explicit")
        self.assertEqual(result[1]["role_title"], "Administration Officer")
        self.assertEqual(result[1]["organization"], "Example Council")

    def test_preserves_separate_resume_duties_as_separate_evidence(self):
        source_text = """Work Experience
Project Coordinator
Bright Energy Pty Ltd
January 2022 – Present
Coordinated project schedules and procurement.
Prepared stakeholder briefings and maintained project registers.
Education
Bachelor of Business"""

        experiences = extract_resume_experiences(source_text)
        ckb = build_career_knowledge_base(source_text, json.dumps(experiences))

        duties = [item["action"] for item in ckb if item["evidence_type"] == "experience"]
        self.assertEqual(duties, [
            "Coordinated project schedules and procurement.",
            "Prepared stakeholder briefings and maintained project registers.",
        ])

    def test_resume_experience_parser_fails_safely_without_dated_roles(self):
        self.assertEqual(
            extract_resume_experiences("Alex Morgan\nProfessional Summary\nExperienced administrator and coordinator."),
            [],
        )

    def test_does_not_promote_duty_between_role_and_employer_date_to_role(self):
        source = """Work Experience
Finance Administration Officer
Assisted in prioritising competing tasks to support service delivery; used Dayforce within a WA Government environment.
WA Government | Feb 2026 – Aug 2026
Education"""

        result = extract_resume_experiences(source)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["role_title"], "")
        self.assertEqual(result[0]["organization"], "WA Government")
        self.assertTrue(result[0]["needs_review"])
        self.assertIn("missing_role_title", result[0]["review_reasons"])
        self.assertNotIn("Assisted in prioritising", result[0]["role_title"])

    def test_weak_mixed_header_is_unparsed_instead_of_structured(self):
        source = """Work Experience
Puma, Port Hedland: service station work
Mar 2023 – May 2023
Served customers and handled payments.
Core Color, Adelaide: ecommerce work
Processed online orders.
Amazon: ecommerce work
Managed customer orders.
Education"""

        result = extract_resume_experiences(source)
        candidates = find_uncovered_experience_candidates(source, result)

        self.assertEqual(result, [])
        self.assertEqual(candidates[0]["candidate_type"], "unparsed_block")
        self.assertIn("insufficient_identity_signals", candidates[0]["review_reasons"])

    def test_long_job_title_is_not_marked_without_duty_sentence_signals(self):
        source = """Work Experience
Senior Executive Assistant to the Deputy Director General Strategy and Organisational Transformation
Department of Example Services
Feb 2020 – Present
Coordinated executive briefings and maintained governance records.
Education"""

        result = extract_resume_experiences(source)

        self.assertEqual(len(result), 1)
        self.assertFalse(result[0]["needs_review"])
        self.assertEqual(result[0]["review_reasons"], [])

    def test_historical_risk_scan_marks_only_metadata(self):
        source = """Work Experience
Support Worker
Provided individual support to clients through Mable, including appointments and assistance with daily living.
Mable | Jan 2020 – Present
Education"""
        original = {
            "role_title": "Provided individual support to clients through Mable, including appointments and assistance with daily living.",
            "organization": "Mable",
            "responsibility": "",
            "source_text": "Provided individual support to clients through Mable, including appointments and assistance with daily living.\nMable | Jan 2020 – Present",
        }

        marked = mark_resume_experience_risks(source, [original])

        self.assertEqual({key: marked[0][key] for key in original}, original)
        self.assertTrue(marked[0]["needs_review"])

    def test_employment_header_layout_matrix_preserves_identity_and_explicit_period(self):
        cases = {
            "role_employer_date": "Project Officer\nExample Agency\nFeb 2020 – Present",
            "employer_role_date": "Example Agency\nProject Officer\nFeb 2020 - Current",
            "role_employer_inline_date": "Project Officer\nExample Agency | Feb 2020 – Present",
            "employer_inline_date_role": "Example Agency | Feb 2020 – Present\nProject Officer",
            "all_inline": "Project Officer | Example Agency | Feb 2020 – Present",
            "role_inline_date": "Example Agency\nProject Officer | Feb 2020 – Present",
        }
        for name, header in cases.items():
            with self.subTest(name=name):
                result = extract_resume_experiences(
                    f"Work Experience\n{header}\nPrepared reports, coordinated meetings and maintained accurate project records."
                )
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["role_title"], "Project Officer")
                self.assertEqual(result[0]["organization"], "Example Agency")
                self.assertEqual(result[0]["time_period_text"], "Feb 2020 – Present" if "Present" in header else "Feb 2020 - Current")
                self.assertNotRegex(result[0]["organization"], r"20\d{2}")
                self.assertNotRegex(result[0]["responsibility"], r"20\d{2}")

    def test_employer_dashes_are_not_treated_as_header_separators(self):
        for employer in ("Department of Communities – Disability Services", "Department of Communities — Disability Services"):
            with self.subTest(employer=employer):
                result = extract_resume_experiences(
                    f"Work Experience\nFinance Administration Officer\n{employer}\nFeb 2026 – Present\nProvided grounded financial administration and reporting support."
                )
                self.assertEqual(result[0]["organization"], employer)
                self.assertEqual(result[0]["time_period_text"], "Feb 2026 – Present")
        result = extract_resume_experiences(
            "Work Experience\nFinance Administration Officer\nDepartment of Communities – Disability Services | WA State Government\nFeb 2026 – Present\nProvided grounded financial administration and reporting support."
        )
        self.assertEqual(result[0]["organization"], "Department of Communities – Disability Services | WA State Government")

    def test_historical_embedded_periods_are_normalised_without_inference(self):
        historical = [{
            "role_title": "Executive Assistant", "organization": "Avaintec",
            "responsibility": "Nov 2017 – Jan 2019 Prepared agendas and coordinated executive meetings.",
        }, {
            "role_title": "Project Administration Officer",
            "organization": "CCCC Kenya Branch Jan 2016 – Aug 2017",
            "responsibility": "Maintained project records and reporting.",
        }, {
            "role_title": "Project Assistant", "organization": "Pratt & Whitney",
            "responsibility": "Maintained project documentation without a supplied employment date.",
        }]
        result, changed = normalise_resume_experiences(json.dumps(historical))
        experiences = json.loads(result)
        self.assertTrue(changed)
        self.assertEqual(experiences[0]["time_period_text"], "Nov 2017 – Jan 2019")
        self.assertFalse(experiences[0]["responsibility"].startswith("Nov 2017"))
        self.assertEqual(experiences[1]["organization"], "CCCC Kenya Branch")
        self.assertEqual(experiences[1]["time_period_text"], "Jan 2016 – Aug 2017")
        self.assertNotIn("time_period_text", experiences[2])

    def test_reads_structured_job_posting(self):
        html = """
        <html><head><script type="application/ld+json">
        {"@type":"JobPosting","title":"Project Support Officer",
         "hiringOrganization":{"@type":"Organization","name":"Example Energy"},
         "description":"<p>Coordinate projects and prepare reports.</p>"}
        </script></head></html>
        """

        result = parse_job_page(html, "https://example.com/job/1")

        self.assertEqual(result["position_title"], "Project Support Officer")
        self.assertEqual(result["company"], "Example Energy")
        self.assertIn("Coordinate projects", result["job_description"])
        self.assertEqual(result["source"], "structured_job_posting")

    def test_reads_nested_structured_job_posting(self):
        html = """
        <script type="application/ld+json">
        {"page":{"content":{"@type":["Thing","JobPosting"],"title":"Policy Officer",
         "hiringOrganization":{"name":"Example Council"},
         "description":"<p>Prepare policy advice and stakeholder briefings.</p>"}}}
        </script>
        """

        result = parse_job_page(html, "https://example.com/job/2")

        self.assertEqual(result["position_title"], "Policy Officer")
        self.assertEqual(result["company"], "Example Council")

    def test_reads_visible_job_page_when_structured_data_is_missing(self):
        html = """
        <html><head><title>Project Coordinator | SEEK</title></head><body>
        <nav>Sign in</nav><main><h1>Project Coordinator</h1><p>Bright Energy Pty Ltd</p>
        <h2>About the role</h2><p>Coordinate project schedules, procurement, documentation,
        reporting and stakeholder meetings for a growing renewable energy delivery team.</p>
        <h2>What you'll bring</h2><ul><li>Three years of project coordination experience.</li>
        <li>Strong written communication and reporting skills.</li></ul></main></body></html>
        """

        result = parse_job_page(html, "https://example.com/job/3")

        self.assertEqual(result["source"], "page_body")
        self.assertEqual(result["position_title"], "Project Coordinator")
        self.assertEqual(result["company"], "Bright Energy Pty Ltd")
        self.assertIn("project schedules", result["job_description"])

    def test_separates_seek_style_full_job_ad(self):
        raw_text = """
        **Project Support Officer / Junior Project Manager**

        BayWa r.e. Solar Systems Pty Ltd
        Bibra Lake, Perth WA
        Full time

        **About the Role**
        We are seeking a highly organised project support professional to coordinate documentation,
        schedules, stakeholders, procurement and logistics across renewable energy projects.

        **Key Responsibilities**
        Maintain project registers and prepare progress reports for management review.
        """

        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["position_title"], "Project Support Officer / Junior Project Manager")
        self.assertEqual(result["company"], "BayWa r.e. Solar Systems Pty Ltd")
        self.assertEqual(result["warnings"], [])

    def test_warns_when_old_job_content_is_mixed_in(self):
        raw_text = """
        Project Administrator
        Sync Energy
        Perth WA
        About the Role
        Support Fexey battery projects by maintaining schedules, registers and reports.
        About BayWa r.e. Solar Systems
        This older advertisement describes a different solar distribution position and company.
        """

        result = parse_job_ad_text(raw_text, ["BayWa r.e. Solar Systems"])

        self.assertTrue(any("earlier saved job" in warning for warning in result["warnings"]))

    def test_ignores_seek_buttons_and_accepts_western_australia_in_company_name(self):
        raw_text = """
        Program Coordinator
        Minerals Research Institute of Western Australia
        View all jobs
        Share or report ad
        East Perth, Perth WA (Hybrid)
        Full time
        Apply
        Save
        The Position
        Coordinate education and workforce programs, stakeholder relationships, reporting and research scholarships across Western Australia.
        """

        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["company"], "Minerals Research Institute of Western Australia")

    def test_finds_company_from_job_body_when_header_is_missing(self):
        raw_text = """
        Contract Projects Administrators – Perth and Adelaide
        Metrowest is growing and we're looking for capable Projects Administrators to support our project delivery team in a varied and fast-paced role.
        You'll work closely with the project team to keep jobs running smoothly, from purchase orders and invoicing through to document control and reporting.
        What you'll be doing
        Raising purchase orders, maintaining job records, processing invoices and coordinating project documentation.
        What we're looking for
        Strong administration experience in construction, engineering or a similar project environment.
        Why join Metrowest
        Stable, growing business with a long-term project pipeline and supportive team.
        """

        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["company"], "Metrowest")
        self.assertNotEqual(result["company"], "What you'll be doing")

    def test_body_copy_does_not_treat_what_we_or_intro_sentence_as_job_identity(self):
        raw_text = """What We
We are currently experiencing a high demand for experienced Project Officers for multiple projects across the Perth Metro Area.
By registering your interest with Randstad, you gain direct access to unadvertised contract roles that contribute to high-profile initiatives, community infrastructure, and vital public policies shaping Western Australia.
Key Responsibilities
Depending on the specific department and level, your day-to-day responsibilities will include project coordination, reporting and stakeholder engagement.
"""

        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["company"], "Randstad")
        self.assertEqual(result["position_title"], "Project Officers")

    def test_generic_relationship_objects_are_not_company_names(self):
        for generic in ("Sales", "Customers", "Clients", "Teams", "Stakeholders", "Suppliers"):
            with self.subTest(generic=generic):
                result = parse_job_ad_text(f"""Job title: Fictional Coordinator
About the Role
You will work with {generic}, coordinating detailed fictional schedules, records and reports across several active projects.
What You Will Bring
Strong communication, administration, planning and organisational skills are required for this fictional opportunity.
""")
                self.assertEqual(result["company"], "")

    def test_capitalised_company_after_with_is_still_extracted(self):
        result = parse_job_ad_text("""Job title: Fictional Coordinator
About the Role
You will work with Example Projects Pty Ltd, coordinating detailed fictional schedules, records and reports across active projects.
What You Will Bring
Strong communication, administration, planning and organisational skills are required for this fictional opportunity.
""")

        self.assertEqual(result["company"], "Example Projects Pty Ltd")

    def test_opportunities_heading_and_what_we_are_looking_for_are_not_identity(self):
        for heading in ("About the Opportunities", "About Us", "What We Offer"):
            with self.subTest(heading=heading):
                result = parse_job_ad_text(f"""{heading}
We are currently experiencing a high demand for experienced Project Officers for multiple projects across the Perth Metro Area.
By registering your interest with Randstad, you gain direct access to unadvertised contract roles.
What We Are Looking For
Strong communication skills and project coordination experience.
""")
                self.assertEqual(result["company"], "Randstad")
                self.assertEqual(result["position_title"], "Project Officers")
        unknown = parse_job_ad_text("About the Opportunities\nReporting and briefing for executive leadership.\nWhat We Are Looking For\nStrong communication skills and project coordination experience.")
        self.assertEqual((unknown["company"], unknown["position_title"]), ("", ""))
        self.assertEqual(len(unknown["warnings"]), 2)

    def test_prefers_labelled_fields_and_extracts_modern_criteria_heading(self):
        raw_text = """
        Job details
        Location
        Perth WA
        Classification
        Administration & Office Support
        Job title: Senior Project Administrator
        Organisation: Horizon Infrastructure
        About the role
        Support complex infrastructure projects through document control, scheduling, reporting,
        procurement coordination and clear communication with internal and external stakeholders.
        What you will bring
        At least three years of project administration experience.
        Advanced document control and Excel skills.
        Strong written communication and attention to detail.
        How to apply
        Submit your resume and cover letter through the application portal.
        """

        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["position_title"], "Senior Project Administrator")
        self.assertEqual(result["company"], "Horizon Infrastructure")
        self.assertEqual(result["selection_criteria"], "")
        model = build_job_model(result["job_description"], result["selection_criteria"])
        self.assertTrue(any("document control" in item["criteria_text"].lower() for item in model["criteria"]))

    def test_srg_private_requirements_do_not_become_selection_criteria_or_include_benefits(self):
        raw_text = """Office Administrator
SRG Global
Perth WA

About the Role
We are looking for an organised and proactive Office Administrator to join our Facades team in Perth CBD.
This is a varied, project-focused administration role supporting procurement, workforce administration, project mobilisation and the day-to-day operation of the Facades office.
You'll work closely with the project team, providing essential administrative support as projects ramp up and workforce requirements increase.

What You'll Be Doing
- Managing office administration systems, processes and documentation.
- Acting as a key point of contact and liaising with internal stakeholders, vendors and service providers.
- Coordinating workforce administration including recruitment support, onboarding, inductions, training, timesheets and compliance records.
- Supporting procurement and project administration including purchase orders, vendor onboarding, PPE procurement and project reporting.
- Maintaining facilities, equipment, supplies, SharePoint and business records.
- Supporting the General Manager, Construction Manager and project teams.
- Contributing to continuous improvement and compliance with systems, safety and quality requirements.

About You
- Previous administration experience, preferably within construction, mining or similar.
- Strong attention to detail and ability to manage competing priorities.
- Excellent written and verbal communication.
- Good time management and organisational skills.
- Microsoft Office and Excel.
- D365 and/or Humanforce highly regarded.

We Offer
- Competitive salary package.
- Career development and progression opportunities.
- Corporate health insurance discounts.
- Corporate discounts on travel, novated leasing and lifestyle benefits.
- Supportive and collaborative team environment."""
        result = parse_job_ad_text(raw_text)
        model = build_job_model(result["job_description"], result["selection_criteria"])
        criteria = " ".join(item["criteria_text"] for item in model["criteria"]).lower()

        self.assertEqual(result["selection_criteria"], "")
        self.assertIn("administration experience", criteria)
        self.assertIn("d365", criteria)
        self.assertNotIn("salary", criteria)
        self.assertNotIn("health insurance", criteria)

    def test_bennco_selection_criteria_stops_before_employer_narrative(self):
        raw_text = """Project Administrator
Bennco Group
Selection Criteria
Experience in construction or mining (preferred)

Who We Are
Bennco Group is a multi-disciplinary building and construction contractor supporting Tier 1 clients across the Pilbara and wider WA.

Pride & Commitment – We own our work and get the job done.
Growth & Improvement – We push ourselves to evolve and excel.
Family & Loyalty – We look after our people and create a welcoming team culture.
Trust & Respect – We communicate openly and honour our commitments.
"""
        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["selection_criteria"], "Experience in construction or mining (preferred)")
        for excluded in ("Who We Are", "Bennco Group is", "Pride & Commitment", "Growth & Improvement", "Family & Loyalty", "Trust & Respect"):
            self.assertNotIn(excluded, result["selection_criteria"])

    def test_selection_criteria_stops_at_employer_narrative_heading_variants(self):
        headings = (
            "Our Values", "Company Values", "Our Culture", "Company Culture", "About Us", "About the Company",
            "About Our Company", "About the Organisation", "About the Organization", "What We Offer",
            "We Offer", "Benefits", "Employee Benefits", "Our Benefits", "Perks", "Rewards and Benefits", "Why Join Us",
            "What's in it for you", "What you'll get", "How to Apply", "Employer Questions",
        )
        for heading in headings:
            with self.subTest(heading=heading):
                result = parse_job_ad_text(
                    f"Project Officer\nExample Employer\nSelection Criteria\nStrong written communication skills.\n{heading}\nEmployer narrative and offers."
                )
                self.assertEqual(result["selection_criteria"], "Strong written communication skills.")

    def test_selection_criteria_keeps_genuine_multiline_and_values_related_criteria(self):
        result = parse_job_ad_text("""Project Officer
Example Employer
Essential Criteria
Demonstrated ability to work in accordance with organisational values.
Strong written communication skills.
Planning and organisation skills.
Demonstrated stakeholder engagement skills.
Our Values
We support our community.
""")

        self.assertEqual(result["selection_criteria"].splitlines(), [
            "Demonstrated ability to work in accordance with organisational values.",
            "Strong written communication skills.",
            "Planning and organisation skills.",
            "Demonstrated stakeholder engagement skills.",
        ])
        model = build_job_model(result["job_description"], result["selection_criteria"])
        self.assertEqual(model["requirement_mode"], "explicit_selection_criteria")
        self.assertEqual(len(model["criteria"]), 4)

    def test_private_requirements_without_formal_heading_remain_inferred(self):
        raw_text = """Office Administrator
Example Contractor
About You
Project and site administration experience.
Experience in construction or mining (preferred).
Who We Are
We deliver construction projects across Western Australia.
"""
        result = parse_job_ad_text(raw_text)
        model = build_job_model(result["job_description"], result["selection_criteria"])

        self.assertEqual(result["selection_criteria"], "")
        self.assertEqual(model["requirement_mode"], "inferred_requirements")

    def test_expands_short_zoo_heading_to_readable_advertised_name(self):
        raw_text = """
        Project Coordinator
        ZOO
        Region
        Perth
        The role supports minor works delivered for visitors at Perth Zoo.
        Key responsibilities
        Coordinate project records, contractors and scheduled activities across the site.
        Selection criteria
        Demonstrated project coordination and written communication skills.
        """

        result = parse_job_ad_text(raw_text)

        self.assertEqual(result["company"], "Perth Zoo")


if __name__ == "__main__":
    unittest.main()
