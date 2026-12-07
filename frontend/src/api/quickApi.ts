// Quick Discovery & Analysis (backend/api/quick.py).
//
// A quick search is a one-day workspace with no client behind it: keywords
// in, the same discovery sweep a client gets, the same triage grid, the same
// analysis -- all stored apart from client data and deleted 24 hours after
// it was created (or when the analyst deletes it).
//
// Only the quick-search calls themselves live here. Everything inside a
// search -- reading cards, validating, deleting, coverage, analysis,
// screenshots, export -- is the normal discovery/analysis API pointed at the
// /quick mount: `quickDiscoveryApi` and `quickAnalysisApi` below are the very
// same clients the client pages use, built with a different prefix.
import { createAnalysisApi } from "./analysisApi";
import { createDiscoveryApi, type StartDiscoveryAccepted } from "./discoveryApi";
import { json, post, url } from "./httpClient";

export const QUICK_PREFIX = "/quick";

export const quickDiscoveryApi = createDiscoveryApi(QUICK_PREFIX);
export const quickAnalysisApi = createAnalysisApi(QUICK_PREFIX);

/** What to search and how much -- same meaning as on POST /discovery/jobs. */
export interface QuickSweepSettings {
  individual_keywords: string[];
  domain_keywords: string[];
  // Omitted = every platform that can be swept right now.
  platforms?: string[];
  max_seconds?: number;
  platform_limits_individual: Record<string, number>;
  platform_limits_domain: Record<string, number>;
  // people / pages / groups; empty = all three.
  facebook_tabs: string[];
}

export interface StartQuickSearchBody extends QuickSweepSettings {
  name?: string;
}

export type QuickDiscoveryStatus =
  | "" | "queued" | "running" | "done" | "cancelled" | "failed" | "interrupted";

export interface QuickSearch {
  // The search's id IS the group_id (discovery) and org_id (analysis) of
  // everything in it.
  id: string;
  name: string;
  individual_keywords: string[];
  domain_keywords: string[];
  platforms: string[] | null;
  max_results: number;
  max_seconds: number | null;
  platform_limits_individual: Record<string, number>;
  platform_limits_domain: Record<string, number>;
  platform_tab_limits: Record<string, Record<string, Record<string, number>>>;
  facebook_tabs: string[];
  created_at: string;
  expires_at: string;
  seconds_left: number;
  last_discovery_job_id: string;
  discovery_status: QuickDiscoveryStatus;
  last_analysis_job_id: string;
  counts: { profiles: number; analysed: number };
}

export interface QuickSearchCreated {
  search: QuickSearch;
  // The sweep that started, or null for an analysis-only search.
  discovery: StartDiscoveryAccepted | null;
}

export interface QuickSearchList {
  items: QuickSearch[];
  retention_hours: number;
}

const searchPath = (id: string) => `${QUICK_PREFIX}/searches/${encodeURIComponent(id)}`;

export const quickApi = {
  list: () => fetch(url(`${QUICK_PREFIX}/searches`)).then(json<QuickSearchList>),

  get: (id: string) =>
    fetch(url(searchPath(id))).then((res) => {
      // Gone for good: deleted, or its 24 hours are up. Marked so the page
      // can close it instead of retrying something that will never return.
      if (res.status === 404) {
        return res.json().catch(() => ({})).then((d: { detail?: string }) => {
          throw Object.assign(new Error(d?.detail || "This quick search no longer exists."), { notFound: true });
        });
      }
      return json<QuickSearch>(res);
    }),

  create: (body: StartQuickSearchBody) =>
    post(`${QUICK_PREFIX}/searches`, body).then(json<QuickSearchCreated>),

  // Another sweep inside the same search; its results join the ones it has.
  runDiscovery: (id: string, body: QuickSweepSettings) =>
    post(`${searchPath(id)}/discovery`, body).then(json<StartDiscoveryAccepted>),

  // Irreversible: stops its jobs and deletes everything it holds.
  remove: (id: string) =>
    fetch(url(searchPath(id)), { method: "DELETE" })
      .then(json<{ deleted: boolean; removed: Record<string, number> }>),
};
