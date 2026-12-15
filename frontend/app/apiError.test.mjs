import assert from "node:assert/strict";
import test from "node:test";
import { requireOk } from "./apiError.ts";

test("409 preserves string and nested messages without adding unrelated regeneration advice", async () => {
  const reason = "Export integrity check failed.";
  for (const detail of [reason, { message: reason }]) {
    await assert.rejects(requireOk(Response.json({ detail }, { status: 409 }), "fallback"), { message: reason });
  }
});

test("only historical documents get the Generate instruction and credit cost", async () => {
  const message = "This document is historical or no longer required. Regenerate the current application documents.";
  for (const cost of [1, 2]) {
    const response = Response.json({ detail: { message } }, { status: 409 });
    await assert.rejects(requireOk(response, "fallback", cost), {
      message: message + " Go to Generate and regenerate the current application documents. This costs " + cost + (cost === 1 ? " credit." : " credits."),
    });
  }
});

test("non-JSON, empty or unusable errors use the operation fallback", async () => {
  for (const body of ["", "<html>", "null", "{}", '{"detail":" "}', '{"detail":{"message":{}}}', '{"detail":[]}']) {
    await assert.rejects(requireOk(new Response(body, { status: 409 }), "fallback"), { message: "fallback" });
  }
});

test("successful export leaves the original binary response available for download", async () => {
  for (const type of ["application/pdf", "application/zip", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]) {
    const data = Uint8Array.of(0, 255, 10, 33);
    const response = new Response(data, { headers: { "Content-Type": type } });
    await requireOk(response, "fallback");
    assert.equal(response.bodyUsed, false);
    assert.deepEqual(new Uint8Array(await (await response.blob()).arrayBuffer()), data);
  }
});
