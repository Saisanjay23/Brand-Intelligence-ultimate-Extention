/**
 * Quick search must never talk to the client endpoints, and the client pages
 * must never talk to the quick ones. These pin the URLs each instance calls,
 * and that the Quick analysis workspace is a separate store from the client
 * one -- so neither can show, poll or delete the other's rows.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { analysisApi } from "./analysisApi";
import { discoveryApi } from "./discoveryApi";
import { quickAnalysisApi, quickApi, quickDiscoveryApi } from "./quickApi";

function mockFetch(body: unknown = {}, status = 200) {
  const fn = vi.fn(async () => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal("fetch", fn);
  return fn;
}
const calledUrl = (fn: ReturnType<typeof mockFetch>, i = 0) => String((fn.mock.calls[i] as unknown[])[0]);

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("quick API instances", () => {
  it("read and triage quick cards under /quick, client cards where they always were", async () => {
    let f = mockFetch({ items: [], total: 0, limit: 1, offset: 0, counts: {} });
    await quickDiscoveryApi.listProfiles({ group_id: "quick-abc" });
    expect(calledUrl(f)).toMatch(/^\/quick\/discovery\/profiles\?group_id=quick-abc/);
    f = mockFetch({ items: [], total: 0, limit: 1, offset: 0, counts: {} });
    await discoveryApi.listProfiles({ group_id: "acme" });
    expect(calledUrl(f)).toMatch(/^\/discovery\/profiles\?group_id=acme/);
    f = mockFetch({ updated: [], failed: [] });
    await quickDiscoveryApi.setProfileStatus(["1"], "validated");
    expect(calledUrl(f)).toBe("/quick/discovery/profiles/status");
  });

  it("analyse, list, delete and screenshot quick results under /quick", async () => {
    let f = mockFetch({ job_id: "j", status: "running", poll_url: "", accepted: 1, skipped: [] });
    await quickAnalysisApi.start(["https://x.com/a"], "", "", "quick-abc");
    expect(calledUrl(f)).toBe("/quick/analysis/jobs");
    f = mockFetch({ items: [], total: 0, retention_hours: 24 });
    await quickAnalysisApi.listResults("quick-abc");
    expect(calledUrl(f)).toMatch(/^\/quick\/analysis\/results\?/);
    f = mockFetch({ deleted: 0 });
    await quickAnalysisApi.deleteAllResults("quick-abc");
    expect(calledUrl(f)).toBe("/quick/analysis/results/delete");
    expect(quickAnalysisApi.getSavedScreenshotUrl("r1")).toBe("/quick/analysis/results/r1/screenshot");
    expect(analysisApi.getSavedScreenshotUrl("r1")).toBe("/analysis/results/r1/screenshot");
  });

  it("can never start a client sweep from a quick screen", async () => {
    const f = mockFetch({});
    await expect(quickDiscoveryApi.startDiscovery({
      group_id: "quick-abc", individual_keywords: ["a"], domain_keywords: [],
    })).rejects.toThrow(/quickApi/);
    expect(f).not.toHaveBeenCalled();
  });

  it("names a gone quick search as gone", async () => {
    mockFetch({ detail: "This quick search no longer exists" }, 404);
    await expect(quickApi.get("quick-old")).rejects.toMatchObject({ notFound: true });
  });

  it("deletes with DELETE on the search itself", async () => {
    const f = mockFetch({ deleted: true, removed: {} });
    await quickApi.remove("quick-abc");
    expect(calledUrl(f)).toBe("/quick/searches/quick-abc");
    expect((f.mock.calls[0] as unknown[])[1]).toMatchObject({ method: "DELETE" });
  });
});

describe("quick analysis workspace", () => {
  it("is a separate store from the client workspace", async () => {
    const session = await import("../services/analysisSession");
    const { quickAnalysisSession } = await import("../services/quickWorkspace");
    session.setSessionField("urlInput", "https://x.com/client");
    quickAnalysisSession.setField("urlInput", "https://x.com/quick");
    expect(session.getSnapshot().urlInput).toBe("https://x.com/client");
    expect(quickAnalysisSession.getSnapshot().urlInput).toBe("https://x.com/quick");
  });
});
