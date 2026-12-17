import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.ai import AIServiceError
from app.database import get_session
from app.main import app
from app.job_model import build_job_model
from app.models import JobApplication


MANPOWER_JD = """Project Administrator
Manpower
View all jobs
Perth WA (Hybrid)
Administrative Assistants (Administration & Office Support)
Contract/Temp
$40 - $43 p.h.
Posted 11d ago
Medium application volume
Project Administrator Opportunity
Are you a highly organised administrator who thrives on process, compliance and keeping things running smoothly behind the scenes?
We're currently seeking a Project Administrator to join our clients growing team undergoing significant transformation and expansion. This is a fantastic opportunity for someone who enjoys working in a structured, process-driven environment and wants to build their career within recruitment operations, compliance, and workforce administration.
This role would suit candidates from a Recruitment Coordination, Project Administration, Talent Acquisition, HR Administration, Workforce Planning, Compliance, or People & Culture background.
The Opportunity
As a key member of the team, you'll play an important role in supporting recruitment and workforce processes, ensuring compliance standards are met, documentation is maintained, and stakeholders receive a seamless experience throughout the hiring lifecycle.
Key Responsibilities
✅ Manage recruitment administration processes from vacancy creation through to onboarding
✅ Coordinate end-to-end candidate compliance and onboarding activities
✅ Support contracts, employment documentation and workforce administration
✅ Maintain data integrity across recruitment and HR systems
✅ Manage workflow processes and ensure recruitment activities progress efficiently
✅ Liaise with candidates, hiring managers and internal stakeholders
✅ Assist with process improvement initiatives and maintain procedural documentation
✅ Monitor and maintain accurate records to ensure compliance requirements are consistently met
About You
You'll be someone who enjoys administration, thrives on process, and takes pride in delivering accurate, high-quality work.
Ideally, you'll bring:
Experience within Recruitment, Talent Acquisition, HR, Compliance or Administration
Exposure to onboarding, contracts management or end-to-end compliance processes
Strong attention to detail and organisational skills
Excellent communication and stakeholder management capability
Confidence working across multiple systems and databases
A proactive mindset with strong problem-solving ability
A genuine willingness to learn, grow and develop alongside an evolving team
Why Apply?
⭐ Join a business during an exciting period of transformation and growth
⭐ Develop your experience across recruitment, HR and compliance functions
⭐ Work within a collaborative and supportive team environment
⭐ Opportunity to make a genuine impact and contribute to process improvement initiatives
If you're looking for a role where you can combine administration, compliance, stakeholder engagement and process improvement while developing your career in a growing function, we'd love to hear from you.
📩 Apply now or contact Aoife Kavanagh at ManpowerGroup for a confidential discussion.
Aoife kavanagh
Recruitment Consultant
ManpowerGroup is committed to being a Diversity Confident Recruiter and encourages applications from people from a diverse range of backgrounds, including people with a disability. Please indicate your preferred method of communication in your resume and please let us know if you require any reasonable adjustments should you be contacted for an interview.
Aboriginal and Torres Strait Islander people are encouraged to apply.
By submitting your resume and other personal information with this application you are consenting to this information being collected in line with our privacy policy. Follow the link to learn more - www.manpowergroup.com.au/privacy-policy
State: QLD, licensee/s Manpower Services (Australia) Pty Ltd, LHL-02026-D5L4Q. State: QLD, licensee/s Experis Pty Ltd, LHL-02014-Y5F6D. State: SA, licensee/s Manpower Services (Australia) Pty Ltd, LHS 288856"""


class ApplicationDecisionApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(self.engine)

        def session_override():
            with Session(self.engine) as session:
                yield session

        app.dependency_overrides[get_session] = session_override
        self.client = TestClient(app)
        self.client.post("/resumes", json={
            "source_text": "Project Officer\nPrepared monthly reports.",
            "experiences_json": "[]",
        })

    def tearDown(self):
        app.dependency_overrides.clear()
        self.engine.dispose()

    def create_application(self, criteria="A current driver's licence is required."):
        return self.client.post("/applications", json={
            "company": "Example Agency",
            "position_title": "Project Officer",
            "job_description": "Project Officer role. Submit your CV and cover letter. Submit a separate Selection Criteria statement.",
            "selection_criteria": f"Selection Criteria\n1. {criteria}",
        }).json()

    @staticmethod
    def no_match(
        ckb_json, job_model_json, *, run_id=None, application_id=None,
        contract=None, max_tokens=None,
    ):
        import json
        model = json.loads(job_model_json)
        return {"schema_version": "1.0", "matches": [{
            "criteria_id": item["criteria_id"], "matched_evidence": [],
            "match_type": "insufficient", "coverage": "weak", "reasoning": "No support.",
        } for item in model["criteria"]], "unused_evidence": []}

    def create_ad(self, text):
        response = self.client.post("/applications", json={
            "company": "Manpower", "position_title": "Project Administrator", "job_description": text,
        })
        self.assertEqual(response.status_code, 200)
        return response.json()

    def diagnose(self, app_id):
        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            response = self.client.post(f"/applications/{app_id}/decision")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_private_ad_defaults_on_create_and_edit(self):
        created = self.create_ad(MANPOWER_JD)
        edited = self.client.patch(f"/applications/{created['id']}", json={"job_description": MANPOWER_JD + "\nHybrid role."})
        self.assertEqual(edited.status_code, 200)
        for item in (created, edited.json()):
            req = json.loads(item["application_requirements_json"])
            self.assertEqual(req["completeness"], "complete")
            self.assertEqual({k: v["requirement"] for k, v in req["documents"].items()},
                             {"resume": "required", "cover_letter": "required", "selection_criteria": "not_required"})
        decision = self.diagnose(created["id"])
        self.assertEqual(decision["status"], "ready")
        self.assertTrue(decision["requirements"])
        self.assertEqual({r["importance"] for r in decision["requirements"]}, {"unknown"})

    def test_ad_boilerplate_is_not_an_attachment_or_criteria_request(self):
        for phrase in ("privacy policy", "reasonable adjustments", "licensee/s", "compliance requirements"):
            with self.subTest(phrase=phrase):
                line = next(line for line in MANPOWER_JD.splitlines() if phrase in line)
                item = self.create_ad("Manage recruitment administration.\n" + line)
                req = json.loads(item["application_requirements_json"])
                self.assertEqual(req["completeness"], "complete")
                self.assertEqual(req["documents"]["selection_criteria"]["requirement"], "not_required")
                self.assertEqual(req["additional_documents"], [])
                self.assertEqual(req["documents"]["selection_criteria"]["criteria_references"], [])

    def test_unknown_choices_are_correctable_without_attachments(self):
        created = self.create_ad("Manage recruitment administration.")
        app_id = created["id"]
        req = json.loads(created["application_requirements_json"])
        sc = req["documents"]["selection_criteria"]
        sc.update(requirement="unknown", format="unknown", basis="unknown")
        with Session(self.engine) as session:
            session.get(JobApplication, app_id).application_requirements_json = json.dumps(req)
            session.commit()
        decision = self.diagnose(app_id)
        self.assertEqual(decision["status"], "needs_confirmation")
        issue = decision["blocking_issues"][0]
        self.assertEqual(issue["code"], "document_requirements_unknown")
        self.assertEqual(issue["message"], "The advertisement does not clearly specify which application documents are required. Confirm your document choices below before generating.")
        sc.update(requirement="not_required", format="not_applicable", basis="user_confirmed")
        response = self.client.patch(f"/applications/{app_id}/application-requirements",
                                     json={"action": "correct", "documents": req["documents"]})
        self.assertEqual(response.json()["requirements"]["documents"]["selection_criteria"], sc)
        self.assertEqual(self.diagnose(app_id)["status"], "ready")
        edited = self.client.patch(f"/applications/{app_id}", json={"job_description": "Coordinate daily recruitment activities."})
        self.assertEqual(json.loads(edited.json()["application_requirements_json"])["documents"]["selection_criteria"], sc)

    def test_missing_external_sources_take_precedence_over_unknown_documents(self):
        for text in ("See attached JDF.", "Refer to the application pack.", "Address Criteria 1-5."):
            with self.subTest(text=text):
                created = self.create_ad("Manage recruitment administration. " + text)
                req = json.loads(created["application_requirements_json"])
                self.assertEqual(req["completeness"], "incomplete")
                self.assertEqual(req["documents"]["cover_letter"]["requirement"], "unknown")
                issue = self.diagnose(created["id"])["blocking_issues"][0]
                self.assertEqual(issue["code"], "employer_requirements_incomplete")
                self.assertIn("referenced JDF", issue["message"])

    def test_employer_choices_survive_creation_and_edit(self):
        text = "Submit a separate selection criteria statement. Do not submit a cover letter."
        created = self.create_ad(text)
        edited = self.client.patch(f"/applications/{created['id']}", json={"job_description": "A separate selection criteria statement is required. No cover letter is required."})
        for item in (created, edited.json()):
            docs = json.loads(item["application_requirements_json"])["documents"]
            for name, requirement in (("selection_criteria", "required"), ("cover_letter", "not_required")):
                self.assertEqual(docs[name]["requirement"], requirement)
                self.assertEqual(docs[name]["basis"], "employer_explicit")

    def test_diagnose_confirm_and_re_evaluate_with_provenance(self):
        application = self.create_application()
        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            decision = self.client.post(f"/applications/{application['id']}/decision").json()
            self.assertEqual(decision["status"], "needs_confirmation")
            self.assertTrue(decision["questions"][0]["material"])
            self.assertTrue(decision["diagnosed_at"])

            confirmed = self.client.post(
                f"/applications/{application['id']}/decision/confirm",
                json={"question_id": decision["questions"][0]["question_id"], "answer": True},
            ).json()

        self.assertEqual(confirmed["status"], "ready")
        self.assertEqual(confirmed["requirements"][0]["hard_gate_status"], "pass")
        self.assertTrue(confirmed["questions"][0]["answer"])
        self.assertEqual(confirmed["questions"][0]["provenance"], "user_confirmed")
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            self.assertIn('"provenance": "user_confirmed"', stored.application_decision_json)

    def test_new_application_keeps_a_resume_snapshot(self):
        application = self.create_application()
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            snapshot = json.loads(stored.resume_snapshot_json)
        self.assertEqual(snapshot["source_text"], "Project Officer\nPrepared monthly reports.")
        self.assertTrue(snapshot["ckb_json"])

    def test_negative_confirmation_does_not_gate_generation(self):
        application = self.create_application("Current professional registration is required.")
        before = self.client.post("/generate", json={"application_id": application["id"], "document_type": "cover_letter"})
        self.assertNotEqual(before.status_code, 409)
        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            decision = self.client.post(f"/applications/{application['id']}/decision").json()
            blocked = self.client.post(
                f"/applications/{application['id']}/decision/confirm",
                json={"question_id": decision["questions"][0]["question_id"], "answer": False},
            ).json()
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["application_recommendation"], "do_not_apply")
        after = self.client.post("/generate", json={"application_id": application["id"], "document_type": "cover_letter"})
        self.assertNotEqual(after.status_code, 409)

    def test_job_change_invalidates_decision(self):
        application = self.create_application("Project reporting experience.")
        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            self.assertEqual(self.client.post(f"/applications/{application['id']}/decision").status_code, 200)
        updated = self.client.patch(f"/applications/{application['id']}", json={"position_title": "Senior Project Officer"}).json()
        self.assertEqual(updated["application_decision_json"], "{}")

    def test_missing_jdf_keeps_diagnosis_incomplete_without_gating_generation(self):
        application = self.client.post("/applications", json={
            "company": "Transwa",
            "position_title": "Project Officer",
            "job_description": "Submit a cover letter addressing criteria 1, 2 and 3 in the attached JDF.",
        }).json()
        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            decision = self.client.post(f"/applications/{application['id']}/decision").json()

        self.assertEqual(decision["status"], "needs_confirmation")
        self.assertEqual(decision["application_recommendation"], "reconsider")
        self.assertEqual(decision["requirements"], [])
        self.assertEqual(decision["questions"], [])
        self.assertEqual(decision["blocking_issues"][0]["code"], "employer_requirements_incomplete")
        response = self.client.post("/generate", json={
            "application_id": application["id"], "document_type": "cover_letter",
        })
        self.assertNotEqual(response.status_code, 409)

    def test_diagnosis_rebuilds_stale_inferred_bennco_requirements(self):
        jd = """About Bennco Group
Bennco Group is a multi-disciplinary building and construction contractor supporting Tier 1 clients across the Pilbara and wider WA. From our beginnings in Tom Price, we’ve grown into a trusted provider delivering high-quality building, plumbing, and electrical projects across regional WA.
About You
Project and site administration experience.
Strong planning and organisation skills.
Microsoft Office and relevant project systems experience.
Experience in construction or mining (preferred).
Our Values
Pride & Commitment – We own our work and get the job done.
Growth & Improvement – We push ourselves to evolve and excel.
Family & Loyalty – We look after our people and create a welcoming team culture.
Trust & Respect – We communicate openly and honour our commitments.
"""
        application = self.client.post("/applications", json={
            "company": "Bennco Group", "position_title": "Project Administrator - Capital Projects",
            "job_description": jd,
        }).json()
        legitimate = build_job_model(jd, None, "Project Administrator - Capital Projects", "Bennco Group")
        stale = {**legitimate, "criteria": [
            *legitimate["criteria"],
            *[{"criteria_id": f"NOISE{index}", "criteria_text": text, "criteria_type": "inferred",
               "criterion_categories": ["behaviour"], "primary_category": "behaviour",
               "key_competencies": [], "source": "job_description"}
              for index, text in enumerate([
                  "Bennco Group is a multi-disciplinary building and construction contractor supporting Tier 1 clients across the Pilbara and wider WA. From our beginnings in Tom Price, we’ve grown into a trusted provider delivering high-quality building, plumbing, and electrical projects across regional WA.",
                  "Pride & Commitment – We own our work and get the job done.",
                  "Growth & Improvement – We push ourselves to evolve and excel.",
                  "Family & Loyalty – We look after our people and create a welcoming team culture.",
                  "Trust & Respect – We communicate openly and honour our commitments.",
              ])],
        ]}
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            stored.job_model_json = json.dumps(stale, ensure_ascii=False)
            stored.evidence_matches_json = '{"matches":[{"criteria_id":"NOISE0"}]}'
            stored.application_decision_json = '{"status":"stale"}'
            stored.selection_plan_json = '{"items":[{"criteria_id":"NOISE0"}]}'
            stored.selection_confirmations_json = '["NOISE0"]'
            stored.release_state_json = '{"pack_review":{"status":"pass"},"ats":{"ready":true}}'
            session.add(stored); session.commit()

        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            decision = self.client.post(f"/applications/{application['id']}/decision")

        self.assertEqual(decision.status_code, 200, decision.text)
        cards = [item["requirement_text"] for item in decision.json()["requirements"]]
        self.assertEqual(cards, [item["criteria_text"] for item in legitimate["criteria"]])
        self.assertIn("Experience in construction or mining (preferred).", cards)
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            self.assertEqual(json.loads(stored.job_model_json), legitimate)
            self.assertNotIn("NOISE0", stored.evidence_matches_json)
            self.assertEqual((stored.selection_plan_json, stored.selection_confirmations_json), ("{}", "[]"))
            release = json.loads(stored.release_state_json)
            self.assertTrue(release["generation_contract_required"])
            self.assertNotIn("pack_review", release)
            self.assertNotIn("ats", release)

            stored.job_model_json = json.dumps(stale, ensure_ascii=False)
            stored.evidence_matches_json = '{"matches":[{"criteria_id":"NOISE0"}]}'
            stored.application_decision_json = '{"status":"stale"}'
            stored.selection_plan_json = '{"items":[{"criteria_id":"NOISE0"}]}'
            stored.selection_confirmations_json = '["NOISE0"]'
            stored.release_state_json = '{"pack_review":{"status":"pass"},"ats":{"ready":true}}'
            session.add(stored); session.commit()

        with patch("app.main.match_evidence_batch", side_effect=AIServiceError("Evidence matching failed. Please try again.")):
            failed = self.client.post(f"/applications/{application['id']}/decision")
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(failed.json(), {"detail": "Evidence matching failed. Please try again."})
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            self.assertEqual(json.loads(stored.job_model_json), legitimate)
            self.assertEqual((stored.evidence_matches_json, stored.application_decision_json), ("{}", "{}"))
            self.assertEqual((stored.selection_plan_json, stored.selection_confirmations_json), ("{}", "[]"))
            release = json.loads(stored.release_state_json)
            self.assertTrue(release["generation_contract_required"])
            self.assertNotIn("pack_review", release)
            self.assertNotIn("ats", release)

        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            retried = self.client.post(f"/applications/{application['id']}/decision")
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(
            [item["requirement_text"] for item in retried.json()["requirements"]],
            [item["criteria_text"] for item in legitimate["criteria"]],
        )

    def test_identical_inferred_model_diagnosis_preserves_dependent_state(self):
        jd = """About You
Project and site administration experience.
Strong planning and organisation skills.
Experience in construction or mining (preferred).
"""
        application = self.client.post("/applications", json={
            "company": "Example Contractor", "position_title": "Project Administrator",
            "job_description": jd,
        }).json()
        with patch("app.main.match_evidence_batch", side_effect=self.no_match):
            first = self.client.post(f"/applications/{application['id']}/decision")
        self.assertEqual(first.status_code, 200, first.text)
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            stored.selection_plan_json = '{"items":[{"criteria_id":"CURRENT"}]}'
            stored.selection_confirmations_json = '["CURRENT"]'
            stored.release_state_json = '{"pack_review":{"status":"pass"},"ats":{"ready":true}}'
            expected = (
                stored.job_model_json, stored.evidence_matches_json, stored.application_decision_json,
                stored.selection_plan_json, stored.selection_confirmations_json, stored.release_state_json,
            )
            session.add(stored); session.commit()

        with patch("app.main.match_evidence_batch", side_effect=AssertionError("current matches must be reused")):
            second = self.client.post(f"/applications/{application['id']}/decision")
        self.assertEqual(second.status_code, 200, second.text)
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            actual = (
                stored.job_model_json, stored.evidence_matches_json, stored.application_decision_json,
                stored.selection_plan_json, stored.selection_confirmations_json, stored.release_state_json,
            )
        self.assertEqual(actual, expected)

    def test_generate_reuses_the_evidence_match_cached_by_diagnosis(self):
        application = self.create_application("Project reporting experience.")
        draft = "Cover Letter: Project Officer\n\nPrepared monthly reports."
        with patch("app.main.match_evidence_batch", side_effect=self.no_match) as matcher, patch(
            "app.main.generate_draft", return_value=draft,
        ), patch("app.main.repair_cover_letter", return_value=(draft, {"status": "pass", "results": []})):
            diagnosed = self.client.post(f"/applications/{application['id']}/decision")
            generated = self.client.post("/generate", json={
                "application_id": application["id"], "document_type": "cover_letter",
            })

        self.assertEqual(diagnosed.status_code, 200, diagnosed.text)
        self.assertEqual(generated.status_code, 200, generated.text)
        self.assertEqual(matcher.call_count, 1)
        self.assertEqual(matcher.call_args.kwargs["contract"], "full")
        self.assertEqual(matcher.call_args.kwargs["max_tokens"], 6000)

    def test_diagnosis_refreshes_only_evidence_match_cache_after_lock(self):
        application = self.create_application("Project reporting experience.")
        original_refresh = Session.refresh
        refreshed = []

        def record_refresh(session, instance, attribute_names=None, **kwargs):
            if isinstance(instance, JobApplication):
                refreshed.append(attribute_names)
            return original_refresh(session, instance, attribute_names=attribute_names, **kwargs)

        with patch.object(Session, "refresh", new=record_refresh), patch(
            "app.main.match_evidence_batch", side_effect=self.no_match,
        ):
            response = self.client.post(f"/applications/{application['id']}/decision")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(["evidence_matches_json"], refreshed)

    def test_generation_refreshes_only_evidence_match_cache_after_lock(self):
        application = self.create_application("Project reporting experience.")
        draft = "Cover Letter: Project Officer\n\nPrepared monthly reports."
        original_refresh = Session.refresh
        refreshed = []

        def record_refresh(session, instance, attribute_names=None, **kwargs):
            if isinstance(instance, JobApplication):
                refreshed.append(attribute_names)
            return original_refresh(session, instance, attribute_names=attribute_names, **kwargs)

        with patch.object(Session, "refresh", new=record_refresh), patch(
            "app.main.match_evidence_batch", side_effect=self.no_match,
        ) as matcher, patch("app.main.generate_draft", return_value=draft), patch(
            "app.main.repair_cover_letter", return_value=(draft, {"status": "pass", "results": []}),
        ):
            response = self.client.post("/generate", json={
                "application_id": application["id"], "document_type": "cover_letter",
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(["evidence_matches_json"], refreshed)
        self.assertEqual(matcher.call_args.kwargs["contract"], "full")
        self.assertEqual(matcher.call_args.kwargs["max_tokens"], 6000)

    def test_diagnosis_enters_lock_without_uncommitted_application_changes(self):
        application = self.create_application("Project reporting experience.")
        dirty = []

        @contextmanager
        def inspect_lock(session, _user_id, application_id):
            target = next(
                item for item in session.identity_map.values()
                if isinstance(item, JobApplication) and item.id == application_id
            )
            dirty.append(session.is_modified(target, include_collections=False))
            yield

        with patch("app.main.diagnosis_lock", side_effect=inspect_lock), patch(
            "app.main.match_evidence_batch", side_effect=self.no_match,
        ):
            response = self.client.post(f"/applications/{application['id']}/decision")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(dirty, [False])

    def test_generation_commits_expanded_company_before_entering_lock(self):
        application = self.client.post("/applications", json={
            "company": "ABC", "position_title": "Project Officer",
            "job_description": "Project Officer at Example Abc. Submit your CV and cover letter.",
            "selection_criteria": "Selection Criteria\n1. Project reporting experience.",
        }).json()
        with Session(self.engine) as session:
            stored = session.get(JobApplication, application["id"])
            stored.company = "ABC"
            session.add(stored)
            session.commit()
        draft = "Cover Letter: Project Officer\n\nPrepared monthly reports."
        dirty = []
        events = []
        original_commit = Session.commit

        def record_commit(session):
            events.append("commit")
            return original_commit(session)

        @contextmanager
        def inspect_lock(session, _user_id, application_id):
            target = next(
                item for item in session.identity_map.values()
                if isinstance(item, JobApplication) and item.id == application_id
            )
            dirty.append(session.is_modified(target, include_collections=False))
            self.assertEqual(events[-1], "commit")
            yield

        with patch.object(Session, "commit", new=record_commit), patch(
            "app.main.expand_abbreviated_company",
            side_effect=lambda company, _text: events.append("expanded") or "Example Abc",
        ), patch("app.main.diagnosis_lock", side_effect=inspect_lock), patch(
            "app.main.match_evidence_batch", side_effect=self.no_match,
        ), patch("app.main.generate_draft", return_value=draft), patch(
            "app.main.repair_cover_letter", return_value=(draft, {"status": "pass", "results": []}),
        ):
            response = self.client.post("/generate", json={
                "application_id": application["id"], "document_type": "cover_letter",
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(dirty, [False])


if __name__ == "__main__":
    unittest.main()
