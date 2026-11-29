/** Browser storage: nothing is written before the visitor's first message (ADR-007). */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CONVERSATION } from "../e2e/mock";
import { VISITOR_RE } from "../src/storage";
import {
  chatBodies,
  fillLeadForm,
  leadBodies,
  load,
  local,
  mounted,
  query,
  resetPage,
  send,
  session,
  submit,
  writes,
} from "./harness";

const CLEANUP = "local remove bv:visitor";

beforeEach(() => void resetPage());
afterEach(() => vi.unstubAllGlobals());

describe("browser storage privacy", () => {
  it("writes nothing on page load, panel open, typing or close", async () => {
    await load();
    await mounted();
    expect(writes).toEqual([CLEANUP]);

    query(".launcher").click();
    expect(query(".panel").hidden).toBe(false);
    const input = query<HTMLTextAreaElement>("#bv-input");
    input.value = "luonnos";
    input.dispatchEvent(new Event("input"));
    query(".contact-btn").click(); // opening the lead form stores nothing either
    query(".launcher").click();
    query(".launcher").click();

    expect(writes).toEqual([CLEANUP]);
    expect(local.length + session.length).toBe(0);
    expect(chatBodies).toHaveLength(0);
  });

  it("writes nothing when the page loads with the panel already open", async () => {
    document.querySelector<HTMLScriptElement>("script[data-tenant]")!.dataset.open = "true";
    await load();
    await mounted();
    expect(query(".panel").hidden).toBe(false);
    expect(writes).toEqual([CLEANUP]);
  });

  it("creates the visitor id on first send, in sessionStorage only, and reuses it", async () => {
    await load();
    await mounted();
    query(".launcher").click();
    expect(session.getItem("bv:acme:visitor")).toBeNull();

    await send("Hei", 1);
    const id = session.getItem("bv:acme:visitor");
    expect(id).toMatch(VISITOR_RE);
    expect(chatBodies[0]?.visitor_id).toBe(id);
    expect(session.getItem("bv:acme:conv")).toBe(CONVERSATION);

    await send("Toinen", 2);
    expect(chatBodies[1]?.visitor_id).toBe(id);
    expect(writes.filter((w) => w === "session set bv:acme:visitor")).toHaveLength(1);
    expect(writes.filter((w) => w.startsWith("local"))).toEqual([CLEANUP]);
  });

  it("stores nothing when the contact form is submitted before any message", async () => {
    await load();
    await mounted();
    query(".launcher").click();
    query(".contact-btn").click();
    fillLeadForm();
    submit("form.lead");
    await vi.waitFor(() => expect(query(".log").textContent).toContain("Kiitos!"));
    expect(leadBodies).toHaveLength(1);
    expect(writes).toEqual([CLEANUP]);

    // "Start over" only removes, and the form afterwards still stores nothing.
    query(".header .icon-btn").click();
    query(".contact-btn").click();
    fillLeadForm();
    submit("form.lead");
    await vi.waitFor(() => expect(leadBodies).toHaveLength(2));
    expect(writes.filter((w) => w.includes(" set "))).toEqual([]);
    expect(local.length + session.length).toBe(0);
  });

  it("removes the old localStorage key and leaves the host page's keys alone", async () => {
    await load({ legacy: { "bv:visitor": "old-visitor-id-1234", "host-key": "keep" } });
    await mounted();
    expect(local.getItem("bv:visitor")).toBeNull();
    expect(local.getItem("host-key")).toBe("keep");
  });

  it("removes the old key even when the configuration cannot be loaded", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    await load({ legacy: { "bv:visitor": "old-visitor-id-1234" }, configStatus: 500 });
    await vi.waitFor(() => expect(warn).toHaveBeenCalled());
    expect(local.getItem("bv:visitor")).toBeNull();
    expect(writes).toEqual([CLEANUP]);
    warn.mockRestore();
  });
});
