import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { alertsApi, type Incident } from "../api/alertsApi";
import { AlertsIncidentsPanel } from "./AlertsIncidentsPanel";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("shows the retained incident total across filters and updates it after a dismissal", async () => {
  const warning: Incident = {
    id: "w1", severity: "warning", message: "Sample warning", platform: "",
    kind: "", scope: "", job_id: "", error_type: "", ts: "2026-09-01T00:00:00Z",
  };
  let dismissed = false;
  vi.spyOn(alertsApi, "getSettings").mockResolvedValue({
    alert_emails: [], smtp_host: "", smtp_port: 587, smtp_user: "", smtp_pass: "",
    alert_from: "", smtp_ssl: false, alert_on_session_dead: false,
    alert_on_session_expiring: false, alert_on_critical_incident: false,
    session_expiry_warning_hours: 24,
  });
  vi.spyOn(alertsApi, "getCanaryStatus").mockResolvedValue({
    last_run: null, overall_healthy: false, platforms: {}, warnings: [], errors: [],
  });
  vi.spyOn(alertsApi, "getIncidents").mockImplementation(async (filter) => ({
    incidents: (filter?.severity === "critical" || dismissed) ? [] : [warning],
    counts: { warning: dismissed ? 0 : 1, info: 73 },
  }));
  vi.spyOn(alertsApi, "dismissIncident").mockImplementation(async () => {
    dismissed = true;
    return { ok: true };
  });

  render(<AlertsIncidentsPanel />);
  expect(screen.getByText("Loading incidents…")).toBeInTheDocument();
  await screen.findByText("Sample warning");
  expect(screen.getByRole("button", { name: "All Events (74)" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Critical (0)" }));
  await screen.findByText("No critical incidents");
  expect(screen.getByRole("button", { name: "All Events (74)" })).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Warning (1)" }));
  fireEvent.click(await screen.findByTitle("Dismiss incident"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Warning (0)" })).toBeInTheDocument());
  expect(screen.getByRole("button", { name: "All Events (73)" })).toBeInTheDocument();
  expect(screen.getByText("No warning incidents")).toBeInTheDocument();
});
