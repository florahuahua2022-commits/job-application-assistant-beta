import { expect, test, type Page } from "@playwright/test";

const failedChecklist = {
  ready: false,
  checks: {
    documents: { ready: true }, details_confirmation: { ready: false },
    selection_confirmations: { ready: false }, final_check: { ready: false },
    pack_review: { ready: false, current: false }, ats: { ready: false },
  },
  warnings: [{ code: "advice", message: "Internal advisory warning" }],
};

async function mockWorkspace(page: Page, options: { jobUrl?: string; selection?: boolean; exportFailure?: string; submissionNetworkFailure?: boolean; outdated?: boolean; applySucceeds?: boolean } = {}) {
  const issues = [
    { type: "unsupported_claim", severity: "critical", blocks_release: true, description: "Visible factual error" },
    { type: "unknown_reviewer_issue", severity: "major", display_level: "warning", blocks_release: false, description: "Visible warning" },
    { type: "style_tip", severity: "advisory", blocks_release: false, description: "Hidden suggestion" },
  ];
  const review = { status: "fail", factual_status: "fail", quality_status: "fail", results: [{ criteria_id: "resume", status: "fail", issues }] };
  const selectionPlan = options.selection ? JSON.stringify({ items: [{ criteria_id: "c1", criteria_text: "Lead teams", evidence_status: "transferable", allocated_word_limit: 200, match_type: "adjacent", coverage: "partial", matched_evidence: [] }] }) : "{}";
  const application = { id: 1, company: "Example", position_title: "Officer", job_url: options.jobUrl || "", job_description: "Support reports", selection_criteria: options.selection ? "Lead teams" : "", selection_plan_json: selectionPlan, selection_confirmations_json: "[]", status: "draft" };
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    if (url.origin !== "http://127.0.0.1:3100") return route.abort();
    if (!url.pathname.startsWith("/__test_api")) return route.continue();
    const path = url.pathname.slice("/__test_api".length);
    if (path === "/applications") return route.fulfill({ json: [application] });
    if (path === "/profile") return route.fulfill({ json: { id: 1, first_name: "Test", last_name: "Applicant", email: "test@example.invalid", phone: "0400000000", country: "Australia", work_rights: "not_specified", referees: [] } });
    if (path === "/resumes") return route.fulfill({ json: [{ id: 1, title: "CV", source_text: "Source", experiences_json: "[]", ckb_json: "[]" }] });
    if (path === "/pack-credits/access") return route.fulfill({ json: { balance: 10 } });
    if (path.endsWith("/application-requirements")) return route.fulfill({ json: { requirements: {
      schema_version: "1", review_status: "confirmed", source: "fixture", source_text: "fixture", source_excerpt: "fixture", completeness: "complete", warnings: [], additional_documents: [],
      documents: {
        resume: { requirement: "required", format: "standalone", basis: "product_default", limit: null },
        cover_letter: { requirement: "required", format: "standalone", basis: "employer_explicit", limit: null },
        selection_criteria: { requirement: options.selection ? "required" : "not_required", format: options.selection ? "standalone" : "not_applicable", basis: "employer_explicit", limit: null },
      },
    } } });
    if (path === "/applications/1/documents") return route.fulfill({ json: [
      { id: 11, document_type: "tailored_resume", content: "Resume", reviewer_json: JSON.stringify(review), quality_state: options.outdated ? "outdated" : "needs_improvement", created_at: "2026-12-01T00:00:00Z" },
      { id: 12, document_type: "cover_letter", content: "Letter", reviewer_json: JSON.stringify(review), quality_state: options.outdated ? "outdated" : "needs_improvement", created_at: "2026-12-01T00:00:00Z" },
      ...(options.selection ? [{ id: 13, document_type: "selection_criteria", content: "Criteria", reviewer_json: JSON.stringify(review), quality_state: "needs_improvement", created_at: "2026-12-01T00:00:00Z" }] : []),
    ] });
    if (path === "/applications/1/document-history") return route.fulfill({ json: [] });
    if (path.endsWith("/release-checklist")) return route.fulfill({ json: failedChecklist });
    if (path.endsWith("/decision")) return route.fulfill({ json: {} });
    if (path.includes("/export") || path.includes("/export-pack")) return options.exportFailure
      ? route.fulfill({ status: 422, json: { detail: options.exportFailure } })
      : route.fulfill({ body: "offline export", contentType: "application/octet-stream" });
    if (path === "/applications/1/submission") return options.applySucceeds
      ? route.fulfill({ json: { ...application, status: "applied", submitted_at: "2026-12-18T00:00:00Z" } })
      : options.submissionNetworkFailure
      ? route.abort("connectionfailed")
      : route.fulfill({ status: 422, json: { detail: "Complete the release checklist and move the application to Ready first." } });
    return route.fulfill({ json: [] });
  });
  await page.goto("/applications?application=1");
}

test("failed checks do not block downloads and internal review details stay hidden", async ({ page }) => {
  await mockWorkspace(page);
  for (const name of ["Download Word", "Download PDF", "Download all (Word)", "Download all (PDF)"]) await expect(page.getByRole("button", { name, exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Open job application" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Copy Application Link" })).toHaveCount(0);
  for (const text of ["Advisory suggestions", "Advisory warnings", "Factual check", "Writing quality", "View evidence and check details", "Audit trace", "Document #", "Selection Criteria evidence check", "Strong", "Transferable", "Weak", "Confirm these details", "Details confirmed ✓", "Applicant details need confirmation", "Selection Criteria confirmations incomplete"]) await expect(page.getByText(text, { exact: false })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Error findings" })).toContainText("Visible factual error");
  await expect(page.getByRole("region", { name: "Warning findings" })).toContainText("Visible warning");
  await page.getByRole("button", { name: "Mark as applied", exact: true }).click();
  const alert = page.getByRole("alert").filter({ hasText: "mark this application" });
  await expect(alert).toBeVisible();
  await expect(alert).not.toContainText(/checklist|ready/i);
  await expect(page.getByText("Applied ✓", { exact: true })).toHaveCount(0);
});

test("selection criteria fixture hides evidence labels and confirmation checkboxes", async ({ page }) => {
  await mockWorkspace(page, { selection: true });
  await expect(page.locator(".criteriaReviewPanel, .criterionStatus, .criterionConfirmation")).toHaveCount(0);
  for (const text of ["Strong", "Transferable", "Weak"]) await expect(page.getByText(text, { exact: true })).toHaveCount(0);
  await expect(page.locator('.criterionConfirmation input[type="checkbox"]')).toHaveCount(0);
});

test("download failure displays the backend reason near the action", async ({ page }) => {
  await mockWorkspace(page, { exportFailure: "The export service rejected this document." });
  await page.getByRole("button", { name: "Download Word", exact: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: "export service" })).toContainText("The export service rejected this document.");
});

test("outdated documents keep pack downloads enabled but block application checks", async ({ page }) => {
  await mockWorkspace(page, { outdated: true });
  await expect(page.getByRole("button", { name: "Download all (Word)", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Download all (PDF)", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Start application checks", exact: true })).toBeDisabled();
});

test("successful applied action clears an old nearby error", async ({ page }) => {
  await mockWorkspace(page, { exportFailure: "Old download error", applySucceeds: true });
  await page.getByRole("button", { name: "Download Word", exact: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Old download error" })).toBeVisible();
  await page.getByRole("button", { name: "Mark as applied", exact: true }).click();
  await expect(page.getByRole("button", { name: "Applied ✓", exact: true })).toBeVisible();
  await expect(page.getByRole("alert").filter({ hasText: "Old download error" })).toHaveCount(0);
});

test("valid job URL opens directly without preparing a submission", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "open", { value: (url: string | URL | undefined) => {
      (window as Window & { openedJobUrl?: string }).openedJobUrl = String(url);
      return null;
    } });
  });
  const requests: string[] = [];
  page.on("request", request => requests.push(request.url()));
  await mockWorkspace(page, { jobUrl: "https://employer.example.invalid/jobs/42" });
  await page.getByRole("button", { name: "Open job application", exact: true }).click();
  await expect.poll(() => page.evaluate(() => (window as Window & { openedJobUrl?: string }).openedJobUrl)).toBe("https://employer.example.invalid/jobs/42");
  expect(requests.some(url => url.includes("prepare-submission"))).toBe(false);
});

test("copy application link failure is shown beside the link action", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", { value: { writeText: () => Promise.reject(new Error("denied")) } });
  });
  await mockWorkspace(page, { jobUrl: "https://employer.example.invalid/jobs/42" });
  await page.getByRole("button", { name: "Copy Application Link", exact: true }).click();
  await expect(page.locator(".selectedJob").getByRole("alert")).toContainText("couldn't copy the application link");
});

test("mark as applied network failure stays near the action in everyday language", async ({ page }) => {
  await mockWorkspace(page, { submissionNetworkFailure: true });
  await page.getByRole("button", { name: "Mark as applied", exact: true }).click();
  const alert = page.getByRole("alert").filter({ hasText: "mark this application" });
  await expect(alert).toBeVisible();
  await expect(alert).not.toContainText(/checklist|ready/i);
});
