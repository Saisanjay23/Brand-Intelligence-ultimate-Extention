/**
 * The Quick search form's rules, kept out of the page so they can be tested
 * without rendering it (see quickSearchForm.test.ts).
 *
 * Limits are read with the SAME rules as a client's limits
 * (services/scrapeLimits.ts): a blank box or 0 means unlimited, and anything
 * else that is not a whole number is refused out loud, naming the box --
 * never quietly turned into "no cap".
 */
import type { QuickSearch, QuickSweepSettings, StartQuickSearchBody } from "../api/quickApi";
import { parseCapMap, parseSweepSeconds } from "./scrapeLimits";

export const FACEBOOK_TABS = ["people", "pages", "groups"] as const;
export type FacebookTab = (typeof FACEBOOK_TABS)[number];

export interface QuickFormState {
  name: string;
  individualText: string;
  domainText: string;
  // Which platforms to sweep. Empty is refused (see buildQuickRequest) --
  // an analyst who unticked everything did not mean "all of them".
  platforms: string[];
  individualCaps: Record<string, string>;
  domainCaps: Record<string, string>;
  facebookTabs: FacebookTab[];
  minutes: string;
}

export function emptyForm(platforms: string[]): QuickFormState {
  return {
    name: "",
    individualText: "",
    domainText: "",
    platforms: [...platforms],
    individualCaps: {},
    domainCaps: {},
    facebookTabs: [...FACEBOOK_TABS],
    minutes: "",
  };
}

/** A search's own settings, back into the form -- for "Run again". */
export function formFromSearch(s: QuickSearch, allPlatforms: string[]): QuickFormState {
  const caps = (m: Record<string, number>) =>
    Object.fromEntries(Object.entries(m || {}).map(([k, v]) => [k, v ? String(v) : ""]));
  return {
    name: s.name,
    individualText: s.individual_keywords.join("\n"),
    domainText: s.domain_keywords.join("\n"),
    platforms: s.platforms && s.platforms.length ? [...s.platforms] : [...allPlatforms],
    individualCaps: caps(s.platform_limits_individual),
    domainCaps: caps(s.platform_limits_domain),
    facebookTabs: (s.facebook_tabs.length ? s.facebook_tabs : [...FACEBOOK_TABS])
      .filter((t): t is FacebookTab => (FACEBOOK_TABS as readonly string[]).includes(t)),
    minutes: s.max_seconds ? String(Math.round(s.max_seconds / 60)) : "",
  };
}

/**
 * The keyword box -> clean terms. One per line OR comma-separated (analysts
 * paste both), whitespace collapsed, duplicates dropped ignoring case, order
 * kept. A brand name with a comma in it can be entered on its own line.
 */
export function parseKeywords(text: string): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const line of (text || "").split(/\r?\n/)) {
    const parts = line.includes(",") ? line.split(",") : [line];
    for (const raw of parts) {
      const term = raw.replace(/\s+/g, " ").trim();
      if (!term || seen.has(term.toLowerCase())) continue;
      seen.add(term.toLowerCase());
      out.push(term);
    }
  }
  return out;
}

/**
 * The form -> the request body. Throws an Error with a message an analyst
 * can act on when something is wrong. `requireKeywords` is false only for
 * the "analysis only" button, which makes an empty workspace on purpose.
 */
export function buildQuickRequest(
  form: QuickFormState,
  platformNames: Record<string, string>,
  { requireKeywords = true }: { requireKeywords?: boolean } = {},
): StartQuickSearchBody {
  const individual = parseKeywords(form.individualText);
  const domain = parseKeywords(form.domainText);
  if (requireKeywords && !individual.length && !domain.length) {
    throw new Error("Enter at least one keyword -- a person's name or a brand term.");
  }
  const tooLong = [...individual, ...domain].find((t) => t.length > 200);
  if (tooLong) throw new Error(`Keyword "${tooLong.slice(0, 40)}..." is longer than 200 characters.`);
  if (individual.length > 100 || domain.length > 100) {
    throw new Error("Up to 100 keywords of each type per quick search.");
  }
  if (requireKeywords && !form.platforms.length) {
    throw new Error("Pick at least one platform to search.");
  }
  if (requireKeywords && form.platforms.includes("facebook") && !form.facebookTabs.length) {
    throw new Error("Pick at least one Facebook tab (People, Pages or Groups), or untick Facebook.");
  }
  const label = (kind: string) => (p: string) => `${platformNames[p] || p} ${kind} limit`;
  // Only the ticked platforms' limits are sent: a cap typed for a platform
  // that is not being searched means nothing.
  const only = (caps: Record<string, string>) =>
    Object.fromEntries(Object.entries(caps).filter(([p]) => form.platforms.includes(p)));
  const settings: QuickSweepSettings = {
    individual_keywords: individual,
    domain_keywords: domain,
    platforms: form.platforms,
    platform_limits_individual: parseCapMap(only(form.individualCaps), label("person-name")),
    platform_limits_domain: parseCapMap(only(form.domainCaps), label("brand")),
    // All three ticked is the same as none named -- sent as "all".
    facebook_tabs: form.facebookTabs.length === FACEBOOK_TABS.length ? [] : [...form.facebookTabs],
  };
  const seconds = parseSweepSeconds(form.minutes);
  if (seconds !== undefined) settings.max_seconds = seconds;
  return { ...settings, name: form.name.trim() || undefined };
}

/** "23h 05m left", "12m left", "under a minute left", "expired". */
export function timeLeftLabel(secondsLeft: number): string {
  if (!Number.isFinite(secondsLeft) || secondsLeft <= 0) return "expired";
  if (secondsLeft < 60) return "under a minute left";
  const h = Math.floor(secondsLeft / 3600);
  const m = Math.floor((secondsLeft % 3600) / 60);
  return h > 0 ? `${h}h ${String(m).padStart(2, "0")}m left` : `${m}m left`;
}

/** Seconds until `expiresAt`, from the browser's clock. */
export function secondsUntil(expiresAt: string, now = Date.now()): number {
  const t = Date.parse(expiresAt);
  return Number.isFinite(t) ? Math.max(0, Math.floor((t - now) / 1000)) : 0;
}

/** Plain-English status for the search list. */
export function statusLabel(status: QuickSearch["discovery_status"]): string {
  switch (status) {
    case "": return "No sweep";
    case "queued": return "Starting";
    case "running": return "Searching";
    case "done": return "Done";
    case "cancelled": return "Stopped";
    case "failed": return "Failed";
    case "interrupted": return "Interrupted";
    default: return status;
  }
}
