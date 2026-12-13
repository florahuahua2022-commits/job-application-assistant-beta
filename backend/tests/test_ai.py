import json
import re
import threading
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from openai import APIConnectionError

from app import ai
from app.reviewer_core import normalise_document_review, normalise_saved_review


class GenerateDraftTests(unittest.TestCase):
    def test_repaired_summary_scope_is_checked_even_when_reviewer_passes(self):
        claim = "8+ years of total employment experience"
        plan = {"selected_evidence": [{"evidence_id": "PUBLIC"}], "summary_contract": {
            "allowed_experience_claim": claim, "work_environment": {"text": "public-sector administration",
                                                                     "evidence_ids": ["PUBLIC"]}}}
        draft = "## Professional Summary\nCoordinator with " + claim + " across public-sector administration."
        candidate = draft.replace("across", "within")
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'), \
             patch.object(ai, "auto_fix_tailored_resume", return_value=candidate):
            _, review = ai.repair_tailored_resume(draft, "[]", "{}", json.dumps(plan))
        self.assertEqual(review["versions"][1]["content"], candidate)
        for item in [v["review"] for v in review["versions"]] + [normalise_saved_review(review, plan=plan)]:
            self.assertEqual(item["status"], "fail")
            findings = [issue for row in item["results"] for issue in row["issues"]]
            self.assertEqual([issue["type"] for issue in findings], ["summary_tenure_scope_expanded"])
            self.assertTrue(findings[0]["blocks_release"])

    def test_repair_stops_after_first_non_improving_blocking_review(self):
        def blocking():
            return {"status": "fail", "results": [{"issues": [
                {"type": "unsupported_claim", "severity": "critical", "blocks_release": True},
            ]}]}
        reviews = [blocking(), blocking()]
        repairs = []
        _chosen, result = ai._repair_document(
            "draft", lambda _text: reviews.pop(0),
            lambda text, _review: repairs.append(text) or text + " revised", 2,
        )
        self.assertEqual(len(repairs), 1)
        self.assertEqual(result["telemetry"]["repair_rounds"], 1)


    def test_resume_reviewer_reuses_second_attempt_for_incomplete_output(self):
        incomplete = json.dumps({"status": "fail", "issues": [{
            "type": "unknown", "description": "placeholder", "location": "...",
            "recommended_action": "n/a",
        }]})
        valid = json.dumps({"status": "pass", "issues": []})
        plan = json.dumps({"selected_evidence": [{"evidence_id": "EV-FICTION"}], "roles": []})
        with patch.object(ai, "_selection_provider_response", side_effect=[incomplete, valid]) as provider:
            review = ai.review_tailored_resume("[]", "{}", plan, "Fictional supported draft")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(review["status"], "pass")

    def test_persistently_incomplete_review_is_pending_non_blocking_warning(self):
        incomplete = json.dumps({"status": "fail", "issues": [{
            "type": "unknown", "description": "placeholder", "location": "...",
            "recommended_action": "n/a",
        }]})
        plan = json.dumps({"selected_evidence": [{"evidence_id": "EV-FICTION"}], "roles": []})
        with patch.object(ai, "_selection_provider_response", return_value=incomplete) as provider:
            review = ai.review_tailored_resume("[]", "{}", plan, "Fictional supported draft")
        issues = [issue for row in review["results"] for issue in row["issues"]]
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(review["status"], "pending")
        self.assertEqual(review["factual_status"], "pending")
        self.assertEqual([issue["type"] for issue in issues], ["review_output_incomplete"])
        self.assertFalse(issues[0]["blocks_release"])

    def test_cover_reviewer_reuses_second_attempt_for_incomplete_output(self):
        incomplete = json.dumps({"status": "fail", "issues": [{"type": "requireme", "description": "placeholder"}]})
        plan = json.dumps({"priorities": [{"criteria_id": "C-FICTION"}], "selected_evidence": []})
        with patch.object(ai, "_selection_provider_response", side_effect=[incomplete, '{"status":"pass","issues":[]}']) as provider:
            review = ai.review_cover_letter("[]", "{}", plan, None, "Fictional letter")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(review["status"], "pass")

    def test_persistently_incomplete_cover_review_is_one_pending_warning(self):
        incomplete = json.dumps({"status": "fail", "issues": [{"type": "requireme", "description": "placeholder"}]})
        plan = json.dumps({"priorities": [{"criteria_id": "C-FICTION"}], "selected_evidence": []})
        with patch.object(ai, "_selection_provider_response", return_value=incomplete) as provider:
            review = ai.review_cover_letter("[]", "{}", plan, None, "Fictional letter")
        issues = [issue for row in review["results"] for issue in row["issues"]]
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(review["status"], "pending")
        self.assertEqual([issue["type"] for issue in issues], ["review_output_incomplete"])
        self.assertFalse(issues[0]["blocks_release"])

    def test_cover_review_identity_fields_have_blocking_and_advisory_tiers(self):
        identity = {"department_full_name": "Department of Fictional Services", "role_title": "Project Officer",
                    "position_number": "POS-12345", "location": "Example City"}
        job_model = json.dumps({"job_identity": identity})
        plan = json.dumps({"priorities": [{"criteria_id": "C-FICTION"}], "selected_evidence": []})
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            blocking = ai.review_cover_letter("[]", job_model, plan, None, "A general application letter.")
            advisory = ai.review_cover_letter(
                "[]", job_model, plan, None,
                "Project Officer, Department of Fictional Services. A supported application letter.",
            )
        blocking_issues = [issue for row in blocking["results"] for issue in row["issues"]]
        advisory_issues = [issue for row in advisory["results"] for issue in row["issues"]]
        self.assertEqual(blocking["status"], "fail")
        self.assertEqual({issue["field"] for issue in blocking_issues if issue["blocks_release"]},
                         {"department_full_name", "role_title"})
        self.assertEqual(advisory["status"], "pass")
        self.assertEqual({issue["field"] for issue in advisory_issues}, {"position_number", "location"})
        self.assertTrue(all(issue["severity"] == "advisory" and not issue["blocks_release"] for issue in advisory_issues))

    def test_cover_review_does_not_block_on_required_date_or_partial_priority_omission(self):
        review = {
            "status": "fail",
            "results": [{"criteria_id": "cover_letter", "status": "fail", "issues": [
                {"type": "contradiction", "severity": "critical", "blocks_release": True,
                 "description": "The current review date is not an applicant fact.",
                 "location": date.today().strftime("%d %B %Y").lstrip("0")},
                {"type": "requirement_omission", "severity": "major", "blocks_release": True,
                 "description": "Priority PARTIAL is not fully addressed.", "location": "Document-wide"},
            ]}],
        }
        review["results"][0]["issues"][1]["description"] = "Priority STRONG is covered, while PARTIAL is under-represented."
        plan = {"priorities": [
            {"criteria_id": "STRONG", "coverage": "strong"},
            {"criteria_id": "PARTIAL", "coverage": "partial"},
        ]}

        ai.reconcile_cover_letter_plan_findings(review, plan)

        self.assertEqual(review["status"], "pass")
        self.assertEqual(len(review["results"][0]["issues"]), 1)
        self.assertEqual(review["results"][0]["issues"][0]["severity"], "advisory")
        self.assertFalse(review["results"][0]["issues"][0]["blocks_release"])
    def test_deepseek_captures_content_free_termination_telemetry(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"pass"}'), finish_reason="length")],
            usage=SimpleNamespace(completion_tokens=321),
        )
        with patch.object(ai.settings, "deepseek_api_key", "synthetic-key"), patch.object(ai, "OpenAI") as client:
            client.return_value.chat.completions.create.return_value = response
            result = ai._deepseek_draft("private prompt")

        self.assertEqual(result, '{"status":"pass"}')
        self.assertEqual(ai.provider_response_telemetry(), {
            "provider": "deepseek", "model": ai.settings.deepseek_model,
            "finish_reason": "length", "response_characters": 17, "completion_tokens": 321,
        })
        self.assertNotIn("private prompt", json.dumps(ai.provider_response_telemetry()))

    def test_deepseek_telemetry_tolerates_missing_usage(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason=None)], usage=None,
        )
        with patch.object(ai.settings, "deepseek_api_key", "synthetic-key"), patch.object(ai, "OpenAI") as client:
            client.return_value.chat.completions.create.return_value = response
            ai._deepseek_draft("private prompt")

        self.assertEqual(ai.provider_response_telemetry()["response_characters"], 2)
        self.assertIsNone(ai.provider_response_telemetry()["completion_tokens"])
    def test_resume_review_errors_use_only_safe_fix_types(self):
        review = {"results": [{"issues": [
            {"type": "unsupported_claim", "severity": "critical", "description": "Excel is not mentioned in source_text.", "location": "Advanced Excel"},
            {"type": "unsupported_inference", "severity": "major", "description": "The CKB does not provide dates supporting this duration.", "location": "10+ years"},
            {"type": "style_only", "severity": "advisory", "description": "Split a long sentence.", "location": "Summary"},
        ]}]}

        errors = ai.classify_resume_review_errors(review)

        self.assertEqual([item["fix_type"] for item in errors], ["remove", "remove_or_soften"])
        self.assertEqual([item["id"] for item in errors], ["err_1", "err_2"])

    def test_post_repair_validation_uses_review_plan_issues_content_order(self):
        review = {"status": "pass", "results": [{"criteria_id": "tailored_resume", "status": "pass", "issues": []}]}
        result = ai.reconcile_resume_structure_findings(
            review, {"roles": []}, [{
                "code": "missing_required_section", "message": "A required section is missing.",
                "blocks_release": True,
            }], "Fictional repaired resume",
        )
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["results"][-1]["issues"][0]["description"], "A required section is missing.")

    def test_resume_auto_fix_prompt_prefers_removal_and_uses_ckb_only(self):
        errors = [{"id": "err_1", "claim": "Advanced Excel", "issue": "Not in CKB", "fix_type": "remove"}]
        with patch.object(ai, "_openai_draft", return_value="## Professional Summary\nSupported reporting.") as provider:
            fixed = ai.auto_fix_tailored_resume(
                "## Key Skills\n- Advanced Excel", errors,
                '[{"source_text":"Supported reporting."}]', "Work rights: permanent resident",
            )

        prompt = provider.call_args.args[0]
        self.assertIn('For fix_type "remove", delete', prompt)
        self.assertIn("only ground truth", prompt)
        self.assertIn("Do not introduce any new claim", prompt)
        self.assertIn("government employer alone is not evidence", prompt)
        self.assertIn("Work rights: permanent resident", prompt)
        self.assertNotIn("Advanced Excel", fixed)

    def test_resume_repair_stops_after_first_non_improving_correction(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "unsupported_claim", "severity": "critical", "description": "Excel is not mentioned.", "location": "Excel"
        }]}]}
        with patch.object(ai, "review_tailored_resume", side_effect=[failed, failed, failed]) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume", side_effect=["fixed once", "fixed twice"]
        ) as fixer:
            content, review = ai.repair_tailored_resume("draft", "[]", "{}", "{}")

        self.assertEqual(content, "draft")
        self.assertEqual(len(review["versions"]), 2)
        self.assertEqual(reviewer.call_count, 2)
        self.assertEqual(fixer.call_count, 1)
        self.assertEqual(review["generation_status"], "needs_review")

    def test_version_scoring_prefers_limit_compliant_candidate_over_lower_issue_count(self):
        def content(count):
            return "## Work Experience\n### Officer\nFictional Organisation\n" + "\n".join(
                f"- Supported fictional task {index}." for index in range(count)
            )
        def review(types):
            return normalise_document_review({"status": "fail", "issues": [
                {"type": issue_type, "description": f"Synthetic {issue_type} finding {index}.",
                 "recommended_action": "Correct the synthetic finding."}
                for index, issue_type in enumerate(types)
            ]}, "tailored_resume")
        reviews = [
            review(["unsupported_claim"] * 5),
            review(["unsupported_claim"] * 2 + ["work_experience_bullet_limit_exceeded"]),
            review(["unsupported_claim"] * 3),
        ]
        candidates = iter([content(21), content(20)])
        chosen, result = ai._repair_document(content(20), lambda _: reviews.pop(0), lambda *_: next(candidates), 2)
        self.assertEqual(chosen, content(20))
        self.assertEqual(result["selected_round"], 2)

    def test_product_limit_warning_does_not_trigger_repair(self):
        warning = {"status": "pass", "results": [{"issues": [{
            "type": "resume_too_long", "severity": "major", "blocks_release": False,
            "description": "The CV exceeds the product-recommended limit of 750 words.",
        }]}]}
        with patch.object(ai, "review_tailored_resume", return_value=warning) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume"
        ) as fixer:
            content, review = ai.repair_tailored_resume("word " * 751, "[]", "{}", "{}")

        self.assertEqual(reviewer.call_count, 1)
        fixer.assert_not_called()
        self.assertEqual(review["status"], "pass")

    def test_incomplete_non_blocking_review_does_not_start_repair(self):
        pending = {"status": "pending", "factual_status": "pending", "quality_status": "pending",
                   "results": [{"issues": [{"type": "review_output_incomplete", "severity": "advisory",
                                              "blocks_release": False}]}]}
        with patch.object(ai, "review_tailored_resume", return_value=pending) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume"
        ) as fixer:
            _content, review = ai.repair_tailored_resume("Fictional draft", "[]", "{}", "{}")
        self.assertEqual(reviewer.call_count, 1)
        fixer.assert_not_called()
        self.assertEqual(review["status"], "pending")

    def test_employer_length_only_repair_runs_once_and_rejects_longer_candidate(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "resume_too_long", "severity": "major", "blocks_release": True,
            "description": "The CV exceeds the employer limit.",
        }]}]}
        longer = "word " * 761
        with patch.object(ai, "review_tailored_resume", return_value=failed) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume", return_value=longer
        ) as fixer:
            content, review = ai.repair_tailored_resume("word " * 760, "[]", "{}", "{}")

        self.assertEqual(content.split(), ["word"] * 760)
        self.assertEqual(reviewer.call_count, 1)
        self.assertEqual(fixer.call_count, 1)
        self.assertEqual(review["telemetry"]["repair_rounds"], 0)

    def test_employer_length_only_repair_accepts_one_shorter_candidate(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "resume_too_long", "severity": "major", "blocks_release": True,
            "description": "The CV exceeds the employer limit.",
        }]}]}
        passed = {"status": "pass", "results": [{"issues": []}]}
        shorter = "word " * 700
        with patch.object(ai, "review_tailored_resume", side_effect=[failed, passed]) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume", return_value=shorter
        ):
            content, review = ai.repair_tailored_resume("word " * 760, "[]", "{}", "{}")
        self.assertEqual(len(content.split()), 700)
        self.assertEqual(reviewer.call_count, 2)
        self.assertEqual(review["status"], "pass")

    def test_bullet_limit_repair_is_monotonic_and_rejects_longer_candidate(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "work_experience_bullet_limit_exceeded", "severity": "major", "blocks_release": True,
            "description": "The Work Experience bullet limit is exceeded.",
        }]}]}
        with patch.object(ai, "review_tailored_resume", return_value=failed) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume", return_value="word " * 51,
        ) as fixer:
            content, review = ai.repair_tailored_resume("word " * 50, "[]", "{}", "{}")
        self.assertEqual(len(content.split()), 50)
        self.assertEqual(reviewer.call_count, 1)
        self.assertEqual(fixer.call_count, 1)
        self.assertEqual(review["telemetry"]["repair_rounds"], 0)

    def test_bullet_limit_repair_rejects_more_bullets_at_the_same_word_count(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "work_experience_bullet_limit_exceeded", "severity": "major", "blocks_release": True,
        }]}]}
        original = "## Work Experience\n- Alpha beta.\nGamma delta."
        more_bullets = "## Work Experience\n- Alpha beta.\n- Gamma delta."
        with patch.object(ai, "review_tailored_resume", return_value=failed), patch.object(
            ai, "auto_fix_tailored_resume", return_value=more_bullets,
        ):
            content, review = ai.repair_tailored_resume(original, "[]", "{}", "{}")
        self.assertEqual(content, original)
        self.assertEqual(review["telemetry"]["repair_rounds"], 0)

    def test_bullet_limit_repair_accepts_fewer_bullets_at_the_same_word_count(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "work_experience_bullet_limit_exceeded", "severity": "major", "blocks_release": True,
        }]}]}
        passed = {"status": "pass", "results": [{"issues": []}]}
        original = "## Work Experience\n- Alpha beta.\n- Gamma delta."
        fewer_bullets = "## Work Experience\n- Alpha beta.\nGamma delta."
        with patch.object(ai, "review_tailored_resume", side_effect=[failed, passed]), patch.object(
            ai, "auto_fix_tailored_resume", return_value=fewer_bullets,
        ):
            content, review = ai.repair_tailored_resume(original, "[]", "{}", "{}")
        self.assertEqual(content, fewer_bullets)
        self.assertEqual(review["status"], "pass")

    def test_resume_repair_returns_early_when_clean(self):
        clean = {"status": "pass", "results": [{"issues": []}]}
        with patch.object(ai, "review_tailored_resume", return_value=clean) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume"
        ) as fixer:
            content, review = ai.repair_tailored_resume("draft", "[]", "{}", "{}")

        self.assertEqual(content, "draft")
        self.assertEqual(reviewer.call_count, 1)
        fixer.assert_not_called()
        self.assertEqual(review["generation_status"], "clean")

    def test_resume_repair_restores_timeline_after_each_ai_fix(self):
        failed = {"status": "fail", "results": [{"issues": [{
            "type": "unsupported_claim", "severity": "major", "location": "claim",
        }]}]}
        passed = {"status": "pass", "results": [{"issues": []}]}
        plan = '{"timeline":{"groups":[{"entries":["Core Color, E-commerce Operations | 2022"]}]},"selected_evidence":[]}'
        with patch.object(ai, "review_tailored_resume", side_effect=[failed, passed]) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume", return_value="## Work Experience\nCurrent role"
        ):
            content, review = ai.repair_tailored_resume(
                "## Work Experience\nCurrent role\n\n## Additional Experience\nCore Color, E-commerce Operations | 2022",
                "[]", "{}", plan,
            )

        self.assertEqual(review["status"], "pass")
        self.assertIn("Core Color, E-commerce Operations | 2022", content)
        self.assertIn("Core Color, E-commerce Operations | 2022", reviewer.call_args_list[1].args[3])

    def test_resume_repair_deduplicates_technical_skills_before_next_review(self):
        failed = {"status": "fail", "results": [{"issues": [{"type": "unsupported_claim", "severity": "major"}]}]}
        passed = {"status": "pass", "results": [{"issues": []}]}
        plan = '{"timeline":{"groups":[]},"selected_evidence":[]}'
        repaired = """## Work Experience
### Finance Administration Officer
- Used Dayforce and supported improvements in records management systems.
## Technical Skills
- Dayforce
- Records management systems"""
        with patch.object(ai, "review_tailored_resume", side_effect=[failed, passed]) as reviewer, patch.object(
            ai, "auto_fix_tailored_resume", return_value=repaired
        ):
            content, review = ai.repair_tailored_resume(
                "## Work Experience\nCurrent role", "[]", "{}", plan,
            )

        self.assertEqual(review["status"], "pass")
        self.assertNotIn("## Technical Skills", content)
        self.assertNotIn("## Technical Skills", reviewer.call_args_list[1].args[3])

    def test_resume_repair_deduplicates_items_inside_composite_technical_skill_line(self):
        content = """## Professional Summary
Used Dayforce and records management systems.
## Work Experience
Experience
## Technical Skills
- Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems"""

        polished = ai.deduplicate_resume_skills(content)

        self.assertIn("Microsoft Excel (Advanced), Word, Outlook, Teams", polished)
        self.assertNotIn("; Dayforce", polished)
        self.assertNotIn("; records management systems", polished)

    def test_composite_technical_skill_line_removes_empty_section(self):
        content = """## Professional Summary
Used Dayforce and records management systems.
## Work Experience
Experience
## Technical Skills
- Dayforce; records management systems"""

        self.assertNotIn("## Technical Skills", ai.deduplicate_resume_skills(content))

    def test_composite_technical_skills_preserve_parenthesized_comma_group(self):
        content = """## Professional Summary
Used Dayforce.
## Work Experience
Experience
## Technical Skills
- Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce"""

        polished = ai.deduplicate_resume_skills(content)

        self.assertIn("- Microsoft Excel (Advanced), Word, Outlook, Teams", polished)
        self.assertNotIn("; Dayforce", polished)

    def test_resume_reviewer_checks_factual_curation_and_relevance(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared monthly reports."}]'
        job_model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        plan = '{"selected_evidence":[{"evidence_id":"EV001"}],"required_sections":["Professional Summary","Key Skills","Work Experience"]}'
        reviewer_output = '{"status":"fail","issues":[{"type":"fabricated_figure","description":"The 40% result is not in the CKB."}]}'
        with patch.object(ai, "_openai_draft", return_value=reviewer_output) as provider:
            result = ai.review_tailored_resume(
                ckb, job_model, plan, "## Professional Summary\nText", "Work rights: permanent resident"
            )

        prompt = provider.call_args.args[0]
        self.assertIn("factual and relevance Reviewer", prompt)
        self.assertIn("role headers do not follow the plan order", prompt)
        self.assertIn("Use missing_role_header", prompt)
        self.assertIn("role_order_mismatch", prompt)
        self.assertIn("omitted_role_expanded", prompt)
        self.assertIn("include_role_header", prompt)
        self.assertIn("adjacent", prompt)
        self.assertIn("continuity_only", prompt)
        self.assertNotIn("Do not penalise factual compression or reordering", prompt)
        self.assertIn("does not prove current employment", prompt)
        self.assertIn("government employer", prompt)
        self.assertIn("Work rights: permanent resident", prompt)
        self.assertIn("The CV may omit availability entirely", prompt)
        self.assertIn("unqualified summary capability", prompt)
        self.assertIn("same skill evidence across Key Skills and Technical Skills", prompt)
        self.assertIn("unsupported setting named in the Summary", prompt)
        self.assertIn("Accept a standalone total-tenure sentence", prompt)
        self.assertIn("thin selected evidence repeated across CV sections", prompt)
        self.assertIn("adjacent evidence presented without explicit transferable framing", prompt)
        self.assertIn("may name selected earlier examples without enumerating every intervening role", prompt)
        self.assertIn("Concise Key Skills labels may reuse supported action nouns", prompt)
        self.assertIn("Never flag an exact plan.timeline entry", prompt)
        self.assertIn("requirement_id", prompt)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["results"][0]["issues"][0]["severity"], "critical")

    def test_resume_repair_uses_only_selected_evidence_and_preserves_plan_authority(self):
        ckb = '[{"evidence_id":"KEEP","source_text":"Transferable coordination."},{"evidence_id":"OMIT","source_text":"Advanced payroll."}]'
        plan = '{"roles":[{"source_section":"Current role","include_role_header":true,"curation_action":"compress","max_bullets":0,"evidence_framing":"continuity_only"}],"selected_evidence":[{"evidence_id":"KEEP","evidence_framing":"adjacent"}],"omitted_evidence_ids":["OMIT"]}'
        errors = [{"id":"err_1","claim":"claim","issue":"unsupported","fix_type":"remove_or_soften"}]
        with patch.object(ai, "_openai_draft", return_value="Fixed") as provider:
            ai.auto_fix_tailored_resume("Draft", errors, ckb, resume_plan_json=plan)
        prompt = provider.call_args.args[0]
        self.assertIn("Transferable coordination", prompt)
        self.assertNotIn("Advanced payroll", prompt)
        self.assertIn("Preserve the current plan.roles order", prompt)
        self.assertIn("Do not convert adjacent evidence into direct ownership", prompt)
        self.assertIn("continuity_only", prompt)
        self.assertIn("visible role header even when max_bullets is zero", prompt)
        self.assertIn("each action phrase to its own employer", prompt)
        self.assertIn("action-led", prompt)
        self.assertIn("Do not replace supported wording with a broader workflow descriptor", prompt)
        self.assertIn("Remove a Key Skills label when the same fact already appears", prompt)
        self.assertIn("Separate total tenure from the work environment", prompt)
        self.assertIn("every material term in a Key Skills label", prompt)

    def test_resume_role_order_fix_moves_complete_kenya_block_only(self):
        content = """## Work Experience
### Executive Assistant | Avaintec
Nov 2017 - Jan 2019
- Managed the executive diary.

### Project Administration Officer | CCCC Kenya
Jan 2016 - Aug 2019
- Coordinated project records.

## Education
Confirmed qualification.
"""
        plan = {"roles": [
            {"employer_marker": "CCCC Kenya", "role_marker": "Project Administration Officer", "include_role_header": True},
            {"employer_marker": "Avaintec", "role_marker": "Executive Assistant", "include_role_header": True},
        ]}
        errors = ai.classify_resume_review_errors({"results": [{"issues": [{
            "type": "role_order_mismatch", "severity": "critical",
            "description": "The CV role headers do not follow reverse chronological Resume Plan order.",
            "location": "Resume structure",
        }]}]})

        with patch.object(ai, "_selection_provider_response") as provider:
            fixed = ai.auto_fix_tailored_resume(content, errors, "[]", resume_plan_json=json.dumps(plan))

        self.assertEqual(errors[0]["fix_type"], "role_order_mismatch")
        self.assertEqual(fixed, """## Work Experience
### Project Administration Officer | CCCC Kenya
Jan 2016 - Aug 2019
- Coordinated project records.

### Executive Assistant | Avaintec
Nov 2017 - Jan 2019
- Managed the executive diary.

## Education
Confirmed qualification.
""")
        provider.assert_not_called()

    def test_deterministic_role_checks_override_ai_pass_and_remove_omitted_block(self):
        content = """## Work Experience
### Omitted Officer | Old Employer
Jan 2015 - Dec 2015
- Old duty.

### Current Officer | Current Employer
Jan 2020 - Present
- Current duty.
"""
        plan = {"selected_evidence": [{"evidence_id": "CURRENT"}], "roles": [
            {"employer_marker": "Current Employer", "role_marker": "Current Officer", "include_role_header": True},
            {"employer_marker": "Old Employer", "role_marker": "Omitted Officer", "include_role_header": False},
        ]}
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        findings = [issue for result in review["results"] for issue in result["issues"]]
        self.assertEqual(review["status"], "fail")
        self.assertEqual({issue["type"] for issue in findings}, {"role_order_mismatch", "omitted_role_expanded"})

        fixed = ai.auto_fix_tailored_resume(content, ai.classify_resume_review_errors(review), "[]", resume_plan_json=json.dumps(plan))
        self.assertEqual(fixed, """## Work Experience
### Current Officer | Current Employer
Jan 2020 - Present
- Current duty.
""")

    def test_deterministic_role_pass_discards_explicit_ai_structure_failure(self):
        content, plan = self._correct_two_role_resume()
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "missing_role_header", "description": "Avaintec is absent from the CV.",
        }]})

        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_timeline_only_identity_line_discards_ai_expanded_role_false_positive(self):
        content = """## Professional Summary
Managed scheduling and client communication.

## Work Experience
### Independent Support Worker
Self-employed via Mable | August 2025 - January 2026
- Managed scheduling and direct client communication.

## Additional Experience
Core Color, E-commerce Operations | 2022

## Education
Bachelor of Arts
"""
        plan = {
            "selected_evidence": [{"evidence_id": "MABLE"}],
            "roles": [{
                "source_section": "Work > Core Color",
                "role_marker": "E-commerce Operations",
                "employer_marker": "Core Color",
                "display_period": "2022",
                "display_mode": "timeline_only",
                "timeline_only_due_to_thin_evidence": True,
                "curation_action": "omit",
                "include_role_header": False,
                "selected_evidence_ids": [],
                "max_bullets": 0,
            }],
            "timeline": {"groups": [{"entries": ["Core Color, E-commerce Operations | 2022"]}]},
        }
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "unsupported_inference",
            "description": "Core Color is presented under Additional Experience with no duties, so the heading suggests an expanded role.",
            "evidence": "display_mode timeline_only; curation_action omit",
            "location": "Core Color, E-commerce Operations | 2022",
            "recommended_action": "Remove the timeline-only role.",
        }]})

        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_all_requirement_omissions_are_advisory(self):
        content = "## Professional Summary\nManaged scheduling.\n## Key Skills\n- Scheduling\n## Work Experience\nExperience"
        gap_plan = {
            "selected_evidence": [{"evidence_id": "EV1", "supports_requirements": []}],
            "advertised_skill_tags": [{"criteria_id": "SAP1", "text": "SAP", "match_type": "gap", "evidence_ids": []}],
            "source_groups": [{"evidence_ids": ["EV1"], "source_detail": "Managed scheduling."}],
        }
        supported_plan = {
            "selected_evidence": [{"evidence_id": "EV1", "supports_requirements": ["COMP1"]}],
            "advertised_skill_tags": [{"criteria_id": "COMP1", "text": "Computer literacy", "match_type": "direct", "evidence_ids": ["EV1"]}],
            "source_groups": [{"evidence_ids": ["EV1"], "source_detail": "Managed scheduling."}],
        }
        gap = {"type": "requirement_omission", "requirement_id": "SAP1", "description": "SAP is not covered.", "location": "Key Skills"}
        supported = {"type": "requirement_omission", "requirement_id": "COMP1", "description": "Computer literacy is not covered.", "location": "Key Skills"}

        with patch.object(ai, "_selection_provider_response", side_effect=[json.dumps({"status": "fail", "issues": [gap]}), json.dumps({"status": "fail", "issues": [supported]})]):
            gap_review = ai.review_tailored_resume("[]", "{}", json.dumps(gap_plan), content)
            supported_review = ai.review_tailored_resume("[]", "{}", json.dumps(supported_plan), content)

        gap_issue = gap_review["results"][0]["issues"][0]
        self.assertEqual((gap_review["status"], gap_issue["blocks_release"]), ("pass", False))
        self.assertEqual((supported_review["status"], supported_review["results"][0]["issues"][0]["blocks_release"]), ("pass", False))

    def test_shared_job_model_requirement_gaps_are_advisory_but_strong_supported_omissions_block(self):
        sap = {
            "type": "requirement_omission", "severity": "major", "blocks_release": True,
            "requirement_id": "CDB2979FE64", "location": "document_wide",
            "description": "The CV does not mention SAP at all, and the CKB contains no SAP evidence (only the unrelated Dayforce and Microsoft tools). Because the employer lists SAP as a preferred criterion and no applicant evidence can address it, this can only be raised as a disclosure consideration; it cannot be covered by the CV without fabricating evidence.",
            "evidence": "JD: 'SAP experience would be preferred'; CKB EV6C37A04EB21C: 'Systems: Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems'",
            "recommended_action": "Do not add SAP to the CV. If the employer's process explicitly requires commenting on preferred experience, disclose only that Dayforce and Microsoft tools are the systems evidenced in the CKB; otherwise leave the CV as is.",
            "location_kind": "document_wide",
        }
        warehouse = {
            "type": "requirement_omission", "severity": "major", "blocks_release": True,
            "requirement_id": "C1F4EAD92BF", "location": "## Work Experience",
            "description": "The Job Description requirement 'A strong background in admin and warehouse knowledge would be beneficial' is only partially reflected. Admin background is evidenced across multiple roles; warehouse knowledge or experience is absent from the CKB and is not addressed in the CV at all. The plan selected no warehouse evidence (none exists). The CV does not need to state a deficit, but the relevance framing for this criterion is limited to administration only.",
            "evidence": "A strong background in admin and warehouse knowledge would be beneficial.",
            "recommended_action": "No fabricated warehouse content should be added. Ensure the CV does not imply warehouse experience; retain only supported administrative and coordination evidence.",
            "location_kind": "section",
        }
        computer_literacy = {
            "type": "requirement_omission", "severity": "major", "blocks_release": True,
            "requirement_id": "C1C07BF6246", "location": "## Technical Skills",
            "description": "The advertised requirement for computer literacy (Excel, Outlook, Word) has selected supporting evidence in the SKILLS record (EV6C37A04EB21C: 'Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems'). The CV lists Excel, Word, Outlook and Teams under Technical Skills but omits 'Dayforce' and 'records management systems' from that listed set, even though Dayforce is separately used in the Work Experience bullet for the Department role. This is a minor coverage gap in the Technical Skills list rather than a fabricated claim.",
            "evidence": "EV6C37A04EB21C detail: 'Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems'.",
            "recommended_action": "If the plan intends full use of EV6C37A04EB21C, include Dayforce and records management systems in the Technical Skills list as per the selected evidence. If deliberately withheld to avoid duplication with Key Skills/Work Experience, this is acceptable and no change is required.",
            "location_kind": "section", "grounding_status": "verified",
        }
        plan = {
            "requirement_matches": [
                {"criteria_id": "CDB2979FE64", "match_type": "insufficient", "coverage": "weak", "evidence_ids": []},
                {"criteria_id": "C1F4EAD92BF", "match_type": "inferred", "coverage": "partial", "evidence_ids": ["EV_ADMIN"]},
                {"criteria_id": "C1C07BF6246", "match_type": "direct", "coverage": "strong", "evidence_ids": ["EV_TOOLS"]},
            ],
            "selected_evidence": [
                {"evidence_id": "EV_ADMIN", "supports_requirements": ["C1F4EAD92BF"]},
                {"evidence_id": "EV_TOOLS", "supports_requirements": ["C1C07BF6246"]},
            ],
        }
        review = {"status": "fail", "results": [{"status": "fail", "issues": [sap, warehouse, computer_literacy]}]}

        reconciled = ai.reconcile_resume_requirement_gaps(review, plan)

        issues = {item["requirement_id"]: item for item in reconciled["results"][0]["issues"]}
        for requirement_id in ("CDB2979FE64", "C1F4EAD92BF"):
            self.assertFalse(issues[requirement_id]["blocks_release"])
            self.assertEqual(issues[requirement_id]["recommended_action"], "Known evidence gap. Do not add unsupported content.")
        self.assertTrue(issues["C1C07BF6246"]["blocks_release"])
        self.assertEqual(reconciled["status"], "fail")

    def test_partial_cover_letter_requirement_gap_from_309_is_advisory_without_rewrite_request(self):
        finding = {
            "type": "requirement_omission", "severity": "major", "blocks_release": True,
            "description": "The Cover Letter Plan's third priority (skills and credentials from the job description, partial coverage) has no developed case: the letter never refers to the advertised warehouse-side skills tags (Warehouse, Data Entry, Stock Take, Physically Fit) or the desirable SAP/admin-and-warehouse background. The letter is limited to the two office-administration cases and the systems list, so the plan priority is only nominally touched.",
            "evidence": "SHARED JOB MODEL advertised_skill_tags: Warehouse, Data Entry, Stock Take, Physically Fit; role_summary: '3PL warehouse'; COVER LETTER PLAN priority C8175576FB9 'Skills and credentials from the job description' with match_type 'inferred', coverage 'partial', selected_evidence_ids EVA37A578823CE, EV1BFA570A50FD",
            "location": "document_wide",
            "recommended_action": "If the plan requires this priority to be covered, add a sentence using only the selected cases' own supported facts (for example data collation and record maintenance from EVA37A578823CE, project records and tracking tools from EV1BFA570A50FD) and identify the advertised warehouse/data-entry needs as employer requirements without claiming warehouse, stocktake or SAP experience. If no supported bridge exists, leave the priority uncovered rather than importing JD nouns.",
            "location_kind": "document_wide",
        }
        plan = {"priorities": [{
            "criteria_id": "C8175576FB9", "coverage": "partial", "match_type": "inferred",
            "selected_evidence_ids": ["EVA37A578823CE", "EV1BFA570A50FD"],
        }]}

        review = ai.reconcile_cover_letter_plan_findings(
            {"status": "fail", "results": [{"status": "fail", "issues": [finding]}]}, plan,
        )

        issue = review["results"][0]["issues"][0]
        self.assertFalse(issue["blocks_release"])
        self.assertEqual(issue["requirement_id"], "C8175576FB9")
        self.assertEqual(issue["recommended_action"], "Known evidence gap. Do not add unsupported content.")

    def test_selected_computer_literacy_evidence_omission_from_308_still_blocks(self):
        finding = {
            "type": "requirement_omission", "severity": "major", "blocks_release": True,
            "requirement_id": "C1C07BF6246",
            "description": "The advertised requirement for computer literacy (Excel, Outlook, Word) has selected supporting evidence in the SKILLS record (EV6C37A04EB21C: 'Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems'). The CV lists Excel, Word, Outlook and Teams under Technical Skills but omits 'Dayforce' and 'records management systems' from that listed set, even though Dayforce is separately used in the Work Experience bullet for the Department role. This is a minor coverage gap in the Technical Skills list rather than a fabricated claim.",
            "evidence": "EV6C37A04EB21C detail: 'Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems'.",
            "location": "Technical Skills",
            "recommended_action": "If the plan intends full use of EV6C37A04EB21C, include Dayforce and records management systems in the Technical Skills list as per the selected evidence. If deliberately withheld to avoid duplication with Key Skills/Work Experience, this is acceptable and no change is required.",
            "location_kind": "section", "grounding_status": "verified",
        }
        plan = {
            "requirement_matches": [{
                "criteria_id": "C1C07BF6246", "match_type": "direct", "coverage": "strong",
                "evidence_ids": ["EV6C37A04EB21C"],
            }],
            "selected_evidence": [{
                "evidence_id": "EV6C37A04EB21C", "supports_requirements": ["C1C07BF6246"],
            }],
        }

        review = ai.reconcile_resume_requirement_gaps(
            {"status": "fail", "results": [{"status": "fail", "issues": [finding]}]}, plan,
        )

        self.assertTrue(review["results"][0]["issues"][0]["blocks_release"])
        self.assertEqual(review["status"], "fail")

    def test_strong_cover_letter_requirement_with_selected_evidence_still_blocks(self):
        finding = {
            "type": "requirement_omission", "severity": "major", "blocks_release": True,
            "requirement_id": "C1C07BF6246",
            "description": "The advertised requirement for computer literacy (Excel, Outlook, Word) has selected supporting evidence in the SKILLS record EV6C37A04EB21C, but the document omits it.",
            "evidence": "EV6C37A04EB21C detail: 'Microsoft Excel (Advanced), Word, Outlook, Teams; Dayforce; records management systems'.",
            "location": "document_wide", "recommended_action": "Use the selected evidence.",
            "location_kind": "document_wide", "grounding_status": "verified",
        }
        plan = {"priorities": [{
            "criteria_id": "C1C07BF6246", "coverage": "strong", "match_type": "direct",
            "selected_evidence_ids": ["EV6C37A04EB21C"],
        }]}

        review = ai.reconcile_cover_letter_plan_findings(
            {"status": "fail", "results": [{"status": "fail", "issues": [finding]}]}, plan,
        )

        self.assertTrue(review["results"][0]["issues"][0]["blocks_release"])
        self.assertEqual(review["status"], "fail")

    def test_ai_and_deterministic_summary_attribution_findings_are_deduplicated(self):
        sentence = "Earlier roles at Avaintec and CCCC involved coordinating meetings and maintaining project records."
        content = f"## Professional Summary\n{sentence}\n## Key Skills\n- Records\n## Work Experience\nExperience"
        plan = {
            "selected_evidence": [{"evidence_id": "A"}, {"evidence_id": "C"}],
            "roles": [{"employer_marker": "Avaintec", "source_section": "Avaintec"}, {"employer_marker": "CCCC", "source_section": "CCCC"}],
            "source_groups": [
                {"source_section": "Avaintec", "evidence_ids": ["A"], "source_detail": "Coordinated meetings."},
                {"source_section": "CCCC", "evidence_ids": ["C"], "source_detail": "Maintained project records."},
            ],
        }
        ai_finding = {"type": "unsupported_inference", "description": "Actions are ambiguously attributed.", "location": sentence}

        with patch.object(ai, "_selection_provider_response", return_value=json.dumps({"status": "fail", "issues": [ai_finding]})):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        findings = [issue for result in review["results"] for issue in result["issues"] if issue["type"] == "unsupported_inference" and issue["location"] == sentence]
        self.assertEqual(len(findings), 1)

    def test_findings_without_a_specific_location_are_not_deduplicated(self):
        review = {"status": "fail", "results": [{"status": "fail", "issues": [
            {"type": "unsupported_inference", "description": "First issue", "location": "", "blocks_release": True},
            {"type": "unsupported_inference", "description": "Second issue", "location": "", "blocks_release": True},
        ]}]}

        ai.deduplicate_review_findings(review)

        self.assertEqual(len(review["results"][0]["issues"]), 2)

    def test_deterministic_role_pass_discards_legacy_omission_format(self):
        content, plan = self._correct_two_role_resume()
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "requirement_omission",
            "description": "The Avaintec role was left out of the Work Experience section.",
            "recommended_action": "Add the Avaintec role and its selected evidence bullets.",
        }]})

        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        self.assertEqual(review["status"], "pass")

    def test_deterministic_role_pass_discards_reworded_legacy_order_format(self):
        content, plan = self._correct_two_role_resume()
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "evidence_mismatch",
            "description": "The Avaintec position is misplaced in the employment chronology.",
        }]})

        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        self.assertEqual(review["status"], "pass")

    def test_deterministic_role_failure_overrides_ai_pass_with_missing_header(self):
        content, plan = self._correct_two_role_resume()
        content = content.split("### Executive Assistant", 1)[0]

        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        findings = [issue for result in review["results"] for issue in result["issues"]]
        self.assertEqual(review["status"], "fail")
        self.assertIn("missing_role_header", {issue["type"] for issue in findings})

    def test_product_resume_word_ceiling_warns_without_blocking_ai_pass(self):
        content = " ".join(["supported"] * 751)
        plan = {"maximum_words": 750, "selected_evidence": [{"evidence_id": "EV1"}], "roles": []}

        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        findings = [issue for result in review["results"] for issue in result["issues"]]
        self.assertEqual(review["status"], "pass")
        self.assertTrue(any("exceeds" in issue["description"] for issue in findings))
        self.assertTrue(all(not issue["blocks_release"] for issue in findings))

    def test_thin_evidence_repetition_is_advisory_without_auto_repair(self):
        content = """## Professional Summary
Processed supplier orders through a CRM system.
## Technical Skills
- CRM supplier order processing
## Work Experience
### E-commerce Operations | Core Color
- Processed supplier orders through a CRM system.
"""
        plan = {"selected_evidence": [{"evidence_id": "THIN", "evidence_thin": True}], "roles": [],
                "source_groups": [{"source_section": "Core Color", "evidence_ids": ["THIN"],
                                   "source_detail": "Processed supplier orders through a CRM system."}]}

        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        errors = ai.classify_resume_review_errors(review)
        self.assertIn("thin_evidence_repeated", {
            issue["type"] for result in review["results"] for issue in result["issues"]
        })
        self.assertEqual(errors, [])
        self.assertEqual(review["status"], "pass")
        with patch.object(ai, "_selection_provider_response") as provider:
            fixed = ai.auto_fix_tailored_resume(content, errors, "[]", resume_plan_json=json.dumps(plan))
        provider.assert_not_called()
        self.assertEqual(fixed, content)

    def test_role_named_fabricated_responsibility_is_not_discarded(self):
        content, plan = self._correct_two_role_resume()
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "evidence_mismatch",
            "description": "The Avaintec role claims responsibility for payroll that its source does not support.",
        }]})

        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_tailored_resume("[]", "{}", json.dumps(plan), content)

        findings = [issue for result in review["results"] for issue in result["issues"]]
        self.assertEqual(review["status"], "fail")
        self.assertEqual([issue["type"] for issue in findings], ["evidence_mismatch"])

    @staticmethod
    def _correct_two_role_resume():
        return """## Work Experience
### Project Administration Officer | CCCC Kenya
January 2016 - August 2019
- Coordinated project records.

### Executive Assistant | Avaintec
November 2017 - January 2019
- Prepared meeting documents.
""", {"selected_evidence": [{"evidence_id": "CURRENT"}], "roles": [
            {"employer_marker": "CCCC Kenya", "role_marker": "Project Administration Officer", "include_role_header": True},
            {"employer_marker": "Avaintec", "role_marker": "Executive Assistant", "include_role_header": True},
        ]}

    def test_resume_may_omit_confirmed_availability(self):
        content, plan = self._correct_two_role_resume()
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "requirement_omission",
            "description": "The CV does not include the confirmed availability wording Available immediately.",
            "recommended_action": "Add the confirmed availability statement.",
        }]})
        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_tailored_resume(
                "[]", "{}", json.dumps(plan), content,
                "Confirmed availability wording: Available immediately",
            )
        self.assertEqual(review["status"], "pass")

    def test_cover_letter_may_omit_confirmed_availability(self):
        reviewer_output = json.dumps({"status": "fail", "issues": [{
            "type": "requirement_omission",
            "description": "The letter fails to state the confirmed availability wording Available immediately.",
        }]})
        plan = '{"priorities":[{"criteria_id":"C1"}],"selected_evidence":[]}'
        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            review = ai.review_cover_letter(
                "[]", "{}", plan, "Confirmed availability wording: Available immediately", "Grounded letter."
            )
        self.assertEqual(review["status"], "pass")

    def test_conflicting_availability_still_fails_deterministically(self):
        content, plan = self._correct_two_role_resume()
        content += "\nI am available following one month's notice."
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_tailored_resume(
                "[]", "{}", json.dumps(plan), content,
                "Confirmed availability wording: Available immediately",
            )
        issues = [issue for result in review["results"] for issue in result["issues"]]
        self.assertIn("availability_conflict", {issue["type"] for issue in issues})
        self.assertEqual(review["status"], "fail")

    def test_unconfirmed_start_date_still_fails_deterministically(self):
        plan = '{"priorities":[{"criteria_id":"C1"}],"selected_evidence":[]}'
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_cover_letter(
                "[]", "{}", plan, "Confirmed availability wording: Do not state availability",
                "I can start on 7 September 2026.",
            )
        issues = [issue for result in review["results"] for issue in result["issues"]]
        self.assertIn("unsupported_availability_claim", {issue["type"] for issue in issues})
        self.assertEqual(review["status"], "fail")

    def test_job_roster_availability_finding_is_not_filtered(self):
        review = {"status": "fail", "results": [{"status": "fail", "issues": [{
            "type": "requirement_omission", "blocks_release": True,
            "description": "The CV does not address the JD requirement for availability across rotating weekend shifts.",
        }]}]}
        ai.reconcile_availability_findings(review, "Available immediately")
        self.assertEqual(review["status"], "fail")
        self.assertEqual(len(review["results"][0]["issues"]), 1)

    def test_reworded_unknown_availability_omission_is_filtered(self):
        review = {"status": "fail", "results": [{"status": "fail", "issues": [{
            "type": "unknown_reviewer_issue", "blocks_release": True,
            "description": "Applicant availability is absent.",
            "evidence": "Confirmed availability: Available immediately",
            "recommended_action": "Include the availability statement in the CV.",
        }]}]}
        ai.reconcile_availability_findings(review, "Available immediately")
        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_availability_reconciliation_preserves_other_hard_checks(self):
        issue_types = {"canonical_name_conflict", "aggregate_claim_unverified", "role_order_mismatch"}
        review = {"status": "fail", "results": [{"status": "fail", "issues": [
            {"type": issue_type, "blocks_release": True, "description": "Hard check failed."}
            for issue_type in issue_types
        ]}]}
        ai.reconcile_availability_findings(review, "Available immediately")
        self.assertEqual(review["status"], "fail")
        self.assertEqual({issue["type"] for issue in review["results"][0]["issues"]}, issue_types)

    def test_null_bullet_limit_rejects_word_count_compression_heuristic(self):
        review = {"status": "fail", "results": [{"status": "fail", "issues": [{
            "type": "evidence_mismatch", "blocks_release": True,
            "description": "The Kenya role uses 60 words across 3 sentences and 4 lines, reproducing essentially the entire source rather than condensing it.",
            "location": "China Communications Construction Company - Kenya Branch",
        }]}]}
        plan = {"roles": [{
            "employer_marker": "China Communications Construction Company - Kenya Branch",
            "curation_action": "include_concisely", "max_bullets": None,
        }]}

        ai.reconcile_resume_compression_findings(review, plan)

        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["results"][0]["issues"], [])

    def test_real_duplicate_content_finding_is_not_filtered(self):
        review = {"status": "fail", "results": [{"status": "fail", "issues": [{
            "type": "evidence_mismatch", "blocks_release": True,
            "description": "The same supplier-coordination fact is duplicated in two bullets in the Kenya role.",
            "location": "Kenya role",
        }]}]}
        plan = {"roles": [{"source_section": "Kenya role", "curation_action": "include_concisely", "max_bullets": None}]}

        ai.reconcile_resume_compression_findings(review, plan)

        self.assertEqual(review["status"], "fail")
        self.assertEqual(len(review["results"][0]["issues"]), 1)

    def test_non_null_bullet_limit_finding_is_not_filtered(self):
        review = {"status": "fail", "results": [{"status": "fail", "issues": [{
            "type": "evidence_mismatch", "blocks_release": True,
            "description": "The role has 4 lines although max_bullets is 2.",
            "location": "Kenya role",
        }]}]}
        plan = {"roles": [{"source_section": "Kenya role", "curation_action": "include_concisely", "max_bullets": 2}]}

        ai.reconcile_resume_compression_findings(review, plan)

        self.assertEqual(review["status"], "fail")

    def test_compression_filter_preserves_fabrication_and_wrong_attribution(self):
        for description in (
            "The Kenya role fabricates contract-management duties while using 4 lines.",
            "The Kenya role attributes an Avaintec responsibility to the wrong employer and uses 60 words.",
        ):
            review = {"status": "fail", "results": [{"status": "fail", "issues": [{
                "type": "evidence_mismatch", "blocks_release": True,
                "description": description, "location": "Kenya role",
            }]}]}
            plan = {"roles": [{"source_section": "Kenya role", "curation_action": "include_concisely", "max_bullets": None}]}

            ai.reconcile_resume_compression_findings(review, plan)

            self.assertEqual(review["status"], "fail", description)

    def test_resume_generation_prompt_contains_strict_ckb_constraint(self):
        plan = '{"selected_evidence":[{"evidence_id":"EV001","source_text":"Prepared reports."}]}'
        with patch.object(ai, "_openai_draft", return_value='CV\n<!-- GENERATION_META {"used_experiences":["EV001"],"closing_styles":[]} -->') as provider:
            ai.generate_draft("Resume", "JD", "tailored_resume", resume_plan_json=plan)

        prompt = provider.call_args.args[0]
        self.assertIn("CRITICAL CONSTRAINT", prompt)
        self.assertIn("never name tools that do not literally appear", prompt)
        self.assertIn("never infer policies, procedures, government requirements", prompt)
        self.assertIn("if it says 'permanent resident' without a country", prompt)
        self.assertIn("specific supported scope", prompt)
        self.assertIn("Do not call an experience recent", prompt)
        self.assertIn("one section only", prompt)
        self.assertIn("Its first sentence must contain summary_contract.target_role", prompt)
        self.assertIn("summary_contract.work_environment is optional", prompt)
        self.assertNotIn("Do not open the summary with generic", prompt)
        self.assertIn("JD may select or prioritise evidence", prompt)
        self.assertIn("explain relevance using only the selected CKB's own action, object, tool, context or scope", prompt)
        self.assertIn("If the explanation needs a JD-only noun, duty, causal link or role requirement", prompt)
        self.assertIn("A summary or closing synthesis must not introduce a broader capability", prompt)
        self.assertIn("Do not take the union of different roles' actions", prompt)
        self.assertIn("supported by every cited source", prompt)
        self.assertIn("Use exactly the 1–3 evidence anchors supplied by summary_contract", prompt)
        self.assertNotIn("A null max_bullets means no mechanical ceiling", prompt)
        self.assertIn("do not give each selected role its own summary sentence", prompt)
        self.assertIn("Key Skills as short capability labels", prompt)
        self.assertIn("Do not copy complete source actions, quantities or sentences into Key Skills", prompt)
        self.assertIn("plan.target_words and plan.maximum_words", prompt)
        self.assertIn("Do not name a setting in the Summary unless selected evidence explicitly supports it", prompt)
        self.assertIn("evidence_thin", prompt)
        self.assertIn("at most one CV section", prompt)
        self.assertIn("explicitly label the relationship as transferable", prompt)

    def test_cover_letter_reviewer_checks_grounding_intent_and_priorities(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared monthly reports."}]'
        job_model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        plan = '{"priorities":[{"criteria_id":"C1"}],"selected_evidence":[{"evidence_id":"EV001"}]}'
        reviewer_output = '{"status":"fail","issues":[{"type":"unsupported_motivation","description":"The motivation was not declared."}],"recommendation":"Remove the claim."}'
        with patch.object(ai, "_openai_draft", return_value=reviewer_output) as provider:
            result = ai.review_cover_letter(ckb, job_model, plan, "Motivation: Not provided", "Cover letter text")

        prompt = provider.call_args.args[0]
        self.assertIn("intent may support motivation", prompt)
        self.assertIn("requirement_omission", prompt)
        self.assertIn("fabricated_entity", prompt)
        self.assertIn("only against COVER LETTER PLAN priorities", prompt)
        self.assertIn("not a second Selection Criteria response", prompt)
        self.assertIn("short organisation field is not an exclusive canonical name", prompt)
        self.assertIn("used only to identify or honestly acknowledge an evidence gap", prompt)
        self.assertIn("The letter may omit availability entirely", prompt)
        self.assertIn("JD-only responsibility as the applicant's experience", prompt)
        self.assertIn("unsupported causal or motivational explanation", prompt)
        self.assertIn("ask whether an applicant fact responds to the requirement", prompt)
        self.assertIn("never require the letter to repeat the advertisement wording", prompt)
        self.assertIn("evidence_id and narrative_slot", prompt)
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["results"][0]["issues"][0]["severity"], "major")

    def test_cover_letter_contract_overrides_false_pass_and_repair_rechecks(self):
        ckb = json.dumps([
            {"evidence_id": "EA", "source_section": "Work Experience > Avaintec > Executive Assistant",
             "source_text": "Prepared executive agendas.", "time_period": {"start": "Nov 2017", "end": "Jan 2019"}},
            {"evidence_id": "FIN", "source_section": "Work Experience > Department of Communities > Finance Administration Officer",
             "source_text": "SECRET_UNSELECTED_DUTY", "time_period": {"start": "Feb 2026", "end": "Aug 2026"}},
        ])
        plan = json.dumps({"priorities": [{"criteria_id": "C1"}], "selected_evidence": [{"evidence_id": "EA"}]})
        bad = "At Department of Communities, I support financial operations."
        good = "At Avaintec, I prepared executive agendas."
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}') as provider:
            review = ai.review_cover_letter(ckb, "{}", plan, None, bad)
        self.assertEqual(review["status"], "fail")
        self.assertEqual({i["type"] for i in review["results"][0]["issues"]}, {"contradiction", "unmatched_evidence_used"})
        self.assertTrue(all(i["blocks_release"] for i in review["results"][0]["issues"]))
        self.assertNotIn("SECRET_UNSELECTED_DUTY", provider.call_args.args[0])
        with patch.object(ai, "_selection_provider_response", side_effect=[
            '{"status":"pass","issues":[]}', good, '{"status":"pass","issues":[]}',
        ]):
            content, review = ai.repair_cover_letter(bad, ckb, "{}", plan, None)
        self.assertEqual(content, good)
        self.assertEqual(review["status"], "pass")
        self.assertEqual(review["telemetry"]["repair_rounds"], 1)
        selected_finance = json.dumps({"priorities": [{"criteria_id": "C1"}], "selected_evidence": [{"evidence_id": "FIN"}]})
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_cover_letter(ckb, "{}", selected_finance, None, bad)
        self.assertEqual({i["type"] for i in review["results"][0]["issues"]}, {"opening_contains_role_detail", "contradiction"})
        open_ckb = json.loads(ckb)
        open_ckb[1]["time_period"]["end"] = "Present"
        with patch.object(ai, "_selection_provider_response", return_value='{"status":"pass","issues":[]}'):
            review = ai.review_cover_letter(json.dumps(open_ckb), "{}", selected_finance, None, bad)
        self.assertEqual(review["status"], "pass")

    def test_cover_letter_repair_removes_unsupported_claim_and_rechecks(self):
        failed = {"status":"fail","results":[{"issues":[{"type":"unsupported_claim","severity":"critical","description":"Over a decade is unsupported.","location":"over a decade"}]}],"telemetry":{}}
        passed = {"status":"pass","results":[{"issues":[]}],"telemetry":{}}
        with patch.object(ai, "review_cover_letter", side_effect=[failed, passed]), patch.object(
            ai, "_selection_provider_response", return_value="I have administrative experience."
        ) as provider:
            content, review = ai.repair_cover_letter("I have over a decade of experience.", "[]", "{}", "{}", "Residency: permanent resident")
        self.assertEqual(content, "I have administrative experience.")
        self.assertEqual(review["generation_status"], "clean")
        self.assertIn("must not become more specific", provider.call_args.args[0])
        self.assertIn("fabricated_entity", provider.call_args.args[0])
        self.assertIn("motivation is absent or \"Not provided\"", provider.call_args.args[0])
        self.assertIn("Do not expand the letter to answer non-priority criteria", provider.call_args.args[0])
        self.assertIn("Remove duplicate Cover Letter headings", provider.call_args.args[0])
        self.assertIn("Do not end evidence paragraphs with stock relevance-signposting sentences", provider.call_args.args[0])
        self.assertIn("must not name or recap any role, employer, project or capability", provider.call_args.args[0])

    def test_cover_letter_repair_receives_only_selected_evidence(self):
        review = {"status":"fail","results":[{"issues":[{"type":"unsupported_inference","severity":"major","description":"Managed is too strong.","location":"managed reports"}]}]}
        ckb = '[{"evidence_id":"KEEP","source_text":"Supported monthly reporting."},{"evidence_id":"UNUSED","source_text":"Led procurement operations."}]'
        plan = '{"selected_evidence":[{"evidence_id":"KEEP"}],"priorities":[{"criteria_id":"C1"}]}'
        with patch.object(ai, "_selection_provider_response", return_value="I supported monthly reporting.") as provider:
            fixed = ai.auto_fix_cover_letter("I managed reports.", review, ckb, "{}", plan, None)

        prompt = provider.call_args.args[0]
        self.assertEqual(fixed, "I supported monthly reporting.")
        self.assertIn("Supported monthly reporting", prompt)
        self.assertNotIn("Led procurement operations", prompt)
        self.assertIn("Do not import another story", prompt)
        self.assertIn("every direct strong Cover Letter Plan priority", prompt)
        self.assertIn("one separate employer-side sentence", prompt)

    def test_batch_reviewer_checks_all_responses_in_one_call_without_rewriting(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared monthly reports."}]'
        plan = '{"items":[{"criteria_id":"C1","criteria_text":"Reporting"},{"criteria_id":"C2","criteria_text":"Procurement"}]}'
        bundle = {"responses": [
            {"criteria_id": "C1", "evidence_used": ["EV001"], "final_response": "I prepared reports."},
            {"criteria_id": "C2", "evidence_used": [], "final_response": "I have no direct procurement example."},
        ]}
        reviewer_output = '{"results":[{"criteria_id":"C1","status":"pass","issues":[]},{"criteria_id":"C2","status":"fail","issues":[{"type":"unsupported_claim","description":"The claim needs evidence."}],"recommendation":"Review manually."}]}'
        with patch.object(ai, "_openai_draft", return_value=reviewer_output) as call:
            result = ai.review_selection_criteria_batch(ckb, plan, bundle)

        self.assertEqual(call.call_count, 1)
        self.assertIn("Do not rewrite", call.call_args.args[0])
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["results"][1]["issues"][0]["type"], "unsupported_claim")

    def test_selection_quote_is_checked_only_against_its_own_response(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared monthly reports."}]'
        plan = '{"items":[{"criteria_id":"C1","criteria_text":"Reporting"},{"criteria_id":"C2","criteria_text":"Procurement"}]}'
        bundle = {"responses": [
            {"criteria_id": "C1", "final_response": "I prepared reports."},
            {"criteria_id": "C2", "final_response": "I led the project."},
        ]}
        reviewer_output = json.dumps({"results": [
            {"criteria_id": "C1", "status": "fail", "issues": [{
                "type": "unsupported_claim", "description": "The response states 'I led the project'.",
                "location": "I led the project", "location_kind": "exact_quote",
            }]},
            {"criteria_id": "C2", "status": "pass", "issues": []},
        ]})

        with patch.object(ai, "_selection_provider_response", return_value=reviewer_output):
            result = ai.review_selection_criteria_batch(ckb, plan, bundle)

        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["results"][0]["issues"][0]["grounding_status"], "unverified")
        self.assertFalse(result["results"][0]["issues"][0]["blocks_release"])

    def test_selection_repair_removes_unsupported_outcome_and_rechecks(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared monthly reports."}]'
        plan = '{"items":[{"criteria_id":"C1","criteria_text":"Reporting","allocated_word_limit":100,"matched_evidence":["EV001"]}]}'
        bundle = {"content": "old", "responses": [{"criteria_id":"C1","evidence_used":["EV001"],"star":{"situation":"S","task":"T","action":"Prepared reports","result":"Earned trust"},"final_response":"I prepared reports and earned trust.","word_count":8}]}
        failed = {"status":"fail","results":[{"criteria_id":"C1","status":"fail","issues":[{"type":"unsupported_claim","description":"Trust is unsupported."}]}],"telemetry":{}}
        passed = {"status":"pass","results":[{"criteria_id":"C1","status":"pass","issues":[]}],"telemetry":{}}
        fixed = '{"criteria_id":"C1","evidence_used":["EV001"],"star":{"situation":"S","task":"T","action":"Prepared monthly reports","result":""},"final_response":"I prepared monthly reports."}'
        with patch.object(ai, "review_selection_criteria_batch", side_effect=[failed, passed]), patch.object(
            ai, "_selection_provider_response", return_value=fixed
        ) as provider:
            repaired, review = ai.repair_selection_criteria_bundle(ckb, plan, bundle)
        self.assertEqual(review["generation_status"], "clean")
        self.assertEqual(review["telemetry"]["repair_rounds"], 1)
        self.assertNotIn("trust", repaired["content"].lower())
        self.assertIn("GOVERNMENT_WRITING_RULES_v1.2", provider.call_args.args[0])
        self.assertIn("assisted/supported/contributed/liaised", provider.call_args.args[0])
        self.assertIn("does not support \"discretion\"", provider.call_args.args[0])

    def test_generates_and_validates_each_selection_criterion_separately(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared monthly reports."},{"evidence_id":"EV002","source_text":"Completed a business degree."}]'
        plan = '{"items":[{"criteria_id":"C1","criteria_text":"Reporting","allocated_word_limit":100,"matched_evidence":["EV001"],"match_type":"direct","coverage":"strong","evidence_status":"strong"},{"criteria_id":"C2","criteria_text":"Qualification","allocated_word_limit":100,"matched_evidence":["EV002"],"match_type":"direct","coverage":"strong","evidence_status":"strong"}]}'
        outputs = [
            '{"criteria_id":"C1","evidence_used":["EV001"],"star":{"situation":"Monthly cycle","task":"Prepare reports","action":"Compiled records","result":"Reports submitted"},"final_response":"I prepared accurate monthly reports from verified project records.","word_count":999}',
            '{"criteria_id":"C2","evidence_used":["EV002"],"star":{"situation":"Study","task":"Complete degree","action":"Completed coursework","result":"Degree awarded"},"final_response":"I completed a Bachelor of Business qualification.","word_count":999}',
        ]
        with patch.object(ai, "_openai_draft", side_effect=outputs) as call:
            result = ai.generate_selection_criteria_bundle(ckb, plan)

        self.assertEqual(call.call_count, 2)
        self.assertEqual(len(result["responses"]), 2)
        self.assertEqual(result["used_experiences"], ["EV001", "EV002"])
        self.assertIn("## Reporting", result["content"])
        self.assertNotEqual(result["responses"][0]["word_count"], 999)
        self.assertTrue(result["responses"][0]["validation"]["valid"])

    def test_retries_only_the_criterion_that_fails_hard_validation(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."},{"evidence_id":"EV002","source_text":"Completed degree."}]'
        plan = '{"items":[{"criteria_id":"C1","criteria_text":"Reporting","allocated_word_limit":100,"matched_evidence":["EV001"]},{"criteria_id":"C2","criteria_text":"Qualification","allocated_word_limit":100,"matched_evidence":["EV002"]}]}'
        invalid = '{"criteria_id":"C1","evidence_used":["FAKE"],"star":{"situation":"S","task":"T","action":"A","result":"R"},"final_response":"Reporting example."}'
        valid_c1 = '{"criteria_id":"C1","evidence_used":["EV001"],"star":{"situation":"S","task":"T","action":"A","result":"R"},"final_response":"I prepared reports."}'
        valid_c2 = '{"criteria_id":"C2","evidence_used":["EV002"],"star":{"situation":"S","task":"T","action":"A","result":"R"},"final_response":"I completed the degree."}'
        with patch.object(ai, "_openai_draft", side_effect=[invalid, valid_c1, valid_c2]) as call:
            result = ai.generate_selection_criteria_bundle(ckb, plan)

        self.assertEqual(call.call_count, 3)
        self.assertEqual(len(result["responses"]), 2)
        self.assertEqual(result["responses"][0]["evidence_used"], ["EV001"])
        self.assertEqual(result["telemetry"]["generator_retries"], 1)

    def test_matcher_judges_every_evidence_for_each_criterion(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."},{"evidence_id":"EV002","source_text":"Completed a business degree."}]'
        job_model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"},{"criteria_id":"C2","criteria_text":"Procurement"}]}'
        responses = [
            '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]},{"evidence_id":"EV002","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]}]}',
            '{"criteria_id":"C2","evidence_verdicts":[{"evidence_id":"EV001","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]},{"evidence_id":"EV002","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]}]}',
        ]
        with patch.object(ai, "_openai_draft", side_effect=responses) as call:
            result = ai.match_evidence_batch(ckb, job_model, contract="full")

        self.assertEqual(call.call_count, 2)
        self.assertTrue(all(evidence_id in call.call_args_list[0].args[0] for evidence_id in ("EV001", "EV002")))
        self.assertEqual(result["matches"][0]["matched_evidence"], ["EV001"])
        self.assertEqual(result["matches"][1]["match_type"], "insufficient")
        self.assertEqual([item["attempts"] for item in result["criterion_statuses"]], [1, 1])

    def test_matcher_retries_only_incomplete_criterion(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."},{"evidence_id":"EV002","source_text":"Maintained records."}]'
        job_model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"},{"criteria_id":"C2","criteria_text":"Records"}]}'
        responses = [
            '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]}]}',
            '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]},{"evidence_id":"EV002","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]}]}',
            '{"criteria_id":"C2","evidence_verdicts":[{"evidence_id":"EV001","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]},{"evidence_id":"EV002","verdict":"direct","support_quote":"Maintained records.","matched_requirement_terms":["Records"]}]}',
        ]
        with patch.object(ai, "_openai_draft", side_effect=responses) as call:
            result = ai.match_evidence_batch(ckb, job_model, contract="full")

        self.assertEqual(call.call_count, 3)
        self.assertEqual([item["attempts"] for item in result["criterion_statuses"]], [2, 1])

    def test_matcher_blocks_after_three_incomplete_attempts(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."},{"evidence_id":"EV002","source_text":"Maintained records."}]'
        job_model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        incomplete = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]}]}'

        with patch.object(ai, "_openai_draft", return_value=incomplete) as call, self.assertRaises(ai.EvidenceMatchCompletenessError) as raised:
            ai.match_evidence_batch(ckb, job_model, contract="full")

        self.assertEqual(call.call_count, 3)
        self.assertEqual(raised.exception.criteria_id, "C1")
        self.assertEqual(raised.exception.status, "needs_manual_review")
        self.assertEqual(raised.exception.attempts, 3)

    def test_matcher_skips_placeholder_criterion_without_provider_call(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        job_model = '{"criteria":[{"criteria_id":"PLACEHOLDER","criteria_text":"Skills and credentials from the job description"}]}'

        with patch.object(ai, "_openai_draft") as call:
            result = ai.match_evidence_batch(ckb, job_model)

        call.assert_not_called()
        self.assertEqual(result["matches"][0]["matched_evidence"], [])
        self.assertEqual(result["criterion_statuses"], [{"criteria_id": "PLACEHOLDER", "status": "skipped_placeholder", "attempts": 0}])

    def test_compact_matcher_fills_insufficient_and_matches_full_contract(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."},{"evidence_id":"EV002","source_text":"Completed a degree."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        compact = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]}]}'
        full = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]},{"evidence_id":"EV002","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]}]}'
        with patch.object(ai, "_openai_draft", return_value=compact):
            compact_result = ai.match_evidence_batch(ckb, model, contract="compact")
        with patch.object(ai, "_openai_draft", return_value=full):
            full_result = ai.match_evidence_batch(ckb, model, contract="full")

        for key in ("matches", "advertised_skill_tags", "unused_evidence"):
            self.assertEqual(compact_result[key], full_result[key])

    def test_compact_prompt_has_stable_cache_first_order(self):
        ckb = '[{"source_text":"Prepared reports.","evidence_id":"EV001"}]'
        model = '{"criteria":[{"criteria_text":"Reporting","criteria_id":"C1"}]}'
        with patch.object(
            ai, "_openai_draft",
            return_value='{"criteria_id":"C1","evidence_verdicts":[]}',
        ) as provider:
            ai.match_evidence_batch(ckb, model, contract="compact")

        prompt = provider.call_args.args[0]
        self.assertLess(prompt.index("CAREER KNOWLEDGE BASE:"), prompt.index("CRITERION:"))
        self.assertLess(prompt.index("CRITERION:"), prompt.index("Return JSON only:"))
        self.assertIn(
            '[{"evidence_id":"EV001","source_text":"Prepared reports."}]', prompt,
        )

    def test_full_prompt_and_validation_keep_legacy_contract(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."},{"evidence_id":"EV002","source_text":"Other fact."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        response = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":["Reporting"]},{"evidence_id":"EV002","verdict":"insufficient"}]}'
        with patch.object(ai, "_openai_draft", return_value=response) as provider:
            result = ai.match_evidence_batch(ckb, model, contract="full")

        prompt = provider.call_args.args[0]
        self.assertIn("verdict insufficient: it does not support the criterion", prompt)
        self.assertIn("same order", prompt)
        self.assertIn('"verdict":"direct|partial|insufficient"', prompt)
        self.assertIn('"support_quote":"exact source substring or empty"', prompt)
        self.assertEqual(result["matches"][0]["matched_evidence"], ["EV001"])

    def test_default_contract_is_full_with_six_thousand_output_tokens(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        response = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"insufficient"}]}'
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai.settings, "evidence_match_contract", "full", create=True,
        ), patch.object(ai, "_deepseek_draft", return_value=response) as provider:
            result = ai.match_evidence_batch(ckb, model)

        self.assertEqual(provider.call_args.kwargs["max_tokens"], 6000)
        self.assertEqual(result["contract_version"], "full-v1")

    def test_empty_job_model_still_records_default_contract_metadata(self):
        result = ai.match_evidence_batch('[]', '{"criteria":[]}')

        self.assertEqual(result["prompt_version"], "compact-v2")
        self.assertEqual(result["contract_version"], "full-v1")

    def test_setting_can_select_compact_contract_with_four_thousand_tokens(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        response = '{"criteria_id":"C1","evidence_verdicts":[]}'
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai.settings, "evidence_match_contract", "compact", create=True,
        ), patch.object(ai, "_deepseek_draft", return_value=response) as provider:
            result = ai.match_evidence_batch(ckb, model)

        self.assertEqual(provider.call_args.kwargs, {})
        self.assertEqual(result["contract_version"], "compact-v1")

    def test_full_output_budget_threshold_uses_six_thousand_tokens(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        response = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"insufficient"}]}'

        def provider(*args, **kwargs):
            ai._provider_response_telemetry.set({"completion_tokens": 3700})
            return response

        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai.settings, "evidence_match_contract", "full", create=True,
        ), patch.object(ai, "_deepseek_draft", side_effect=provider):
            ai.match_evidence_batch(ckb, model)

        telemetry = ai.evidence_match_run_telemetry()
        self.assertTrue(telemetry["output_budget_warning"])
        self.assertFalse(telemetry["near_output_limit"])

    def test_full_length_response_shards_with_full_contract_and_six_thousand_tokens(self):
        ckb_items = [
            {"evidence_id": f"EV{index:03d}", "source_text": f"Synthetic evidence {index}."}
            for index in range(31)
        ]
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'

        def provider(prompt, **kwargs):
            calls.append(kwargs.get("max_tokens", 4000))
            if len(calls) == 1:
                ai._provider_response_telemetry.set({"finish_reason": "length", "completion_tokens": 6000})
                return "not-json"
            ids = re.findall(r'"evidence_id":"(EV\d+)"', prompt)
            return json.dumps({"criteria_id": "C1", "evidence_verdicts": [
                {"evidence_id": evidence_id, "verdict": "insufficient"} for evidence_id in ids
            ]})

        calls = []
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai.settings, "evidence_match_contract", "full", create=True,
        ), patch.object(ai, "_deepseek_draft", side_effect=provider):
            result = ai.match_evidence_batch(json.dumps(ckb_items), model)

        self.assertEqual(calls, [6000, 6000, 6000])
        self.assertEqual(result["contract_version"], "full-v1")

    def test_full_contract_shards_after_two_invalid_formats(self):
        ckb_items = [
            {"evidence_id": f"EV{index:03d}", "source_text": f"Synthetic evidence {index}."}
            for index in range(31)
        ]
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'

        def provider(prompt, **kwargs):
            calls.append(kwargs.get("max_tokens", 4000))
            if len(calls) <= 2:
                return '{"criteria_id":"wrong","evidence_verdicts":[]}'
            ids = re.findall(r'"evidence_id":"(EV\d+)"', prompt)
            return json.dumps({"criteria_id": "C1", "evidence_verdicts": [
                {"evidence_id": evidence_id, "verdict": "insufficient"} for evidence_id in ids
            ]})

        calls = []
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai.settings, "evidence_match_contract", "full",
        ), patch.object(ai, "_deepseek_draft", side_effect=provider):
            result = ai.match_evidence_batch(json.dumps(ckb_items), model)

        self.assertEqual(calls, [6000, 6000, 6000, 6000])
        self.assertEqual(result["contract_version"], "full-v1")

    def test_compact_prompt_omits_legacy_insufficient_instructions(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        with patch.object(ai, "_openai_draft", return_value='{"criteria_id":"C1","evidence_verdicts":[]}') as provider:
            ai.match_evidence_batch(ckb, model, contract="compact")

        prompt = provider.call_args.args[0]
        self.assertNotIn("verdict insufficient", prompt)
        self.assertNotIn("same order", prompt)

    def test_compact_support_quote_still_requires_source_substring(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        response = '{"criteria_id":"C1","evidence_verdicts":[{"evidence_id":"EV001","verdict":"direct","support_quote":"Invented quote.","matched_requirement_terms":["Reporting"]}]}'
        with patch.object(ai, "_openai_draft", return_value=response):
            result = ai.match_evidence_batch(ckb, model, contract="compact")

        self.assertEqual(result["matches"][0]["matched_evidence"], [])

    def test_compact_matcher_rejects_unknown_duplicate_invalid_and_missing_fields(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        invalid_verdicts = (
            [{"evidence_id":"UNKNOWN","verdict":"direct","support_quote":"x","matched_requirement_terms":[]}],
            [{"evidence_id":"EV001","verdict":"direct","support_quote":"Prepared reports.","matched_requirement_terms":[]}, {"evidence_id":"EV001","verdict":"partial","support_quote":"Prepared reports.","matched_requirement_terms":[]}],
            [{"evidence_id":"EV001","verdict":"insufficient","support_quote":"","matched_requirement_terms":[]}],
            [{"evidence_id":"EV001","verdict":"direct","matched_requirement_terms":[]}],
        )
        for verdicts in invalid_verdicts:
            response = json.dumps({"criteria_id":"C1","evidence_verdicts":verdicts})
            with self.subTest(verdicts=verdicts), patch.object(ai, "_openai_draft", return_value=response), self.assertRaises(ai.EvidenceMatchCompletenessError):
                ai.match_evidence_batch(ckb, model, contract="compact")

    def test_zero_relevant_evidence_is_explicit_status(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Procurement"}]}'
        with patch.object(ai, "_openai_draft", return_value='{"criteria_id":"C1","evidence_verdicts":[]}'):
            result = ai.match_evidence_batch(ckb, model, contract="compact")
        self.assertTrue(result["criterion_statuses"][0]["zero_relevant_evidence"])
        self.assertEqual(result["matches"][0]["matched_evidence"], [])

    def test_matcher_warms_two_criteria_then_uses_two_workers_after_cache_hit(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
            for index in range(1, 5)
        ]})
        threads = []

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            threads.append((criterion_id, threading.current_thread().name))
            ai._provider_response_telemetry.set({
                "cache_hit_tokens": 900 if criterion_id == "C2" else 0,
                "cache_miss_tokens": 100,
            })
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response):
            result = ai.match_evidence_batch(ckb, model, contract="compact")

        self.assertEqual([item["criteria_id"] for item in result["matches"]], ["C1", "C2", "C3", "C4"])
        self.assertTrue(all(name == "MainThread" for criterion, name in threads if criterion in {"C1", "C2"}))
        self.assertTrue(all(name.startswith("evidence-match") for criterion, name in threads if criterion in {"C3", "C4"}))
        self.assertEqual(ai.evidence_match_run_telemetry()["schedule_mode"], "concurrent")

    def test_matcher_stays_serial_when_cache_usage_is_unknown(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
            for index in range(1, 4)
        ]})
        threads = []

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            threads.append(threading.current_thread().name)
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response):
            ai.match_evidence_batch(ckb, model, contract="compact")

        self.assertEqual(threads, ["MainThread"] * 3)
        self.assertEqual(ai.evidence_match_run_telemetry()["schedule_mode"], "serial")

    def test_length_response_splits_large_evidence_once(self):
        ckb_items = [
            {"evidence_id": f"EV{index:03d}", "source_text": f"Synthetic evidence {index}."}
            for index in range(31)
        ]
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        calls = 0

        def response(prompt):
            nonlocal calls
            calls += 1
            if calls == 1:
                ai._provider_response_telemetry.set({"finish_reason": "length", "completion_tokens": 4000})
                return "not-json"
            return '{"criteria_id":"C1","evidence_verdicts":[]}'

        with patch.object(ai, "_openai_draft", side_effect=response):
            result = ai.match_evidence_batch(json.dumps(ckb_items), model, contract="compact")

        self.assertEqual(calls, 3)
        self.assertEqual(result["matches"][0]["matched_evidence"], [])

    def test_success_above_sixty_percent_warns_without_forcing_next_criterion_to_shard(self):
        ckb = json.dumps([
            {"evidence_id": f"EV{index:03d}", "source_text": f"Synthetic evidence {index}."}
            for index in range(31)
        ])
        model = json.dumps({"criteria": [
            {"criteria_id": "C1", "criteria_text": "Requirement one"},
            {"criteria_id": "C2", "criteria_text": "Requirement two"},
        ]})
        calls = []

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            calls.append(criterion_id)
            ai._provider_response_telemetry.set({
                "completion_tokens": 2600 if criterion_id == "C1" else 10,
                "cache_hit_tokens": 900 if criterion_id == "C2" else 0,
                "cache_miss_tokens": 100,
            })
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response):
            result = ai.match_evidence_batch(ckb, model, contract="compact")

        self.assertEqual(calls, ["C1", "C2"])
        self.assertEqual(len(result["matches"]), 2)
        self.assertTrue(ai.evidence_match_run_telemetry()["output_budget_warning"])

    def test_shard_merge_preserves_each_evidence_verdict(self):
        ckb_items = [
            {"evidence_id": f"EV{index:03d}", "source_text": f"Prepared reporting item {index}."}
            for index in range(31)
        ]
        model = '{"criteria":[{"criteria_id":"C1","criteria_text":"Reporting"}]}'
        invalid = '{"criteria_id":"wrong","evidence_verdicts":[]}'
        first_shard = json.dumps({"criteria_id": "C1", "evidence_verdicts": [
            {"evidence_id": "EV000", "verdict": "direct", "support_quote": "Prepared reporting item 0.", "matched_requirement_terms": ["Reporting"]},
            {"evidence_id": "EV001", "verdict": "partial", "support_quote": "Prepared reporting item 1.", "matched_requirement_terms": ["Reporting"]},
        ]})
        second_shard = '{"criteria_id":"C1","evidence_verdicts":[]}'
        with patch.object(ai, "_openai_draft", side_effect=[invalid, invalid, first_shard, second_shard]):
            sharded = ai.match_evidence_batch(json.dumps(ckb_items), model, contract="compact")
        with patch.object(ai, "_openai_draft", return_value=first_shard):
            direct = ai.match_evidence_batch(json.dumps(ckb_items), model, contract="compact")

        verdicts = {item["evidence_id"]: item["verdict"] for item in sharded["matches"][0]["evidence_support"]}
        self.assertEqual(verdicts, {"EV000": "direct", "EV001": "partial"})
        coverage_rank = {"weak": 0, "partial": 1, "strong": 2}
        self.assertLessEqual(
            coverage_rank[sharded["matches"][0]["coverage"]],
            coverage_rank[direct["matches"][0]["coverage"]],
        )

    def test_multi_criterion_result_runs_full_model_validation(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": "C1", "criteria_text": "Reporting"},
            {"criteria_id": "C2", "criteria_text": "Records"},
        ]})

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response), patch.object(
            ai, "validate_match_result", side_effect=[[], [], ["synthetic invalid combined result"]],
        ), self.assertRaisesRegex(ai.AIServiceError, "synthetic invalid combined result"):
            ai.match_evidence_batch(ckb, model, contract="compact")

    def test_two_consecutive_criterion_failures_open_circuit(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
            for index in range(1, 6)
        ]})

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            if criterion_id in {"C3", "C4", "C5"}:
                raise RuntimeError("synthetic provider failure")
            ai._provider_response_telemetry.set({
                "cache_hit_tokens": 900 if criterion_id == "C2" else 0,
                "cache_miss_tokens": 100,
            })
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response), self.assertRaises(
            ai.EvidenceMatchDiagnosticError,
        ) as raised:
            ai.match_evidence_batch(ckb, model, run_id="run-circuit", contract="compact")

        self.assertEqual(raised.exception.diagnostic_category, "provider_circuit_open")

    def test_serial_run_stops_on_timeout_without_starting_next_criterion(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
            for index in range(1, 5)
        ]})
        calls = []

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            calls.append(criterion_id)
            if criterion_id == "C3":
                raise ai.EvidenceMatchDiagnosticError("timeout", "run-timeout", criterion_id)
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response), self.assertRaises(
            ai.EvidenceMatchDiagnosticError,
        ) as raised:
            ai.match_evidence_batch(ckb, model, run_id="run-timeout", contract="compact")

        self.assertEqual(raised.exception.diagnostic_category, "timeout")
        self.assertEqual(calls, ["C1", "C2", "C3"])

    def test_serial_run_stops_on_request_budget_without_opening_circuit(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
            for index in range(1, 5)
        ]})
        calls = []

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            calls.append(criterion_id)
            if criterion_id == "C3":
                raise ai.EvidenceMatchDiagnosticError(
                    "diagnosis_request_budget_exceeded", "run-budget", criterion_id,
                )
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response), self.assertRaises(
            ai.EvidenceMatchDiagnosticError,
        ) as raised:
            ai.match_evidence_batch(ckb, model, run_id="run-budget", contract="compact")

        self.assertEqual(raised.exception.diagnostic_category, "diagnosis_request_budget_exceeded")
        self.assertEqual(calls, ["C1", "C2", "C3"])

    def test_serial_run_stops_on_first_provider_failure(self):
        ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
        model = json.dumps({"criteria": [
            {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
            for index in range(1, 5)
        ]})
        calls = []

        def response(prompt):
            criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
            calls.append(criterion_id)
            if criterion_id == "C3":
                raise RuntimeError("synthetic provider failure")
            return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

        with patch.object(ai, "_openai_draft", side_effect=response), self.assertRaises(
            ai.EvidenceMatchDiagnosticError,
        ) as raised:
            ai.match_evidence_batch(ckb, model, run_id="run-provider", contract="compact")

        self.assertEqual(raised.exception.diagnostic_category, "criterion_failed")
        self.assertEqual(calls, ["C1", "C2", "C3"])

    def test_concurrent_run_keeps_global_stop_category_and_starts_no_new_criterion(self):
        for category in ("timeout", "diagnosis_request_budget_exceeded"):
            with self.subTest(category=category):
                ckb = '[{"evidence_id":"EV001","source_text":"Prepared reports."}]'
                model = json.dumps({"criteria": [
                    {"criteria_id": f"C{index}", "criteria_text": f"Requirement {index}"}
                    for index in range(1, 6)
                ]})
                calls = []
                c4_started = threading.Event()

                def response(prompt):
                    criterion_id = re.search(r'"criteria_id":"(C\d+)"', prompt).group(1)
                    calls.append(criterion_id)
                    ai._provider_response_telemetry.set({
                        "cache_hit_tokens": 900 if criterion_id == "C2" else 0,
                        "cache_miss_tokens": 100,
                    })
                    if criterion_id == "C4":
                        c4_started.set()
                        threading.Event().wait(0.05)
                    if criterion_id == "C3":
                        c4_started.wait(1)
                        raise ai.EvidenceMatchDiagnosticError(category, f"run-{category}", criterion_id)
                    return json.dumps({"criteria_id": criterion_id, "evidence_verdicts": []})

                with patch.object(ai, "_openai_draft", side_effect=response), self.assertRaises(
                    ai.EvidenceMatchDiagnosticError,
                ) as raised:
                    ai.match_evidence_batch(ckb, model, run_id=f"run-{category}", contract="compact")

                self.assertEqual(raised.exception.diagnostic_category, category)
                self.assertEqual(set(calls), {"C1", "C2", "C3", "C4"})

    def test_replaces_date_placeholder_with_written_current_date(self):
        expected = f"{ai.date.today().day} {ai.date.today().strftime('%B %Y')}"
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="[Date]\n\nDear Hiring Manager,"
        ):
            result = ai.generate_draft("resume", "JD", "cover_letter")

        self.assertTrue(result.startswith(expected))
        self.assertNotIn("[Date]", result)

    def setUp(self):
        self.settings = patch.multiple(
            ai.settings,
            ai_provider="openai",
            ai_fallback_to_deepseek=True,
            openai_api_key="test-openai-key",
            deepseek_api_key="test-deepseek-key",
        )
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def test_uses_openai_by_default(self):
        with patch.object(ai, "_openai_draft", return_value="OpenAI draft") as openai_call, patch.object(
            ai, "_deepseek_draft"
        ) as deepseek_call:
            result = ai.generate_draft("resume", "JD", "cover_letter")

        self.assertEqual(result, "OpenAI draft")
        openai_call.assert_called_once()
        deepseek_call.assert_not_called()

    def test_falls_back_to_deepseek_when_openai_fails(self):
        error = APIConnectionError(request=None)
        with patch.object(ai, "_openai_draft", side_effect=error), patch.object(
            ai, "_deepseek_draft", return_value="DeepSeek draft"
        ) as deepseek_call:
            result = ai.generate_draft("resume", "JD", "tailored_resume")

        self.assertEqual(result, "DeepSeek draft")
        deepseek_call.assert_called_once()

    def test_can_select_deepseek_directly(self):
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="DeepSeek draft"
        ):
            result = ai.generate_draft("resume", "JD", "ats_analysis")

        self.assertEqual(result, "DeepSeek draft")

    def test_english_variant_is_configurable_without_changing_generation_logic(self):
        with patch.object(ai.settings, "target_english_variant", "Australian English"):
            self.assertEqual(ai.target_english_variant(), "Australian English")
            self.assertIn("professional Australian English", ai.safety_instruction())

        with patch.object(ai.settings, "target_english_variant", "British English"):
            self.assertIn("professional British English", ai.safety_instruction())

    def test_safety_instruction_blocks_unsupported_comparisons_and_jd_claims(self):
        instruction = ai.safety_instruction()

        self.assertIn("employer requirement, not as evidence", instruction)
        self.assertIn("Never compare the value, scale, complexity", instruction)
        self.assertIn("without implying direct experience", instruction)
        self.assertIn("answer neutrally, briefly and factually", instruction)
        self.assertIn("permanent resident", instruction)
        self.assertIn("Never describe a role as current", instruction)
        self.assertIn("recordkeeping requirements", instruction)

    def test_cover_letter_prompt_requires_evidence_for_recruiter_relationship_and_matching_signoff(self):
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as deepseek_call:
            ai.generate_draft("Resume", "Job description", "cover_letter", company="Example Company")

        prompt = deepseek_call.call_args.args[0]
        self.assertIn("Do not infer a recruiter/client relationship", prompt)
        self.assertIn("use 'Yours faithfully' after a generic salutation", prompt)
        self.assertIn("verified department full name and role title", prompt)
        self.assertIn("position number and location", prompt)
        self.assertIn("'Cover Letter: [POSITION TITLE]'", prompt)
        self.assertIn("Include that heading exactly once, after the contact line", prompt)

    def test_cover_letter_prompt_uses_traceable_priority_and_narrative_plan(self):
        plan = '{"schema_version":"1.0","priorities":[{"criteria_id":"C1","requirement":"Stakeholder engagement"}],"selected_evidence":[{"evidence_id":"EV1"}],"narrative_plan":[{"section":"role_and_organisation_alignment","target_share":0.45}]}'
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as provider:
            ai.generate_draft("Resume", "Job description", "cover_letter", cover_letter_plan_json=plan)

        prompt = provider.call_args.args[0]
        self.assertIn("COVER LETTER PLAN", prompt)
        self.assertIn("role_and_organisation_alignment", prompt)
        self.assertIn("body sections follow narrative_plan slots", prompt)
        self.assertNotIn("three focused body paragraphs", prompt)
        self.assertIn("do not include employment-history employer names, role titles, or dates there", prompt)
        self.assertNotIn("Each of the first three priorities is assigned", prompt)
        self.assertIn("follow the COVER LETTER PLAN as authoritative", prompt)
        self.assertIn("when Selection Criteria is embedded", prompt)
        self.assertIn("If motivation is absent or 'Not provided'", prompt)
        self.assertIn("Prefer a distinct comparable differentiator", prompt)
        self.assertIn("Do not convert analogous evidence into direct experience", prompt)
        self.assertIn("Do not add a causal explanation", prompt)
        self.assertIn("Avoid generic recap paragraphs", prompt)
        self.assertIn("Do not infer that listed activities happened concurrently", prompt)
        self.assertIn("JD may select or prioritise evidence", prompt)
        self.assertIn("explain relevance using only the selected CKB's own action, object, tool, context or scope", prompt)
        self.assertIn("If the explanation needs a JD-only noun, duty, causal link or role requirement", prompt)
        self.assertIn("A summary or closing synthesis must not introduce a broader capability", prompt)
        self.assertIn("Advertised duties used in a relevance comparison must come from a specific Shared Job Model criterion", prompt)
        self.assertIn("The raw Job Description is context, not permission to add a duty", prompt)
        self.assertIn("Do not call any experience the closest, nearest or best match", prompt)
        self.assertIn("Do not end evidence paragraphs with stock relevance-signposting sentences", prompt)
        self.assertIn("Never attach a JD-only duty such as data entry", prompt)
        self.assertIn("must not name or recap any role, employer, project or capability", prompt)
        self.assertIn("Repeating a JD requirement alone does not cover", prompt)

    def test_cover_letter_prompt_receives_only_plan_selected_evidence(self):
        ckb = '[{"evidence_id":"KEEP","source_text":"Selected fact"},{"evidence_id":"OMIT","source_text":"Broader matched fact"}]'
        plan = '{"selected_evidence":[{"evidence_id":"KEEP","allocation_use":"primary","purpose":"differentiator"}]}'
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as provider:
            ai.generate_draft("UNSELECTED_MASTER_FACT", "JD", "cover_letter", user_experiences_json=ckb, cover_letter_plan_json=plan,
                              resume_plan_json='{"context":"UNSELECTED_PLAN_FACT"}')
        prompt = provider.call_args.args[0]
        self.assertIn("Selected fact", prompt)
        self.assertNotIn("Broader matched fact", prompt)
        self.assertNotIn("UNSELECTED_MASTER_FACT", prompt)
        self.assertNotIn("UNSELECTED_PLAN_FACT", prompt)

    def test_resume_prompt_requires_standard_sections_and_two_page_limit(self):
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as deepseek_call:
            ai.generate_draft("Resume", "Job description", "tailored_resume")

        prompt = deepseek_call.call_args.args[0]
        self.assertIn("## Professional Summary", prompt)
        self.assertIn("## Key Skills", prompt)
        self.assertIn("only when the Master Resume or Applicant Profile contains", prompt)
        self.assertIn("never add a blank section, placeholder or inferred item", prompt)
        self.assertIn("Key Achievement:", prompt)

    def test_resume_prompt_uses_curation_plan_and_declares_used_evidence(self):
        plan = '{"schema_version":"1.0","selected_evidence":[{"evidence_id":"EV1","curation_action":"feature"}],"maximum_pages":2}'
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as provider:
            ai.generate_draft("Resume", "Job description", "tailored_resume", resume_plan_json=plan)

        prompt = provider.call_args.args[0]
        self.assertIn("RESUME CURATION PLAN", prompt)
        self.assertIn("Every evidence ID must exist in RESUME CURATION PLAN", prompt)
        self.assertIn("GENERATION_META", prompt)
        self.assertIn("max_bullets ceilings are authoritative", prompt)
        self.assertIn("never reorder roles by relevance", prompt)
        self.assertIn("continuity_only", prompt)
        self.assertIn("Attach each action phrase to its own employer", prompt)
        self.assertIn("Do not replace supported wording with a broader workflow descriptor", prompt)
        self.assertIn("Remove a Key Skills label when the same fact already appears", prompt)
        self.assertIn("Use summary_contract for the target role", prompt)
        self.assertIn("Use bullet_groups to compress only compatible facts", prompt)
        self.assertIn("obey every evidence_disposition omission", prompt)

    def test_empty_resume_plan_does_not_fall_back_to_matched_evidence(self):
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as provider:
            ai.generate_draft(
                "Resume", "Job description", "tailored_resume",
                user_experiences_json='[{"evidence_id":"EV1","source_text":"Unselected"}]',
                evidence_matches_json='{"matches":[{"matched_evidence":["EV1"]}]}',
                resume_plan_json='{"schema_version":"1.1","selected_evidence":[]}',
            )
        prompt = provider.call_args.args[0]
        self.assertIn("MATCHED RESUME EVIDENCE (the only factual source", prompt)
        self.assertIn("MATCHED RESUME EVIDENCE (the only factual source for Cover Letter and Selection Criteria):\n[]", prompt)

    def test_builds_ranked_evidence_pack_from_structured_experience(self):
        experiences = '[{"id":"EV-project","role_title":"Project Officer","organization":"Agency","responsibility":"Managed stakeholder workshops","result":"Delivered the project on time"},{"id":"EV-retail","role_title":"Assistant","organization":"Shop","responsibility":"Processed sales"}]'

        result = ai.build_evidence_pack(
            "resume",
            experiences,
            "The role requires stakeholder engagement and project delivery.",
        )

        self.assertEqual(result[0]["evidence_id"], "EV-project")
        self.assertIn("Managed stakeholder workshops", result[0]["source_text"])

    def test_falls_back_to_traceable_resume_excerpts(self):
        result = ai.build_evidence_pack(
            "Project Officer\nManaged consultation with community stakeholders and delivered clear reports.\nRetail Assistant\nServed customers.",
            "[]",
            "stakeholder consultation",
        )

        self.assertEqual(result[0]["evidence_id"], "RES001")
        self.assertIn("community stakeholders", result[0]["source_text"])

    def test_selection_criteria_prompt_uses_only_matched_resume_evidence(self):
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as deepseek_call:
            ai.generate_draft(
                "Project Officer\nManaged stakeholder workshops and delivered reports.",
                "Stakeholder engagement is essential.",
                "selection_criteria",
                "Demonstrated stakeholder engagement",
            )

        prompt = deepseek_call.call_args.args[0]
        self.assertIn("MATCHED RESUME EVIDENCE", prompt)
        self.assertIn("requirements only, never applicant evidence", prompt)

    def test_short_selection_guidance_is_expanded_from_explicit_jd_requirements(self):
        with patch.object(ai.settings, "ai_provider", "deepseek"), patch.object(
            ai, "_deepseek_draft", return_value="Draft"
        ) as deepseek_call:
            ai.generate_draft(
                "Project Officer\nManaged stakeholder workshops and prepared reports.",
                "The role requires stakeholder engagement and government reporting.",
                "selection_criteria",
                "Focus on stakeholder engagement and reporting",
            )

        prompt = deepseek_call.call_args.args[0]
        self.assertIn("SELECTION INPUT MODE: brief user guidance", prompt)
        self.assertIn("Do not invent additional employer criteria", prompt)

    def test_long_selection_input_is_treated_as_full_criteria(self):
        criteria = "\n".join(f"Criterion {index}: " + "demonstrated capability " * 8 for index in range(1, 5))
        self.assertEqual(ai.selection_input_mode(criteria), "full selection criteria")


if __name__ == "__main__":
    unittest.main()
