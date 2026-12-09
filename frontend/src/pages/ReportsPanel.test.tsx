import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ReportsPanel } from "./ReportsPanel";

const directory = vi.hoisted(() => ({
  clients: [] as { client_id: string; name: string }[],
  loaded: true,
  error: "",
}));

vi.mock("../services/clientDirectory", () => ({
  useClientDirectory: () => directory,
  refresh: vi.fn(),
}));
vi.mock("../api/reportsApi", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api/reportsApi")>(),
  reportsApi: {
    client: () => new Promise(() => {}),
    combined: () => new Promise(() => {}),
  },
}));

afterEach(() => {
  cleanup();
  directory.error = "";
  directory.clients = [];
});

describe("single-client reports", () => {
  it("keeps the report links in sync with the picker when a client disappears", () => {
    const alpha = { client_id: "alpha", name: "Alpha" };
    const beta = { client_id: "beta", name: "Beta" };
    directory.clients = [alpha, beta];
    const view = render(<ReportsPanel />);
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "beta" } });
    const downloads = () => screen.getAllByRole("link", { name: /Download report/ });
    expect(downloads()[1].getAttribute("href")).toContain("/reports/client/beta/html");

    directory.clients = [alpha];
    view.rerender(<ReportsPanel />);
    expect(screen.getByRole("combobox")).toHaveValue("alpha");
    expect(downloads()[1].getAttribute("href")).toContain("/reports/client/alpha/html");

    directory.clients = [beta, alpha];
    view.rerender(<ReportsPanel />);
    expect(screen.getByRole("combobox")).toHaveValue("alpha");

    directory.clients = [];
    view.rerender(<ReportsPanel />);
    expect(downloads()).toHaveLength(1);
    expect(screen.getByText("No clients configured yet.")).toBeInTheDocument();
  });

  it("distinguishes a failed directory load from an empty directory", () => {
    directory.error = "Database unavailable";
    render(<ReportsPanel />);
    expect(screen.getByText(/Database unavailable/)).toBeInTheDocument();
    expect(screen.queryByText("No clients configured yet.")).toBeNull();
  });
});
