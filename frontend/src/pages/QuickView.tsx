// Quick Discovery & Analysis -- the whole tool with no client.
//
// An analyst types keywords, picks platforms and per-platform limits, and
// presses Start. No client record, no saved keyword groups. What comes back
// is the SAME triage grid and the SAME analysis workspace a client gets
// (DiscoveryProfileGrid, AnalysisView), pointed at the /quick mount of the
// API instead of the client one -- so every feature they have, a quick
// search has: filters, validate/reject, mark original, copy URLs, export,
// analyse validated, paste URLs, screenshots, risk scoring.
//
// Everything a quick search holds is stored apart from client data and is
// deleted 24 hours after the search was created, or sooner when the analyst
// deletes it (backend/api/quick.py, services/quick_cleanup.py).
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import toast from "react-hot-toast";
import { AnalysisApiContext, DiscoveryApiContext } from "../api/apiScope";
import type { StartDiscoveryAccepted } from "../api/discoveryApi";
import {
  quickAnalysisApi,
  quickApi,
  quickDiscoveryApi,
  type QuickSearch,
  type StartQuickSearchBody,
} from "../api/quickApi";
import type { PlatformState } from "../api/types";
import { AnalyseIcon, ClockIcon, DiscoverIcon, PlusIcon, RefreshIcon, TrashIcon, ZapIcon } from "../components/AppIcons";
import { DiscoveryProfileGrid } from "../components/DiscoveryProfileGrid";
import { PlatformIcon } from "../components/PlatformIcon";
import { useDiscoveryJobPoll } from "../hooks/useDiscoveryJobPoll";
import { useRefreshOnFocus } from "../hooks/useRefreshOnFocus";
import { AnalysisSessionContext } from "../services/analysisSession";
import {
  FACEBOOK_TABS,
  buildQuickRequest,
  emptyForm,
  formFromSearch,
  secondsUntil,
  statusLabel,
  timeLeftLabel,
  type FacebookTab,
  type QuickFormState,
} from "../services/quickSearchForm";
import { quickAnalysisSession } from "../services/quickWorkspace";
import { confirmAction } from "../utils/confirmAction";
import { AnalysisView } from "./AnalysisView";
import { DiscoveryBannerBox } from "./LiveResultsView";

interface Props {
  platforms: PlatformState[];
  platformsLoaded: boolean;
  platformsError: string;
  /** A finished sweep can change session health; App re-reads it. */
  onPlatformStateChanged: () => void;
}

type Phase = "discovery" | "analysis";

// Remembered across tab switches (this page is unmounted when the analyst
// leaves it) and across a reload, so coming back lands on the same search.
const OPEN_KEY = "quick.openSearch";
const phaseBySearch = new Map<string, Phase>();
// The analysis job a search last started, so returning to its Analysis
// phase re-attaches to it rather than showing an empty paste box.
const analysisJobBySearch = new Map<string, string>();

const LIST_REFRESH_MS = 30_000;
// The analysis endpoint takes at most this many URLs per job.
const MAX_ANALYSIS_URLS = 500;

const STATUS_COLOR: Record<string, string> = {
  "": "var(--text-dim)",
  queued: "var(--purple, #9A50E9)",
  running: "var(--purple, #9A50E9)",
  done: "var(--success)",
  cancelled: "var(--warn-yellow)",
  failed: "var(--danger)",
  interrupted: "var(--warn-yellow)",
};

function readOpen(): string | null {
  try {
    return localStorage.getItem(OPEN_KEY);
  } catch {
    return null;
  }
}

function writeOpen(id: string | null): void {
  try {
    if (id) localStorage.setItem(OPEN_KEY, id);
    else localStorage.removeItem(OPEN_KEY);
  } catch {
    /* Remembering the open search is a convenience; nothing depends on it. */
  }
}

function skippedNote(acc: StartDiscoveryAccepted | null | undefined): void {
  if (!acc?.skipped?.length) return;
  // Named, never silent: a platform that will not be searched says why.
  toast(
    `Not searched: ${acc.skipped.map((s) => `${s.value} (${s.reason})`).join(", ")}`,
    { icon: "⚠️", duration: 10000 },
  );
}

// ------------------------------------------------------------------ the form

function QuickSearchForm({
  platforms,
  platformsLoaded,
  platformsError,
  initial,
  mode,
  busy,
  onSubmit,
  onCancel,
}: {
  platforms: PlatformState[];
  platformsLoaded: boolean;
  platformsError: string;
  initial: QuickFormState;
  mode: "create" | "rerun";
  busy: boolean;
  onSubmit: (body: StartQuickSearchBody, analysisOnly: boolean) => void;
  onCancel?: () => void;
}) {
  const [form, setForm] = useState<QuickFormState>(initial);
  const [allCap, setAllCap] = useState("");
  // The platform list can arrive after the form is on screen. Until the
  // analyst ticks or unticks one themselves, follow the default selection --
  // without touching anything else they may already have typed.
  const [platformsTouched, setPlatformsTouched] = useState(false);
  const initialPlatforms = initial.platforms.join(",");
  useEffect(() => {
    if (!platformsTouched) setForm((f) => ({ ...f, platforms: initialPlatforms ? initialPlatforms.split(",") : [] }));
  }, [initialPlatforms, platformsTouched]);
  const set = <K extends keyof QuickFormState>(key: K, value: QuickFormState[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const names = useMemo(() => Object.fromEntries(platforms.map((p) => [p.platform, p.name])), [platforms]);

  const togglePlatform = (p: string) => {
    setPlatformsTouched(true);
    set("platforms", form.platforms.includes(p) ? form.platforms.filter((x) => x !== p) : [...form.platforms, p]);
  };
  const toggleTab = (t: FacebookTab) =>
    set("facebookTabs", form.facebookTabs.includes(t) ? form.facebookTabs.filter((x) => x !== t) : [...form.facebookTabs, t]);
  const applyToAll = (which: "individualCaps" | "domainCaps") => {
    const next = { ...form[which] };
    for (const p of form.platforms) next[p] = allCap.trim();
    set(which, next);
  };

  const submit = (analysisOnly: boolean) => {
    try {
      onSubmit(buildQuickRequest(form, names, { requireKeywords: !analysisOnly }), analysisOnly);
    } catch (e) {
      toast.error((e as Error).message);
    }
  };

  const fbOn = form.platforms.includes("facebook");

  return (
    <div className="dashboard-card-box" style={{ padding: "18px 20px", marginTop: "12px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: "8px", marginBottom: "4px" }}>
        <ZapIcon size={16} color="var(--purple, #9A50E9)" />
        <span style={{ fontWeight: 700, fontSize: "14px" }}>
          {mode === "create" ? "New quick search" : "Search again in this quick search"}
        </span>
      </div>
      <div style={{ fontSize: "12px", color: "var(--text-dim)", marginBottom: "14px" }}>
        {mode === "create"
          ? "No client needed. Type the keywords, pick platforms and limits, and start. Results are kept for 24 hours."
          : "New results are added to this search. Profiles it already holds are updated, not duplicated."}
      </div>

      {mode === "create" && (
        <label style={{ display: "block", marginBottom: "12px" }}>
          <span className="field-label" style={{ fontSize: "12px", fontWeight: 600 }}>Name (optional)</span>
          <input
            className="client-select-input"
            value={form.name}
            maxLength={120}
            onChange={(e) => set("name", e.target.value)}
            placeholder="e.g. Acme impersonation check -- defaults to the keywords"
            style={{ width: "100%", marginTop: "4px" }}
            disabled={busy}
          />
        </label>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))", gap: "12px", marginBottom: "14px" }}>
        <label>
          <span style={{ fontSize: "12px", fontWeight: 600 }}>Person / executive names</span>
          <textarea
            className="client-select-input"
            value={form.individualText}
            onChange={(e) => set("individualText", e.target.value)}
            placeholder={"One per line, or separated by commas\nJane Roe\nJohn Smith"}
            rows={4}
            style={{ width: "100%", marginTop: "4px", resize: "vertical", fontFamily: "inherit" }}
            disabled={busy}
          />
        </label>
        <label>
          <span style={{ fontSize: "12px", fontWeight: 600 }}>Brand / domain terms</span>
          <textarea
            className="client-select-input"
            value={form.domainText}
            onChange={(e) => set("domainText", e.target.value)}
            placeholder={"One per line, or separated by commas\nAcme\nacmecorp official"}
            rows={4}
            style={{ width: "100%", marginTop: "4px", resize: "vertical", fontFamily: "inherit" }}
            disabled={busy}
          />
        </label>
      </div>

      <div className="platform-limits-table-card">
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "8px" }}>
          <div>
            <div style={{ fontSize: "13px", fontWeight: 700 }}>Platforms and limits</div>
            <div style={{ fontSize: "12px", color: "var(--text-dim)", marginTop: "2px" }}>
              Limit = most results per keyword on that platform. Empty or 0 means unlimited.
            </div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
            <span style={{ fontSize: "12px", color: "var(--text-dim)" }}>Same limit for all ticked:</span>
            <input
              type="number"
              min={0}
              className="limits-num-input"
              value={allCap}
              onChange={(e) => setAllCap(e.target.value)}
              placeholder="e.g. 50"
              style={{ width: "90px" }}
              disabled={busy}
              aria-label="Limit to apply to every ticked platform"
            />
            <button type="button" className="btn btn-secondary" onClick={() => applyToAll("individualCaps")} disabled={busy}>
              Apply to names
            </button>
            <button type="button" className="btn btn-secondary" onClick={() => applyToAll("domainCaps")} disabled={busy}>
              Apply to brands
            </button>
          </div>
        </div>

        {!platformsLoaded && !platformsError && (
          <div style={{ fontSize: "12px", color: "var(--text-dim)", padding: "10px 0" }}>Loading platforms…</div>
        )}
        {platformsError && (
          <div role="alert" style={{ fontSize: "12px", color: "var(--danger)", padding: "10px 0" }}>
            Could not load platforms: {platformsError}
          </div>
        )}
        {platformsLoaded && !platforms.length && (
          <div role="alert" style={{ fontSize: "12px", color: "var(--warn-yellow)", padding: "10px 0" }}>
            No platform can be searched right now. Check Admin → Sessions.
          </div>
        )}

        {platforms.length > 0 && (
          <table className="platform-limits-modern-table">
            <thead>
              <tr>
                <th style={{ width: "40%" }}>Platform</th>
                <th style={{ width: "30%" }}>Person-name limit</th>
                <th style={{ width: "30%" }}>Brand limit</th>
              </tr>
            </thead>
            <tbody>
              {platforms.map((p) => {
                const on = form.platforms.includes(p.platform);
                return (
                  <tr key={p.platform} className="limits-table-row" style={{ opacity: on ? 1 : 0.55 }}>
                    <td>
                      <label style={{ display: "flex", alignItems: "center", gap: "8px", fontWeight: 600, fontSize: "13px", cursor: "pointer" }}>
                        <input type="checkbox" checked={on} onChange={() => togglePlatform(p.platform)} disabled={busy} />
                        <PlatformIcon platform={p.platform} size={18} />
                        <span>{p.name}</span>
                        <span
                          className="rail-pill"
                          title={p.session_state === "ready" ? "Ready to search" : "This platform may be skipped -- the reason is shown when the search starts"}
                          style={{ color: p.session_state === "ready" ? "var(--success)" : "var(--warn-yellow)", fontSize: "10.5px" }}
                        >
                          {p.session_state}
                        </span>
                      </label>
                    </td>
                    <td>
                      <input
                        type="number"
                        min={0}
                        className="limits-num-input"
                        value={form.individualCaps[p.platform] ?? ""}
                        onChange={(e) => set("individualCaps", { ...form.individualCaps, [p.platform]: e.target.value })}
                        placeholder="∞ Unlimited"
                        disabled={busy || !on}
                        aria-label={`${p.name} person-name limit`}
                      />
                    </td>
                    <td>
                      <input
                        type="number"
                        min={0}
                        className="limits-num-input"
                        value={form.domainCaps[p.platform] ?? ""}
                        onChange={(e) => set("domainCaps", { ...form.domainCaps, [p.platform]: e.target.value })}
                        placeholder="∞ Unlimited"
                        disabled={busy || !on}
                        aria-label={`${p.name} brand limit`}
                      />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}

        {fbOn && (
          <div style={{ display: "flex", alignItems: "center", gap: "12px", fontSize: "12px", marginTop: "8px", flexWrap: "wrap" }}>
            <span style={{ color: "var(--text-dim)" }}>Facebook tabs to search:</span>
            {FACEBOOK_TABS.map((t) => (
              <label key={t} style={{ display: "inline-flex", alignItems: "center", gap: "4px", cursor: "pointer", textTransform: "capitalize" }}>
                <input type="checkbox" checked={form.facebookTabs.includes(t)} onChange={() => toggleTab(t)} disabled={busy} />
                {t}
              </label>
            ))}
          </div>
        )}

        <div style={{ display: "flex", alignItems: "center", gap: "8px", fontSize: "12px", marginTop: "10px", flexWrap: "wrap" }}>
          <span style={{ color: "var(--text-dim)" }}>Time budget per sweep (minutes, optional):</span>
          <input
            type="number"
            min={1}
            max={1440}
            className="limits-num-input"
            value={form.minutes}
            onChange={(e) => set("minutes", e.target.value)}
            placeholder="default"
            style={{ width: "100px" }}
            disabled={busy}
            aria-label="Time budget in minutes"
          />
        </div>
      </div>

      <div style={{ display: "flex", gap: "10px", marginTop: "16px", flexWrap: "wrap" }}>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => submit(false)}
          disabled={busy || !platforms.length}
          style={{ display: "inline-flex", alignItems: "center", gap: "8px", padding: "8px 18px" }}
        >
          <DiscoverIcon size={14} color="#fff" /> {busy ? "Starting…" : "Start Quick Discovery"}
        </button>
        {mode === "create" && (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => submit(true)}
            disabled={busy}
            title="Make an empty quick search to paste profile URLs into Quick Analysis"
            style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}
          >
            <AnalyseIcon size={13} /> Analysis only (paste URLs)
          </button>
        )}
        {onCancel && (
          <button type="button" className="btn btn-secondary" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
        )}
      </div>
    </div>
  );
}

// ----------------------------------------------------------- one open search

function QuickSearchPanel({
  search,
  platforms,
  platformsLoaded,
  platformsError,
  startedJobId,
  onStartedFollowed,
  onChanged,
  onDeleted,
  onPlatformStateChanged,
}: {
  search: QuickSearch;
  platforms: PlatformState[];
  platformsLoaded: boolean;
  platformsError: string;
  /** A sweep the page just started for this search, to follow at once. */
  startedJobId: string | null;
  onStartedFollowed: () => void;
  onChanged: () => void;
  onDeleted: (id: string) => void;
  onPlatformStateChanged: () => void;
}) {
  const sid = search.id;
  const [phase, setPhaseState] = useState<Phase>(phaseBySearch.get(sid) ?? "discovery");
  const setPhase = (p: Phase) => {
    phaseBySearch.set(sid, p);
    setPhaseState(p);
  };
  const [platform, setPlatform] = useState("");
  const [refreshKey, setRefreshKey] = useState(0);
  const [liveKey, setLiveKey] = useState(0);
  const [counts, setCounts] = useState<Record<string, number | null>>({});
  const [rerunOpen, setRerunOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [sending, setSending] = useState(false);
  const [analysisJobId, setAnalysisJobId] = useState<string | null>(analysisJobBySearch.get(sid) ?? null);

  const poll = useDiscoveryJobPoll(
    () => {
      setRefreshKey((k) => k + 1);
      onChanged();
      onPlatformStateChanged();
    },
    () => setLiveKey((k) => k + 1),
    quickDiscoveryApi,
  );
  const { watch } = poll;
  // The sweep this panel is already following. Each sweep is followed ONCE:
  // following a finished one again would repeat its "finished" message.
  const following = useRef("");
  const follow = useCallback((jobId: string) => {
    if (!jobId || following.current === jobId) return;
    following.current = jobId;
    watch(jobId);
  }, [watch]);

  // Follow the sweep that is running for this search: the one the page just
  // started, or -- after a reload or a tab switch -- the one the server says
  // is still live.
  const live = search.discovery_status === "running" || search.discovery_status === "queued";
  useEffect(() => {
    if (startedJobId) {
      follow(startedJobId);
      onStartedFollowed();
    } else if (live) {
      follow(search.last_discovery_job_id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [startedJobId, live, search.last_discovery_job_id, follow]);

  // Per-platform result counts for the filter chips. null = could not be
  // read, shown as "?" -- never as 0, which would be a false "nothing".
  const scope = useMemo(() => {
    const ids = search.platforms && search.platforms.length ? search.platforms : platforms.map((p) => p.platform);
    return ids.map((id) => ({ id, name: platforms.find((p) => p.platform === id)?.name || id }));
  }, [search.platforms, platforms]);
  useEffect(() => {
    let cancelled = false;
    void Promise.all(
      scope.map((p) =>
        quickDiscoveryApi
          .listProfiles({ group_id: sid, platform: p.id, limit: 1 })
          .then((r) => [p.id, r.total] as const)
          .catch(() => [p.id, null] as const),
      ),
    ).then((pairs) => {
      if (!cancelled) setCounts(Object.fromEntries(pairs));
    });
    return () => {
      cancelled = true;
    };
  }, [sid, scope, refreshKey, liveKey]);
  const knownTotal = Object.values(counts).every((v) => v !== null)
    ? Object.values(counts).reduce<number>((a, v) => a + (v ?? 0), 0)
    : null;

  const rerun = async (body: StartQuickSearchBody) => {
    setBusy(true);
    try {
      const { name: _ignored, ...settings } = body;
      const acc = await quickApi.runDiscovery(sid, settings);
      toast.success("Quick Discovery started");
      skippedNote(acc);
      setRerunOpen(false);
      setPhase("discovery");
      follow(acc.job_id);
      onChanged();
    } catch (e) {
      toast.error((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    const ok = await confirmAction(
      `Delete "${search.name}" now? Every profile found, every validation and every analysis ` +
        "result in it is deleted permanently. This cannot be undone.",
    );
    if (!ok) return;
    setDeleting(true);
    try {
      const res = await quickApi.remove(sid);
      const n = Object.entries(res.removed)
        .filter(([k]) => k !== "jobs_stopped")
        .reduce((a, [, v]) => a + v, 0);
      toast.success(`Quick search deleted (${n} stored item${n === 1 ? "" : "s"} removed)`);
      onDeleted(sid);
    } catch (e) {
      toast.error(`Could not delete: ${(e as Error).message}`);
      setDeleting(false);
    }
  };

  // "Analysis also takes the validated profile URLs": read every validated
  // card of this search and drop the URLs into Quick Analysis's paste box,
  // where the analyst can review them and press Analyze. (The grid's own
  // "Analyse Validated" button starts it straight away instead.)
  const sendValidated = async () => {
    setSending(true);
    try {
      const urls: string[] = [];
      let offset = 0;
      let total = 0;
      for (;;) {
        const page = await quickDiscoveryApi.listProfiles({
          group_id: sid, status: "validated", limit: 200, offset,
          platform: platform || undefined,
        });
        total = page.total;
        urls.push(...page.items.map((p) => p.url).filter(Boolean));
        offset += page.items.length;
        if (!page.items.length || offset >= page.total) break;
      }
      if (!urls.length) {
        toast("No validated profiles yet -- validate some cards first.", { icon: "ℹ️" });
        return;
      }
      const unique = Array.from(new Set(urls));
      const batch = unique.slice(0, MAX_ANALYSIS_URLS);
      quickAnalysisSession.setField("urlInput", batch.join("\n"));
      setPhase("analysis");
      toast.success(`${batch.length} validated URL${batch.length === 1 ? "" : "s"} put in the Analysis box -- press Analyze to start.`);
      if (unique.length > batch.length) {
        toast(`${unique.length - batch.length} more were left out: one analysis takes at most ${MAX_ANALYSIS_URLS} URLs.`,
          { icon: "⚠️", duration: 10000 });
      } else if (total > urls.length) {
        toast(`${total - urls.length} validated profile(s) have no URL and were left out.`, { icon: "⚠️" });
      }
    } catch (e) {
      toast.error(`Could not read validated profiles: ${(e as Error).message}`);
    } finally {
      setSending(false);
    }
  };

  const onAnalyseStarted = useCallback((jobId: string) => {
    analysisJobBySearch.set(sid, jobId);
    setAnalysisJobId(jobId);
    setPhase("analysis");
    onChanged();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sid, onChanged]);

  const left = secondsUntil(search.expires_at);
  const keywords = [...search.individual_keywords, ...search.domain_keywords];
  const allPlatformIds = platforms.map((p) => p.platform);

  return (
    <div style={{ marginTop: "16px" }}>
      <div className="dashboard-card-box" style={{ padding: "16px 20px" }}>
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: "12px", flexWrap: "wrap" }}>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: "16px", fontWeight: 700, overflowWrap: "anywhere" }}>{search.name}</div>
            <div style={{ display: "flex", gap: "6px", flexWrap: "wrap", marginTop: "6px" }}>
              {keywords.length ? keywords.map((k) => (
                <span key={k} className="card-keyword-tag">🔑 {k}</span>
              )) : (
                <span style={{ fontSize: "12px", color: "var(--text-dim)" }}>No keywords -- analysis only</span>
              )}
            </div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
            <span
              className="rail-pill"
              title={`Deleted automatically at ${new Date(search.expires_at).toLocaleString()}`}
              style={{ display: "inline-flex", alignItems: "center", gap: "4px", color: left < 3600 ? "var(--warn-yellow)" : "var(--text-dim)" }}
            >
              <ClockIcon size={12} /> Deletes in {timeLeftLabel(left).replace(" left", "")}
            </span>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => setRerunOpen((v) => !v)}
              disabled={poll.running || deleting}
              title={poll.running ? "A sweep is already running in this search" : "Run another sweep in this search"}
              style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}
            >
              <RefreshIcon size={12} /> {rerunOpen ? "Close" : "Search again"}
            </button>
            <button
              type="button"
              className="btn btn-danger"
              onClick={() => void remove()}
              disabled={deleting}
              style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}
            >
              <TrashIcon size={12} /> {deleting ? "Deleting…" : "Delete"}
            </button>
          </div>
        </div>
        {!poll.job && search.discovery_status === "interrupted" && (
          <div role="alert" style={{ fontSize: "12px", color: "var(--warn-yellow)", marginTop: "10px" }}>
            The last sweep was interrupted (the server restarted while it ran). What it found before then is
            below. Use “Search again” to finish it.
          </div>
        )}
        {!poll.job && (search.discovery_status === "failed" || search.discovery_status === "cancelled") && (
          <div role="alert" style={{ fontSize: "12px", color: STATUS_COLOR[search.discovery_status], marginTop: "10px" }}>
            The last sweep {search.discovery_status === "failed" ? "failed" : "was stopped"}. What it found before
            then is below.
          </div>
        )}
      </div>

      {rerunOpen && (
        <QuickSearchForm
          platforms={platforms}
          platformsLoaded={platformsLoaded}
          platformsError={platformsError}
          initial={formFromSearch(search, allPlatformIds)}
          mode="rerun"
          busy={busy}
          onSubmit={(body) => void rerun(body)}
          onCancel={() => setRerunOpen(false)}
        />
      )}

      {poll.job && (
        <DiscoveryBannerBox
          job={poll.job}
          lost={poll.lost}
          running={poll.running}
          cancelling={poll.cancelling}
          onCancel={() => void poll.cancel()}
        />
      )}

      <div className="platform-rail-grid" style={{ gridTemplateColumns: "repeat(2, 1fr)", margin: "16px 0" }}>
        {(["discovery", "analysis"] as const).map((ph) => (
          <button
            type="button"
            key={ph}
            aria-pressed={phase === ph}
            className={`platform-rail-item ${phase === ph ? "active" : ""}`}
            style={{ height: "auto", textAlign: "left", font: "inherit", color: "inherit" }}
            onClick={() => setPhase(ph)}
          >
            <div className="rail-card-head">
              <span style={{ display: "flex", alignItems: "center" }}>
                {ph === "discovery" ? <DiscoverIcon size={16} color="var(--purple, #9A50E9)" /> : <AnalyseIcon size={16} color="var(--purple, #9A50E9)" />}
              </span>
              <span style={{ fontSize: "12px", fontWeight: 500 }}>
                {ph === "discovery"
                  ? `Quick Discovery${knownTotal !== null ? ` (${knownTotal})` : ""}`
                  : `Quick Analysis (${search.counts.analysed})`}
              </span>
            </div>
          </button>
        ))}
      </div>

      {phase === "discovery" && (
        <>
          <div style={{ display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "center" }}>
            <button
              type="button"
              className={`rail-pill ${platform === "" ? "active" : ""}`}
              onClick={() => setPlatform("")}
              style={{ cursor: "pointer", fontWeight: platform === "" ? 700 : 400, border: platform === "" ? "1px solid var(--purple, #9A50E9)" : undefined }}
            >
              All platforms {knownTotal !== null ? `(${knownTotal})` : "(?)"}
            </button>
            {scope.map((p) => {
              const c = counts[p.id];
              return (
                <button
                  type="button"
                  key={p.id}
                  className="rail-pill"
                  onClick={() => setPlatform((prev) => (prev === p.id ? "" : p.id))}
                  style={{
                    cursor: "pointer", display: "inline-flex", alignItems: "center", gap: "5px",
                    fontWeight: platform === p.id ? 700 : 400,
                    border: platform === p.id ? "1px solid var(--purple, #9A50E9)" : undefined,
                  }}
                >
                  <PlatformIcon platform={p.id} size={13} /> {p.name} ({c === null ? "?" : (c ?? "…")})
                </button>
              );
            })}
            <span style={{ flex: 1 }} />
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => void sendValidated()}
              disabled={sending}
              title="Put every validated profile URL (of the selected platform) into the Quick Analysis box"
              style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}
            >
              <AnalyseIcon size={13} /> {sending ? "Reading…" : "Send validated URLs to Analysis"}
            </button>
          </div>
          <DiscoveryApiContext.Provider value={quickDiscoveryApi}>
            <DiscoveryProfileGrid
              groupId={sid}
              platform={platform || undefined}
              refreshKey={refreshKey}
              liveKey={liveKey}
              onAnalyseStarted={onAnalyseStarted}
            />
          </DiscoveryApiContext.Provider>
        </>
      )}

      {phase === "analysis" && (
        <AnalysisApiContext.Provider value={quickAnalysisApi}>
          <AnalysisSessionContext.Provider value={quickAnalysisSession}>
            <AnalysisView clientId={sid} resumeJobId={analysisJobId} />
          </AnalysisSessionContext.Provider>
        </AnalysisApiContext.Provider>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ the page

export function QuickView({ platforms, platformsLoaded, platformsError, onPlatformStateChanged }: Props) {
  const [searches, setSearches] = useState<QuickSearch[] | null>(null);
  const [listError, setListError] = useState("");
  const [openId, setOpenIdState] = useState<string | null>(() => readOpen());
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [startedJob, setStartedJob] = useState<{ id: string; job: string } | null>(null);
  const [, setTick] = useState(0);

  const setOpenId = (id: string | null) => {
    writeOpen(id);
    setOpenIdState(id);
  };

  // Only platforms that have a discovery phase can be searched.
  const searchable = useMemo(() => platforms.filter((p) => p.enabled && p.can_discover), [platforms]);
  const defaultPlatforms = useMemo(() => {
    const ready = searchable.filter((p) => p.session_state === "ready").map((p) => p.platform);
    // Nothing ready: tick them all, so each one comes back named with the
    // reason it was skipped rather than the form silently searching nothing.
    return ready.length ? ready : searchable.map((p) => p.platform);
  }, [searchable]);

  const load = useCallback(async () => {
    try {
      const res = await quickApi.list();
      setSearches(res.items);
      setListError("");
    } catch (e) {
      // Kept on screen, not just toasted: an empty list after a failed load
      // would read as "no quick searches", which is not what happened.
      setListError((e as Error).message || "Could not load quick searches");
    }
  }, []);

  useEffect(() => {
    void load();
    const t = window.setInterval(() => void load(), LIST_REFRESH_MS);
    // The countdowns tick between list refreshes too.
    const c = window.setInterval(() => setTick((n) => n + 1), 30_000);
    return () => {
      window.clearInterval(t);
      window.clearInterval(c);
    };
  }, [load]);
  useRefreshOnFocus(() => void load());

  const open = searches?.find((s) => s.id === openId) ?? null;
  // The New form shows when asked for, and on its own when there is
  // nothing else to show yet.
  const formShown = creating || (searches !== null && searches.length === 0 && !listError);

  // The open search vanished from a SUCCESSFUL list read: it expired, or was
  // deleted (perhaps from another tab). Close it and say so.
  useEffect(() => {
    if (searches && openId && !open) {
      setOpenId(null);
      toast("That quick search no longer exists -- it was deleted, or its 24 hours are up.", { icon: "ℹ️" });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searches, openId, open]);

  const create = async (body: StartQuickSearchBody, analysisOnly: boolean) => {
    setBusy(true);
    try {
      const payload: StartQuickSearchBody = analysisOnly
        ? { ...body, individual_keywords: [], domain_keywords: [] }
        : body;
      const res = await quickApi.create(payload);
      setSearches((prev) => [res.search, ...(prev ?? []).filter((s) => s.id !== res.search.id)]);
      setCreating(false);
      setOpenId(res.search.id);
      if (res.discovery) {
        setStartedJob({ id: res.search.id, job: res.discovery.job_id });
        phaseBySearch.set(res.search.id, "discovery");
        toast.success("Quick Discovery started");
        skippedNote(res.discovery);
      } else {
        phaseBySearch.set(res.search.id, "analysis");
        toast.success("Quick search ready -- paste profile URLs into Quick Analysis.");
      }
    } catch (e) {
      toast.error((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const onDeleted = (id: string) => {
    // Drop anything the analysis workspace still holds for the deleted
    // search, so its rows cannot linger on screen.
    if (quickAnalysisSession.getSnapshot().orgId === id) {
      quickAnalysisSession.clearSession();
      quickAnalysisSession.setField("saved", []);
      quickAnalysisSession.setField("selected", []);
    }
    phaseBySearch.delete(id);
    analysisJobBySearch.delete(id);
    setSearches((prev) => (prev ?? []).filter((s) => s.id !== id));
    if (openId === id) setOpenId(null);
    void load();
  };

  return (
    <div style={{ animation: "fadeUp 0.4s ease" }}>
      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: "12px", flexWrap: "wrap" }}>
        <div>
          <h2 style={{ fontSize: "18px", fontWeight: 700, marginBottom: "4px", display: "flex", alignItems: "center", gap: "8px" }}>
            <ZapIcon size={18} color="var(--purple, #9A50E9)" /> Quick Discovery &amp; Analysis
          </h2>
          <div style={{ fontSize: "12px", color: "var(--text-dim)" }}>
            No client needed. Everything in a quick search is kept separately from client data and is deleted
            automatically 24 hours after it was created -- or right away when you delete it.
          </div>
        </div>
        {!formShown && (
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => setCreating(true)}
            style={{ display: "inline-flex", alignItems: "center", gap: "6px", padding: "8px 16px" }}
          >
            <PlusIcon size={14} color="#fff" /> New quick search
          </button>
        )}
      </div>

      {listError && (
        <div role="alert" style={{ fontSize: "12px", color: "var(--danger)", marginTop: "12px", display: "flex", gap: "10px", alignItems: "center" }}>
          Could not load quick searches: {listError}
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>Retry</button>
        </div>
      )}

      {formShown && (
        <QuickSearchForm
          platforms={searchable}
          platformsLoaded={platformsLoaded}
          platformsError={platformsError}
          initial={emptyForm(defaultPlatforms)}
          mode="create"
          busy={busy}
          onSubmit={(body, analysisOnly) => void create(body, analysisOnly)}
          onCancel={searches && searches.length ? () => setCreating(false) : undefined}
        />
      )}

      {searches === null && !listError && (
        <div style={{ fontSize: "12px", color: "var(--text-dim)", marginTop: "16px" }}>Loading quick searches…</div>
      )}

      {searches !== null && searches.length > 0 && (
        <div style={{ display: "flex", gap: "10px", flexWrap: "wrap", marginTop: "16px" }}>
          {searches.map((s) => {
            const active = s.id === openId;
            const left = secondsUntil(s.expires_at);
            return (
              <button
                type="button"
                key={s.id}
                onClick={() => setOpenId(active ? null : s.id)}
                className={`platform-rail-item ${active ? "active" : ""}`}
                style={{ height: "auto", minWidth: "220px", maxWidth: "320px", textAlign: "left", font: "inherit", color: "inherit", padding: "10px 12px" }}
                title={active ? "Click to close" : "Open this quick search"}
              >
                <div style={{ fontWeight: 700, fontSize: "13px", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {s.name}
                </div>
                <div style={{ display: "flex", gap: "8px", fontSize: "11px", marginTop: "6px", flexWrap: "wrap", alignItems: "center" }}>
                  <span style={{ color: STATUS_COLOR[s.discovery_status] ?? "var(--text-dim)", fontWeight: 700 }}>
                    {statusLabel(s.discovery_status)}
                  </span>
                  <span style={{ color: "var(--text-dim)" }}>{s.counts.profiles} found</span>
                  <span style={{ color: "var(--text-dim)" }}>{s.counts.analysed} analysed</span>
                  <span style={{ color: left < 3600 ? "var(--warn-yellow)" : "var(--text-dim)", marginLeft: "auto" }}>
                    {timeLeftLabel(left)}
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {open && (
        <QuickSearchPanel
          key={open.id}
          search={open}
          platforms={searchable}
          platformsLoaded={platformsLoaded}
          platformsError={platformsError}
          startedJobId={startedJob && startedJob.id === open.id ? startedJob.job : null}
          onStartedFollowed={() => setStartedJob(null)}
          onChanged={() => void load()}
          onDeleted={onDeleted}
          onPlatformStateChanged={onPlatformStateChanged}
        />
      )}

      {!open && searches !== null && searches.length > 0 && !creating && (
        <div style={{ fontSize: "12px", color: "var(--text-dim)", marginTop: "16px" }}>
          Pick a quick search above to see its results, or start a new one.
        </div>
      )}
    </div>
  );
}
