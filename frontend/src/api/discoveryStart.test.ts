import { afterEach, describe, expect, it, vi } from "vitest";
import { discoveryApi } from "./discoveryApi";

const body = { group_id: "fixture", individual_keywords: ["sample"], domain_keywords: [] };
const accepted = { job_id: "first", poll_url: "/discovery/jobs/first", status: "queued" };
const success = () => new Response(JSON.stringify(accepted), { status: 202 });
afterEach(() => vi.unstubAllGlobals());

describe("Discover clicks", () => {
  it("replays a lost acknowledgement with the original key and serialized settings", async () => {
    const clicked = { ...body, individual_keywords: ["original"] };
    const fetchMock = vi.fn<typeof fetch>()
      .mockImplementationOnce(async () => {
        clicked.individual_keywords.push("edited");
        throw new TypeError("connection lost");
      })
      .mockResolvedValueOnce(success())
      .mockResolvedValueOnce(success());
    vi.stubGlobal("fetch", fetchMock);
    expect(await discoveryApi.startDiscovery(clicked)).toEqual(accepted);
    await discoveryApi.startDiscovery(clicked);
    const [original, replay, fresh] = fetchMock.mock.calls.map(([, options]) => options!);
    const key = (options: RequestInit) => new Headers(options.headers).get("Idempotency-Key");
    expect(key(original)).toMatch(/^[0-9a-f]{32}$/);
    expect(key(replay)).toBe(key(original));
    expect(replay.body).toBe(original.body);
    expect(JSON.parse(String(replay.body)).individual_keywords).toEqual(["original"]);
    expect(key(fresh)).not.toBe(key(original));
  });

  it("assigns different keys to simultaneous clicks with identical settings", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async () => success());
    vi.stubGlobal("fetch", fetchMock);
    await Promise.all([discoveryApi.startDiscovery(body), discoveryApi.startDiscovery(body)]);
    const keys = fetchMock.mock.calls.map(([, init]) => new Headers(init?.headers).get("Idempotency-Key"));
    expect(new Set(keys).size).toBe(2);
  });

  it("recovers the accepted click after a tab reload and gives the next click a new key", async () => {
    const paused = { job_id: accepted.job_id, status: "queued", resume_required: true, rev: "paused" };
    const fetchMock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(success())
      .mockResolvedValueOnce(new Response(JSON.stringify(paused)))
      .mockResolvedValueOnce(success())
      .mockResolvedValueOnce(new Response(JSON.stringify({ ...accepted, job_id: "second" }), { status: 202 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ...accepted, status: "done" })));
    vi.stubGlobal("fetch", fetchMock);
    await discoveryApi.startDiscovery(body);
    vi.resetModules();
    const { discoveryApi: reloaded } = await import("./discoveryApi");
    await reloaded.getJob(accepted.job_id);
    await reloaded.startDiscovery(body);
    const requests = fetchMock.mock.calls.map(([, options]) => options);
    expect(requests[2]).toEqual(requests[0]);
    expect(new Headers(requests[3]?.headers).get("Idempotency-Key"))
      .not.toBe(new Headers(requests[2]?.headers).get("Idempotency-Key"));
    await reloaded.getJob(accepted.job_id);
    expect(sessionStorage.getItem(`discovery-retry/${accepted.job_id}`)).toBeNull();
    expect(sessionStorage.getItem("discovery-retry/second")).toBeTruthy();
  });

  it("retries an interrupted success body only once", async () => {
    const fetchMock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response("{", { status: 202 }))
      .mockRejectedValueOnce(new TypeError("still offline"));
    vi.stubGlobal("fetch", fetchMock);
    await expect(discoveryApi.startDiscovery(body)).rejects.toThrow("still offline");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("surfaces an HTTP rejection without replaying it", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify({ detail: "different settings" }), { status: 409 }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(discoveryApi.startDiscovery(body)).rejects.toThrow("different settings");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("retries a 503 with the same click and stops after a second 503", async () => {
    const unavailable = () => new Response(JSON.stringify({detail: "retry saved job"}), {status: 503});
    const mock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(unavailable()).mockResolvedValueOnce(success())
      .mockResolvedValueOnce(unavailable()).mockResolvedValueOnce(unavailable());
    vi.stubGlobal("fetch", mock);
    expect(await discoveryApi.startDiscovery(body)).toEqual(accepted);
    await expect(discoveryApi.startDiscovery(body)).rejects.toThrow("retry saved job");
    const requests = mock.mock.calls.map(([, request]) => request);
    expect(requests).toHaveLength(4);
    expect(requests[0]).toEqual(requests[1]);
    expect(requests[2]).toEqual(requests[3]);
    expect(requests[0]).not.toEqual(requests[2]);
  });
});
