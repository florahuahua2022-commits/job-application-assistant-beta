import unittest

from app.reviewer_core import (
    REVIEW_POLICY_VERSION,
    SHARED_REVIEWER_SCHEMA_VERSION,
    findings_block_release,
    normalise_document_review,
    normalise_finding,
    normalise_saved_review,
    reconcile_review_grounding,
    review_output_is_complete,
)


class SharedReviewerCoreTests(unittest.TestCase):
    def test_summary_opening_without_explicit_source_confirmation_stays_blocking(self):
        description = ("The Summary uses a role label rather than the action-led opening required. "
                       "It is a generic statement, not a concrete supported action, and repeats the aggregate tenure.")
        self.check_saved_quality("internal_inconsistency", description, True)

    def test_technically_supported_back_reference_is_advisory(self):
        description = ("The Summary uses a vague back-reference. The back-reference is technically supported "
                       "but weak and the closing repeats the aggregate claim.")
        self.check_saved_quality("internal_inconsistency", description, False)
        self.check_saved_quality("internal_inconsistency", description + " The dates contradict the source.", True)

    def test_negated_fabrication_in_supported_thin_duplication_is_advisory(self):
        description = ("The first bullet at Fictional Observatory is so generic that it repeats another. "
                       "The fact is supported. No fabricated content; flagging as thin duplication.")
        self.check_saved_quality("evidence_mismatch", description, False)
        for problem in ("Wrong employer.", "The dates were fabricated.", "The duty is unsupported.",
                        "The level of responsibility is overstated."):
            self.check_saved_quality("evidence_mismatch", description + " " + problem, True)

    def check_saved_quality(self, kind, description, blocking):
        review = normalise_document_review({"status": "fail", "issues": [{
            "type": kind, "severity": "critical", "blocks_release": True, "description": description,
        }]}, "tailored_resume")
        for result in (review, normalise_saved_review(review)):
            self.assertEqual(result["status"], "fail" if blocking else "pass")
            finding = result["results"][0]["issues"][0]
            self.assertEqual(finding["severity"], "critical" if blocking else "advisory")
            self.assertIs(finding["blocks_release"], blocking)

    def test_supported_presentation_only_findings_survive_saved_review_as_advice(self):
        cases = [
            ("internal_inconsistency", "The Summary opens with a role label rather than an action-led sentence and repeats tenure. The facts are supported by the source."),
            ("internal_inconsistency", "The Summary uses a vague back-reference at that agency and repeats the duration. No fabrication."),
            ("evidence_mismatch", "The first bullet at Fictional Works is a generic role-scope statement. It is traceable to the CKB."),
        ]
        for kind, description in cases:
            with self.subTest(description=description):
                review = normalise_document_review({"status": "fail", "issues": [
                    {"type": kind, "description": description, "severity": "critical", "blocks_release": True}
                ]}, "tailored_resume")
                self.assertEqual(review["status"], "pass")
                saved = normalise_saved_review({**review, "remaining_issues": [{"blocks_release": True}]})
                self.assertEqual(saved["remaining_issues"], saved["results"][0]["issues"])
                self.assertEqual(saved["remaining_issues"][0]["severity"], "advisory")
                self.assertFalse(saved["remaining_issues"][0]["blocks_release"])

    def test_generic_wording_does_not_excuse_factual_conflicts_or_missing_support(self):
        for kind in ("internal_inconsistency", "evidence_mismatch", "unsupported_claim", "unsupported_inference"):
            for suffix in ("", " Supported by the source but attributed to the wrong employer.",
                           " No fabrication, but the dates contradict the source.",
                           " Supported by the source but the duty is overstated.",
                           " Supported by the source but the title is unsupported."):
                review = normalise_document_review({"issues": [{"type": kind,
                    "description": "Generic role-scope bullet." + suffix}]}, "tailored_resume")
                self.assertEqual(normalise_saved_review(review)["status"], "fail")

    def test_evidence_matched_slot_omission_is_advisory(self):
        finding = normalise_finding({
            "type": "requirement_omission",
            "description": "A Cover Letter priority has no evidence-matched narrative slot.",
        })

        self.assertFalse(finding["blocks_release"])
        self.assertEqual(finding["display_level"], "advisory")

    def test_no_evidence_for_unsupported_claim_still_blocks(self):
        finding = normalise_finding({
            "type": "unsupported_claim",
            "description": "There is no evidence for this claim.",
        })

        self.assertTrue(finding["blocks_release"])

    def test_quality_omissions_are_nonblocking_but_factual_findings_still_block(self):
        nonblocking = ("generation_under_utilized", "requirement_omission", "omitted_evidence_used",
                       "summary_target_role_missing", "summary_experience_claim_missing")
        for issue_type in nonblocking:
            with self.subTest(issue_type=issue_type):
                review = normalise_document_review({"status": "fail", "issues": [{
                    "type": issue_type, "severity": "critical", "blocks_release": True,
                    "description": "A fictional quality requirement is incomplete.",
                    "recommended_action": "Review the fictional draft.",
                }]}, "synthetic")
                self.assertEqual(review["status"], "pass")
                self.assertFalse(review["results"][0]["issues"][0]["blocks_release"])
        for issue_type in ("unsupported_claim", "unsupported_inference", "contradiction", "unmatched_evidence_used"):
            with self.subTest(issue_type=issue_type):
                review = normalise_document_review({"status": "fail", "issues": [{
                    "type": issue_type, "description": "The fictional draft contains an unsupported fact.",
                    "recommended_action": "Remove it.",
                }]}, "synthetic")
                self.assertEqual(review["status"], "fail")
                self.assertTrue(review["results"][0]["issues"][0]["blocks_release"])

        saved = normalise_saved_review({
            "status": "fail", "generation_status": "needs_review",
            "results": [{"criteria_id": "synthetic", "status": "fail", "issues": [{
                "type": "requirement_omission", "description": "A fictional priority is omitted.",
                "recommended_action": "Add it if useful.", "blocks_release": True,
            }]}],
        })
        self.assertEqual((saved["status"], saved["generation_status"]), ("pass", "clean"))

    def test_material_grounding_issues_have_deterministic_severity_and_block(self):
        finding = normalise_finding({
            "type": "fabricated_figure",
            "description": "The claimed 40% result is not in source_text.",
            "evidence": "No figure appears in EV001.",
            "location": "Second paragraph",
        })

        self.assertEqual(SHARED_REVIEWER_SCHEMA_VERSION, "1.0")
        self.assertEqual(finding["severity"], "critical")
        self.assertTrue(finding["blocks_release"])
        self.assertTrue(findings_block_release([finding]))

    def test_style_only_feedback_is_advisory_and_does_not_block(self):
        finding = normalise_finding({"type": "style_only", "description": "A shorter opening may read better."})

        self.assertEqual(finding["severity"], "advisory")
        self.assertFalse(finding["blocks_release"])
        self.assertFalse(findings_block_release([finding]))

    def test_unknown_issue_type_fails_closed_as_major(self):
        finding = normalise_finding({"type": "personal_preference", "description": "Use a different style."})

        self.assertEqual(finding["type"], "unknown_reviewer_issue")
        self.assertEqual(finding["severity"], "major")
        self.assertTrue(finding["blocks_release"])
        self.assertIn("personal_preference", finding["description"])

    def test_placeholder_reviewer_issue_is_incomplete_but_unknown_complete_type_fails_closed(self):
        self.assertFalse(review_output_is_complete({"issues": [{
            "type": "unknown", "description": "placeholder", "location": "...",
            "recommended_action": "n/a",
        }]}))
        self.assertTrue(review_output_is_complete({"issues": [{
            "type": "new_complete_type", "description": "A concrete defect is present.",
            "location": "Opening paragraph", "recommended_action": "Remove the concrete defect.",
        }]}))
        self.assertFalse(review_output_is_complete({"issues": [{
            "type": "requireme", "description": "placeholder",
        }]}))

    def test_incomplete_system_warning_stays_non_blocking_when_normalised(self):
        finding = normalise_finding({
            "type": "review_output_incomplete", "description": "The automatic review was incomplete.",
            "location": "Document review", "recommended_action": "Retry the review.",
        })
        self.assertEqual((finding["severity"], finding["display_level"], finding["blocks_release"]),
                         ("advisory", "warning", False))

    def test_document_review_does_not_fail_for_style_only_feedback(self):
        result = normalise_document_review({"status": "fail", "issues": [
            {"type": "style_only", "description": "A shorter opening may read better."},
        ]}, "cover_letter")

        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["results"][0]["criteria_id"], "cover_letter")

    def test_critical_issue_overrides_llm_pass_status(self):
        result = normalise_document_review({"status": "pass", "issues": [{
            "type": "fabricated_entity",
            "description": "The named program is absent from its permitted source.",
        }]}, "cover_letter")

        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["results"][0]["status"], "fail")
        self.assertTrue(result["results"][0]["issues"][0]["blocks_release"])

    def test_exact_document_quote_must_exist_in_current_content(self):
        review = normalise_document_review({"issues": [{
            "type": "fabricated_figure",
            "description": "The Professional Summary states 'over 12 years', which exceeds the allowed claim.",
            "location": "over 12 years",
            "location_kind": "exact_quote",
        }]}, "tailored_resume")

        reconcile_review_grounding(review, "Professional Summary\n12+ years of total employment experience")

        issue = review["results"][0]["issues"][0]
        self.assertEqual(review["status"], "pass")
        self.assertEqual(issue["grounding_status"], "unverified")
        self.assertEqual(issue["severity"], "advisory")
        self.assertFalse(issue["blocks_release"])
        self.assertEqual(review["review_policy_version"], REVIEW_POLICY_VERSION)

    def test_quote_matching_normalises_case_spacing_and_smart_punctuation(self):
        review = normalise_document_review({"issues": [{
            "type": "unsupported_claim",
            "description": "The CV states a claim.",
            "location": "Managed suppliers - and clients",
            "location_kind": "exact_quote",
        }]}, "tailored_resume")

        reconcile_review_grounding(review, "MANAGED  suppliers —\nand clients.")

        self.assertEqual(review["status"], "fail")
        self.assertEqual(review["results"][0]["issues"][0]["grounding_status"], "verified")

    def test_source_quote_is_not_checked_against_document_content(self):
        review = normalise_document_review({"issues": [{
            "type": "unsupported_claim",
            "description": "CKB source_text records 'Prepared monthly reports', but the CV overstates the responsibility.",
            "location": "Professional Summary",
            "location_kind": "section",
        }]}, "tailored_resume")

        reconcile_review_grounding(review, "## Professional Summary\nLed the reporting function.")

        self.assertEqual(review["status"], "fail")
        self.assertTrue(review["results"][0]["issues"][0]["blocks_release"])

    def test_document_and_source_quotes_are_assigned_to_their_own_contexts(self):
        review = normalise_document_review({"issues": [{
            "type": "unsupported_inference",
            "description": "The CV states 'Led monthly reporting', while CKB source_text records 'Prepared monthly reports'.",
            "location": "Led monthly reporting",
            "location_kind": "exact_quote",
        }]}, "tailored_resume")

        reconcile_review_grounding(review, "## Professional Summary\nLed monthly reporting across the team.")

        issue = review["results"][0]["issues"][0]
        self.assertEqual(review["status"], "fail")
        self.assertEqual(issue["grounding_status"], "verified")
        self.assertTrue(issue["blocks_release"])

    def test_paraphrased_finding_without_document_quote_is_preserved(self):
        review = normalise_document_review({"issues": [{
            "type": "unsupported_claim",
            "description": "The Professional Summary overstates the applicant's reporting responsibility.",
            "location": "Professional Summary",
        }]}, "tailored_resume")

        reconcile_review_grounding(review, "## Professional Summary\nLed the reporting function.")

        self.assertEqual(review["status"], "fail")
        self.assertTrue(review["results"][0]["issues"][0]["blocks_release"])

    def test_legacy_description_quote_claimed_as_document_text_is_grounded(self):
        review = normalise_document_review({"issues": [{
            "type": "unsupported_claim",
            "description": "The letter claims 'I led the project', but the evidence supports assistance only.",
            "location": "Opening paragraph",
        }]}, "cover_letter")

        reconcile_review_grounding(review, "I supported the project team.")

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"][0]["grounding_status"], "unverified")

    def test_section_finding_cannot_block_on_document_text_that_is_absent(self):
        review = normalise_document_review({"issues": [{
            "type": "unmatched_evidence_used",
            "description": "The letter uses Chevron evidence ('more than 10,000 community residents').",
            "location": "Evidence paragraph",
            "location_kind": "section",
        }]}, "cover_letter")

        reconcile_review_grounding(review, "At Avaintec, I coordinated meetings and maintained documentation.")

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"][0]["grounding_status"], "unverified")

    def test_reviewer_non_issue_with_no_change_required_is_discarded(self):
        review = normalise_document_review({"issues": [{
            "type": "unsupported_claim",
            "description": "The work-rights statement matches the Applicant Profile and is supported.",
            "location": "I hold permanent resident work rights.",
            "recommended_action": "No change required.",
        }]}, "cover_letter")

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_reviewer_non_issue_with_plain_no_change_is_discarded(self):
        review = normalise_document_review({"status": "fail", "issues": [{
            "type": "generation_under_utilized",
            "description": "This skills summary is acceptable and not a material issue.",
            "recommended_action": "No change.",
        }]}, "tailored_resume")

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_reviewer_non_issue_with_no_action_required_is_discarded(self):
        review = normalise_document_review({"issues": [{
            "type": "unmatched_evidence_used",
            "description": "Re-check: the evidence is selected. No issue.",
            "location": "Evidence paragraph",
            "recommended_action": "No action required.",
        }]}, "cover_letter")

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_reviewer_explicit_no_defect_and_advisory_only_findings_are_discarded(self):
        review = normalise_document_review({"issues": [
            {
                "type": "unsupported_claim",
                "description": "The selected evidence is retained. No actual defect.",
                "recommended_action": "None.",
            },
            {
                "type": "ai_tone",
                "description": "The summary opens with a concrete supported setting. No defect.",
                "recommended_action": "Advisory only.",
            },
        ]}, "tailored_resume")

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def _normalised_finding(self, issue_type, description, action):
        return normalise_document_review({"issues": [{
            "type": issue_type, "description": description, "recommended_action": action,
        }]}, "tailored_resume")["results"][0]["issues"][0]

    def test_hypothetical_unless_clause_does_not_turn_borderline_advice_into_a_blocker(self):
        finding = self._normalised_finding(
            "unsupported_claim",
            "This is borderline and flagged for verification. Overall it is not a material failure unless the label asserts a fictional setting not evidenced.",
            "Optionally reword the fictional label or retain it as permitted.",
        )
        self.assertFalse(finding["blocks_release"])

    def test_supported_duplicate_with_optional_consolidation_is_advisory(self):
        finding = self._normalised_finding(
            "unsupported_inference",
            "Technical Skills lists Aurora and Beacon, which are traceable to CKB skill evidence. However Aurora duplicates content conveyed by Beacon and a records bullet, thinly spanning two sections.",
            "Consider keeping the fictional skill in one location only.",
        )
        self.assertFalse(finding["blocks_release"])

    def test_informational_not_a_defect_with_no_action_stays_non_blocking(self):
        finding = self._normalised_finding(
            "contradiction", "This fictional observation is informational, not a defect.",
            "No action, but note that fictional near-duplicates could be consolidated.",
        )
        self.assertFalse(finding["blocks_release"])

    def test_material_problem_before_unless_still_blocks(self):
        finding = self._normalised_finding(
            "unsupported_claim",
            "The CV claims a fictional qualification that is unsupported unless another source is supplied.",
            "Optionally reword the fictional sentence.",
        )
        self.assertTrue(finding["blocks_release"])

    def test_supported_duplicate_with_a_real_unsupported_clause_still_blocks(self):
        finding = self._normalised_finding(
            "unsupported_inference",
            "Aurora is traceable to CKB evidence and overlaps another entry. However Beacon is not supported by the source.",
            "Consider keeping one entry.",
        )
        self.assertTrue(finding["blocks_release"])

    def test_consider_alone_does_not_downgrade_a_finding(self):
        finding = self._normalised_finding(
            "unsupported_inference", "The fictional statement changes the responsibility level.",
            "Consider revising the sentence.",
        )
        self.assertTrue(finding["blocks_release"])

    def test_informational_finding_with_unsupported_claim_still_blocks(self):
        finding = self._normalised_finding(
            "unsupported_claim", "The document claims an unsupported fictional qualification; informational only.",
            "No action.",
        )
        self.assertTrue(finding["blocks_release"])


if __name__ == "__main__":
    unittest.main()
