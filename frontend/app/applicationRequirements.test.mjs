import assert from "node:assert/strict";
import test from "node:test";

import { documentChoiceDraft, documentChoiceLabel, formatSubmissionLimit, requiredGeneratedDocumentTypes, requirementsHasUnknown, requirementsNeedConfirmation, unresolvedRequirementLabels } from "./applicationRequirements.ts";

test("submission limits use singular units for one", () => {
  assert.equal(formatSubmissionLimit({ value: 1, unit: "pages", scope: "document", constraint: "maximum", source_text: "one page" }), "Maximum 1 page");
  assert.equal(formatSubmissionLimit({ value: 1, unit: "words", scope: "document", constraint: "maximum", source_text: "one word" }), "Maximum 1 word");
  assert.equal(formatSubmissionLimit({ value: 1, unit: "characters", scope: "document", constraint: "maximum", source_text: "one character" }), "Maximum 1 character");
});

test("structured requirements alone control standalone document tabs and generation", () => {
  const requirements = {
    documents: {
      resume: { requirement: "required", format: "standalone", limit: null },
      cover_letter: { requirement: "required", format: "standalone", limit: null },
      selection_criteria: { requirement: "not_required", format: "not_applicable", limit: null },
    },
  };
  assert.deepEqual(requiredGeneratedDocumentTypes(requirements), ["tailored_resume", "cover_letter"]);
});

test("the Resume is always generated when document requirements are loaded", () => {
  const requirements = {
    documents: {
      resume: { requirement: "optional", format: "not_applicable", limit: null },
      cover_letter: { requirement: "not_required", format: "not_applicable", limit: null },
      selection_criteria: { requirement: "not_required", format: "not_applicable", limit: null },
    },
  };
  assert.deepEqual(requiredGeneratedDocumentTypes(requirements), ["tailored_resume"]);
});

test("a material unknown format remains unresolved", () => {
  const requirements = {
    documents: {
      resume: { requirement: "required", format: "unknown", limit: null },
      cover_letter: { requirement: "not_required", format: "not_applicable", limit: null },
      selection_criteria: { requirement: "not_required", format: "not_applicable", limit: null },
    },
  };
  assert.equal(requirementsHasUnknown(requirements), true);
  assert.deepEqual(requiredGeneratedDocumentTypes(requirements), ["tailored_resume"]);
  assert.deepEqual(unresolvedRequirementLabels(requirements), ["Resume format"]);
});

test("document choices use human authority labels", () => {
  assert.equal(documentChoiceLabel({ requirement: "required", format: "standalone", basis: "employer_explicit", limit: null }), "Required by employer");
  assert.equal(documentChoiceLabel({ requirement: "required", format: "standalone", basis: "user_confirmed", limit: null }), "Included by you");
  assert.equal(documentChoiceLabel({ requirement: "required", format: "standalone", basis: "product_default", limit: null }), "Recommended");
  assert.equal(documentChoiceLabel({ requirement: "not_required", format: "not_applicable", basis: "employer_explicit", limit: null }), "Not requested");
});

test("saved resolved corrections need no second confirmation", () => {
  const requirements = {
    review_status: "user_overridden",
    documents: {
      resume: { requirement: "required", format: "standalone", basis: "user_confirmed", limit: null },
      cover_letter: { requirement: "required", format: "standalone", basis: "user_confirmed", limit: null },
      selection_criteria: { requirement: "not_required", format: "not_applicable", basis: "user_confirmed", limit: null, criteria_count: null },
    },
  };
  assert.equal(requirementsHasUnknown(requirements), false);
  assert.equal(requirementsNeedConfirmation(requirements), false);
  assert.deepEqual(requiredGeneratedDocumentTypes(requirements), ["tailored_resume", "cover_letter"]);
  assert.equal(requirementsNeedConfirmation({ ...requirements, review_status: "needs_confirmation" }), true);
});

test("confirmation resolves only unknown choices and preserves employer instructions", () => {
  const unknown = { requirement: "unknown", format: "unknown", basis: "unknown" };
  const req = { documents: {
    resume: { requirement: "required", format: "portal_fields", basis: "employer_explicit" },
    cover_letter: { ...unknown },
    selection_criteria: { ...unknown, criteria_references: [] },
  }, additional_documents: ["portfolio"] };
  const draft = documentChoiceDraft(req, { cover_letter: true });
  assert.deepEqual(draft.documents.resume, req.documents.resume);
  assert.deepEqual(draft.documents.cover_letter, { requirement: "required", format: "standalone", basis: "user_confirmed" });
  assert.deepEqual(draft.documents.selection_criteria, {
    requirement: "not_required", format: "not_applicable", basis: "user_confirmed", criteria_references: [],
  });
  assert.deepEqual(draft.additional_documents, req.additional_documents);
  assert.deepEqual(req.documents.cover_letter, unknown);
  assert.equal(requirementsHasUnknown(draft), false);
});
