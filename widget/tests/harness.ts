/** Runs the real entry point against a stubbed API and records every browser storage mutation. */
import { expect, vi } from "vitest";
import { CONFIG, CONVERSATION, sse } from "../e2e/mock";

export let writes: string[] = [];
export let local: Storage;
export let session: Storage;
export let chatBodies: Record<string, unknown>[] = [];
export let leadBodies: Record<string, unknown>[] = [];

const ANSWER = sse([
  ["meta", { conversation_id: CONVERSATION }],
  ["token", { text: "Hei" }],
  ["done", { message_id: null }],
]);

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

/** A fresh page: call in beforeEach, then set script/html attributes before `load`. */
export function resetPage(): HTMLScriptElement {
  writes = [];
  chatBodies = [];
  leadBodies = [];
  vi.resetModules();
  delete window.__bizvisionWidget;
  for (const a of ["lang", "data-bizvision-hidden"]) document.documentElement.removeAttribute(a);
  const script = document.createElement("script");
  script.type = "text/plain"; // only its data attributes matter; happy-dom must not load it
  script.dataset.tenant = "acme";
  script.dataset.api = "http://api.test";
  document.body.replaceChildren(script);
  return script;
}

export interface LoadOptions {
  legacy?: Record<string, string>;
  configStatus?: number;
  chat?: () => Response;
}

export async function load(o: LoadOptions = {}): Promise<void> {
  local = recording("local", o.legacy);
  session = recording("session");
  vi.stubGlobal("localStorage", local);
  vi.stubGlobal("sessionStorage", session);
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (url.endsWith("/config")) return Response.json(CONFIG, { status: o.configStatus ?? 200 });
    const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
    if (url.endsWith("/leads")) {
      leadBodies.push(body);
      return Response.json({ status: "received" }, { status: 201 });
    }
    chatBodies.push(body);
    return o.chat?.() ?? new Response(ANSWER);
  });
  await import("../src/main");
}

export function query<T extends Element = HTMLElement>(selector: string): T {
  const node = document.getElementById("bizvision-widget")?.shadowRoot?.querySelector<T>(selector);
  if (!node) throw new Error(`missing ${selector}`);
  return node;
}

export const mounted = () =>
  vi.waitFor(() => {
    query(".launcher");
  });

export function type(text: string): void {
  const input = query<HTMLTextAreaElement>("#bv-input");
  input.value = text;
  input.dispatchEvent(new Event("input"));
}

export function submit(form: "form.composer" | "form.lead"): void {
  query<HTMLFormElement>(form).dispatchEvent(new Event("submit", { cancelable: true }));
}

export async function send(text: string, expected: number): Promise<void> {
  type(text);
  submit("form.composer");
  await vi.waitFor(() => {
    expect(chatBodies).toHaveLength(expected);
    expect(query(".log").getAttribute("aria-busy")).toBe("false");
  });
}

export function fillLeadForm(): void {
  query<HTMLInputElement>("#bv-lf-name").value = "Matti";
  query<HTMLInputElement>("#bv-lf-email").value = "matti@example.com";
  query<HTMLInputElement>("#bv-lf-consent").checked = true;
}
