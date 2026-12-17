import { expect, test } from "@playwright/test";

for (const entry of ["documents", "diagnosis", "external"]) {
  test("confirm document choices: " + entry, async ({ page }) => {
    const external = entry === "external";
    const unknown = { requirement: "unknown", format: "unknown", basis: "unknown", limit: null };
    let documents = {
      resume: { requirement: "required", format: "standalone", basis: "product_default", limit: null },
      cover_letter: unknown, selection_criteria: unknown,
    };
    let saved = false;
    await page.route("**/*", async route => {
      const url = new URL(route.request().url());
      if (url.origin !== "http://127.0.0.1:3100") return route.abort();
      if (!url.pathname.startsWith("/__test_api/")) return route.continue();
      const path = url.pathname.slice("/__test_api".length);
      const method = route.request().method();
      const send = (json: unknown) => route.fulfill({ json });
      if (path === "/applications") return send([{ id: 1, company: "Example", position_title: "Officer", job_description: "Maintain records.", status: "draft", selection_plan_json: "{}" }]);
      if (path === "/resumes") return send([{ id: 1, title: "Synthetic CV", source_text: "Test", experiences_json: "[]" }]);
      if (path === "/profile") return send({ id: 1, first_name: "Test", last_name: "User", work_rights: "not_specified", referees: [] });
      if (path === "/pack-credits/access") return send({ balance: 2 });
      if (path.endsWith("/application-requirements")) {
        if (method === "PATCH") {
          documents = route.request().postDataJSON().documents;
          saved = true;
        }
        return send({ requirements: { documents, warnings: [], additional_documents: [],
          completeness: external ? "incomplete" : "complete", review_status: saved ? "user_overridden" : "needs_confirmation" } });
      }
      if (path.endsWith("/decision")) {
        if (method !== "POST") return send({});
        return send({ status: "needs_confirmation", application_recommendation: "reconsider", requirements: [], questions: [],
          blocking_issues: [{ criteria_id: "", code: external ? "employer_requirements_incomplete" : "document_requirements_unknown", message: "Review requirements" }] });
      }
      if (path.endsWith("/release-checklist")) return route.fulfill({ status: 404, json: {} });
      return send([]);
    });
    await page.goto("/applications?application=1");
    await page.locator(".generateAction button").click();
    await expect(page.locator("#application-diagnosis")).toContainText("Review requirements");
    const buttons = page.getByRole("button", { name: "Confirm document choices" });
    await expect(buttons).toHaveCount(external ? 0 : 2);
    if (external) return;
    await page.getByLabel("Generate Cover Letter").check();
    const request = page.waitForRequest(req => req.method() === "PATCH" && req.url().endsWith("/applications/1/application-requirements"));
    await buttons.nth(entry === "documents" ? 0 : 1).click();
    expect((await request).postDataJSON()).toMatchObject({ action: "correct", documents: {
      cover_letter: { requirement: "required", format: "standalone", basis: "user_confirmed" },
      selection_criteria: { requirement: "not_required", format: "not_applicable", basis: "user_confirmed" },
    } });
    await expect(buttons).toHaveCount(0);
  });
}
