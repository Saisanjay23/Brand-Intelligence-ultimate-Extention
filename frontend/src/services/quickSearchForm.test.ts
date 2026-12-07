/**
 * The Quick search form's rules. The ones that matter most: a typed limit is
 * never silently dropped (an analyst who capped a platform must get that cap
 * or an error), a keyword is never searched twice, and an empty platform
 * choice is refused rather than read as "everything".
 */
import { describe, expect, it } from "vitest";
import type { QuickSearch } from "../api/quickApi";
import {
  buildQuickRequest,
  emptyForm,
  formFromSearch,
  parseKeywords,
  secondsUntil,
  timeLeftLabel,
} from "./quickSearchForm";

const NAMES = { twitter: "X / Twitter", youtube: "YouTube", facebook: "Facebook" };

describe("parseKeywords", () => {
  it("splits lines and commas, collapses spaces, drops case-insensitive repeats", () => {
    expect(parseKeywords("Jane  Roe\njane roe, Acme ,\n\n acme corp ")).toEqual([
      "Jane Roe", "Acme", "acme corp",
    ]);
  });

  it("handles Windows line endings and an empty box", () => {
    expect(parseKeywords("a\r\nb")).toEqual(["a", "b"]);
    expect(parseKeywords("")).toEqual([]);
  });
});

describe("buildQuickRequest", () => {
  const base = () => ({ ...emptyForm(["twitter", "youtube", "facebook"]), individualText: "Jane Roe" });

  it("sends only the ticked platforms' limits, with blank and 0 meaning unlimited", () => {
    const form = {
      ...base(),
      platforms: ["twitter", "facebook"],
      individualCaps: { twitter: "25", youtube: "10", facebook: "0" },
      domainCaps: { twitter: "" },
    };
    const body = buildQuickRequest(form, NAMES);
    expect(body.platforms).toEqual(["twitter", "facebook"]);
    expect(body.platform_limits_individual).toEqual({ twitter: 25 });
    expect(body.platform_limits_domain).toEqual({});
    expect(body.individual_keywords).toEqual(["Jane Roe"]);
  });

  it("refuses a limit that is not a whole number, naming the platform", () => {
    const form = { ...base(), individualCaps: { twitter: "-5" } };
    expect(() => buildQuickRequest(form, NAMES)).toThrow(/X \/ Twitter person-name limit/);
  });

  it("refuses no keywords and no platforms -- unless it is an analysis-only search", () => {
    expect(() => buildQuickRequest({ ...base(), individualText: "" }, NAMES)).toThrow(/keyword/);
    expect(() => buildQuickRequest({ ...base(), platforms: [] }, NAMES)).toThrow(/platform/);
    const body = buildQuickRequest({ ...base(), individualText: "", platforms: [] }, NAMES, { requireKeywords: false });
    expect(body.individual_keywords).toEqual([]);
  });

  it("sends all three Facebook tabs as 'all', a subset as itself, none as an error", () => {
    expect(buildQuickRequest(base(), NAMES).facebook_tabs).toEqual([]);
    expect(buildQuickRequest({ ...base(), facebookTabs: ["pages"] }, NAMES).facebook_tabs).toEqual(["pages"]);
    expect(() => buildQuickRequest({ ...base(), facebookTabs: [] }, NAMES)).toThrow(/Facebook tab/);
  });

  it("turns the time budget into seconds and refuses nonsense", () => {
    expect(buildQuickRequest({ ...base(), minutes: "5" }, NAMES).max_seconds).toBe(300);
    expect(buildQuickRequest(base(), NAMES).max_seconds).toBeUndefined();
    expect(() => buildQuickRequest({ ...base(), minutes: "0" }, NAMES)).toThrow(/time budget/i);
  });
});

describe("formFromSearch", () => {
  it("puts a search's own settings back into the form for Search again", () => {
    const s = {
      name: "x", individual_keywords: ["Jane Roe"], domain_keywords: ["Acme"],
      platforms: null, platform_limits_individual: { twitter: 5 }, platform_limits_domain: {},
      facebook_tabs: ["pages"], max_seconds: 600,
    } as unknown as QuickSearch;
    const form = formFromSearch(s, ["twitter", "facebook"]);
    expect(form.platforms).toEqual(["twitter", "facebook"]);
    expect(form.individualCaps).toEqual({ twitter: "5" });
    expect(form.facebookTabs).toEqual(["pages"]);
    expect(form.minutes).toBe("10");
    expect(parseKeywords(form.domainText)).toEqual(["Acme"]);
  });
});

describe("time left", () => {
  it("reads plainly", () => {
    expect(timeLeftLabel(23 * 3600 + 5 * 60)).toBe("23h 05m left");
    expect(timeLeftLabel(12 * 60 + 30)).toBe("12m left");
    expect(timeLeftLabel(30)).toBe("under a minute left");
    expect(timeLeftLabel(0)).toBe("expired");
  });

  it("counts down from the expiry time", () => {
    const now = Date.parse("2026-12-07T10:00:00Z");
    expect(secondsUntil("2026-12-08T10:00:00Z", now)).toBe(86400);
    expect(secondsUntil("2026-12-07T09:00:00Z", now)).toBe(0);
    expect(secondsUntil("not a date", now)).toBe(0);
  });
});
