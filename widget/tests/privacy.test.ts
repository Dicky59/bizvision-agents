/** Runs the real entry point and records every browser storage mutation it makes. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CONFIG, CONVERSATION, sse } from "../e2e/mock";
import { VISITOR_RE } from "../src/storage";

let writes: string[];
let local: Storage;
let session: Storage;
let chatBodies: Record<string, unknown>[];

function recording(area: string, initial: Record<string, string> = {}): Storage {
  const m = new Map(Object.entries(initial));
  return {
    getItem: (k) => m.get(k) ?? null,
    setItem: (k, v) => {
      writes.push(`${area} set ${k}`);
      m.set(k, v);
    },
    removeItem: (k) => {
      writes.push(`${area} remove ${k}`);
      m.delete(k);
    },
    clear: () => {
      writes.push(`${area} clear`);
      m.clear();
    },
    key: (i) => [...m.keys()][i] ?? null,
    get length() {
      return m.size;
    },
  };
}

const CLEANUP = "local remove bv:visitor";

async function load(legacy: Record<string, string> = {}, configStatus = 200): Promise<void> {
  local = recording("local", legacy);
  session = recording("session");
  vi.stubGlobal("localStorage", local);
  vi.stubGlobal("sessionStorage", session);
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (url.endsWith("/config")) return Response.json(CONFIG, { status: configStatus });
    chatBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
    return new Response(
      sse([
        ["meta", { conversation_id: CONVERSATION }],
        ["token", { text: "Hei" }],
        ["done", { message_id: null }],
      ]),
    );
  });
  await import("../src/main");
}

function query<T extends Element = HTMLElement>(selector: string): T {
  const node = document.getElementById("bizvision-widget")?.shadowRoot?.querySelector<T>(selector);
  if (!node) throw new Error(`missing ${selector}`);
  return node;
}

const mounted = () =>
  vi.waitFor(() => {
    query(".launcher");
  });

async function send(text: string, expected: number): Promise<void> {
  query<HTMLTextAreaElement>("#bv-input").value = text;
  query<HTMLFormElement>("form.composer").dispatchEvent(new Event("submit", { cancelable: true }));
  await vi.waitFor(() => {
    expect(chatBodies).toHaveLength(expected);
    expect(query(".log").getAttribute("aria-busy")).toBe("false");
  });
}

beforeEach(() => {
  writes = [];
  chatBodies = [];
  vi.resetModules();
  delete window.__bizvisionWidget;
  const script = document.createElement("script");
  script.type = "text/plain"; // only its data attributes matter; happy-dom must not load it
  script.dataset.tenant = "acme";
  script.dataset.api = "http://api.test";
  document.body.replaceChildren(script);
});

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

  it("removes the old localStorage key and leaves the host page's keys alone", async () => {
    await load({ "bv:visitor": "old-visitor-id-1234", "host-key": "keep" });
    await mounted();
    expect(local.getItem("bv:visitor")).toBeNull();
    expect(local.getItem("host-key")).toBe("keep");
  });

  it("removes the old key even when the configuration cannot be loaded", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    await load({ "bv:visitor": "old-visitor-id-1234" }, 500);
    await vi.waitFor(() => expect(warn).toHaveBeenCalled());
    expect(local.getItem("bv:visitor")).toBeNull();
    expect(writes).toEqual([CLEANUP]);
    warn.mockRestore();
  });
});
