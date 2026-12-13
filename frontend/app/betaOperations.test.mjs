import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { sourceDetailIsThin } from "./betaOperations.ts";

test("source detail prompts for thin input without counting role headers", () => {
  assert.equal(sourceDetailIsThin("负责日常行政工作", "", ""), true);
  assert.equal(sourceDetailIsThin(Array(20).fill("word").join(" "), "", ""), false);
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  assert.ok(page.includes("insufficient_source_detail"));
  assert.ok(page.includes("issue.recommended_action"));
});
import * as betaOperations from "./betaOperations.ts";

const { parsedSelectionCriteria, preservedOrganisation, releaseFailureState, resumeEditorVersion, shouldExpireSession, uploadFailureState, withBusyReset } = betaOperations;

test("online backup 404 degrades to an unavailable empty state", () => {
  assert.deepEqual(betaOperations.optionalBackupState?.(404, undefined), { available: false, backups: [] });
});

test("legacy application rows get safe empty text fields", () => {
  assert.deepEqual(betaOperations.normaliseApplicationText?.({ id: 1, company: undefined, position_title: null, job_description: undefined }), {
    id: 1, company: "", position_title: "", job_description: "",
  });
});

test("Pack Review and ATS network failures clear busy state", async () => {
  for (const operation of ["pack", "ats"]) {
    let busy = operation;
    await assert.rejects(withBusyReset(async () => { throw new TypeError("network"); }, () => { busy = "idle"; }));
    assert.equal(busy, "idle");
  }
});

test("Resume upload network failure leaves the uploading state", () => {
  assert.equal(uploadFailureState(), "error");
});

test("failed checklist reload fails closed", () => {
  const state = releaseFailureState();
  assert.equal(state.ready, false); assert.equal(state.checklist, null); assert.equal(state.ats, null);
});

test("only 401 invokes centralized session expiry", () => {
  assert.equal(shouldExpireSession(401), true); assert.equal(shouldExpireSession(429), false); assert.equal(shouldExpireSession(502), false);
});

test("an in-place Resume upload changes the editor version", () => {
  assert.notEqual(
    resumeEditorVersion({ id: 2, updated_at: "2026-08-22T12:00:00Z" }),
    resumeEditorVersion({ id: 2, updated_at: "2026-08-22T13:05:35Z" }),
  );
  assert.equal(resumeEditorVersion(), "new");
});

test("a successful JD parse replaces rather than retains Selection Criteria", () => {
  assert.equal(parsedSelectionCriteria(""), "");
  assert.equal(parsedSelectionCriteria("NEW CRITERIA"), "NEW CRITERIA");
  assert.equal(parsedSelectionCriteria(undefined), "");
});

test("job extraction preserves an existing organisation", () => {
  assert.equal(preservedOrganisation("Private", "Guessed Company"), "Private");
  assert.equal(preservedOrganisation("", "Explicit Company"), "Explicit Company");
});

test("pasted JD preserves confirmed identity and has a confirmed local reset", () => {
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  const parse = page.slice(page.indexOf("async function parseFullJobAd()"), page.indexOf("function resetJobInput()"));
  assert.match(parse, /company: preservedOrganisation\(current.company, result.company\)/);
  assert.match(parse, /position_title: current.position_title \|\| result.position_title \|\| ""/);
  const reset = page.slice(page.indexOf("function resetJobInput()"), page.indexOf("async function createApplication("));
  for (const setter of ["setJobFields", "setRawJobAd", "setAdWarnings", "setAdParseState", "setJobImportState"]) assert.ok(reset.includes(setter));
  assert.match(reset, /window.confirm/);
  assert.doesNotMatch(reset, /authenticatedFetch/);
  assert.match(page, /onClick=\{deleteJobInput\} disabled=\{adParseState === "parsing" \|\| jobImportState === "importing"\}/);
});

test("stale Resume snapshots use the same recovery UI from open, check and generate", () => {
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  const open = page.slice(page.indexOf("async function openApplication("), page.indexOf("async function loadReleaseChecklist("));
  const generate = page.slice(page.indexOf("async function generatePack()"), page.indexOf("async function retryFailedDocument("));
  const diagnose = page.slice(page.indexOf("async function diagnoseApplication()"), page.indexOf("async function answerDecisionQuestion("));
  for (const path of [open, generate, diagnose]) assert.ok(path.includes("handleResumeSnapshotError(result)"));
  assert.match(page, /detail\?\.code !== "application_resume_snapshot_outdated"/);
  assert.match(page, /detail\?\.can_update !== true/);
  assert.match(page, /Update to latest Master Resume/);
});

test("background generation and document Retry both route stale snapshots to the recovery UI", () => {
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  const generate = page.slice(page.indexOf("async function generateReadyPack("), page.indexOf("async function generatePack("));
  const retry = page.slice(page.indexOf("async function retryFailedDocument("), page.indexOf("async function claimReferral("));
  assert.match(generate, /resumeSnapshotFailure = handleResumeSnapshotError\(result\)/);
  assert.match(generate, /if \(!resumeSnapshotFailure && !resumeReviewFailure\) showPackNotice/);
  assert.match(retry, /handleResumeSnapshotError\(result\)/);
});

test("updating the stale Resume clears failure state before reopening the application", () => {
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  const update = page.slice(page.indexOf("async function saveApplicationResume("), page.indexOf("async function saveDraft("));
  assert.match(update, /setResumeUpdateAvailable\(false\)/);
  assert.match(update, /setGenerationFailure\(null\)/);
  assert.ok(update.indexOf("setGenerationFailure(null)") < update.indexOf("await openApplication(updated.id)"));
  const generate = page.slice(page.indexOf("async function generatePack("), page.indexOf("async function retryFailedDocument("));
  assert.ok(generate.indexOf("/decision") < generate.indexOf("generateReadyPack"));
});

test("Confirm details makes Profile-wide availability editing visible", () => {
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  const card = page.slice(page.indexOf('<div className={confirmedApplication === selected.id'), page.indexOf('<section className={`requirementsCard'));
  assert.match(card, /<summary>Edit applicant details, availability, position &amp; organisation<\/summary>/);
  assert.match(card, /<\/details>\s*<p className="helper">This updates your Applicant Profile and applies to all applications\.<\/p>/);
  assert.match(card, /<label>Availability<select name="availability_notice"/);
});

test("generation shows Pack credit balance, cost and an insufficient-credit gate", () => {
  const page = readFileSync(new URL("./page.tsx", import.meta.url), "utf8");
  assert.match(page, /\/pack-credits\/access/);
  assert.match(page, /currentCreditStatus\.message/);
  assert.match(page, /generationCreditBlocked/);
  assert.match(page, /Add credits before generating/);
  assert.doesNotMatch(page, /\/selection-criteria\/access|\/selection-criteria\/referral/);
});
