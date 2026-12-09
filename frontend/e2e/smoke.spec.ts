import { expect, test } from "@playwright/test";

test("opens client, results, and admin views with data from the backend", async ({ page }) => {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (e) => errors.push(e.message));

  const sessionsRequest = page.waitForResponse("**/sessions");
  await page.goto("/");
  const sessions = await sessionsRequest;
  expect(sessions.ok()).toBe(true);
  const { items } = await sessions.json();
  expect(items.length).toBeGreaterThan(0);
  await expect(page.getByText("Clients Directory", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: /^Live Results/ }).click();
  await expect(page.getByRole("heading", { name: "Live Results & Direct Analysis" })).toBeVisible();

  await page.getByRole("button", { name: /^Admin/ }).click();
  await expect(page.getByRole("heading", { name: "Platform Credential & Session Pool" })).toBeVisible();
  await expect(page.getByTitle(items[0].name, { exact: true })).toBeVisible();

  await page.getByRole("button", { name: "Alerts & Incidents" }).click();
  await expect(page.getByRole("button", { name: /^All Events \(/ })).toBeVisible();
  await page.getByRole("button", { name: "Reports", exact: true }).click();
  await expect(page.getByText("All clients — combined report")).toBeVisible();
  await expect(page.getByText("New", { exact: true }).first()).toBeVisible();
  expect(errors).toEqual([]);
});
