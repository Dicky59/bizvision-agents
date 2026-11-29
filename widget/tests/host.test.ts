/** What the host page controls at runtime: the language and hiding the widget. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CONFIG, CONVERSATION, sse } from "../e2e/mock";
import en from "../src/i18n/en.json";
import fi from "../src/i18n/fi.json";
import {
  fillLeadForm,
  leadBodies,
  load,
  mounted,
  query,
  resetPage,
  send,
  submit,
  type,
} from "./harness";

let script: HTMLScriptElement;
const html = document.documentElement;
beforeEach(() => {
  script = resetPage();
});
afterEach(() => vi.unstubAllGlobals());

const placeholder = () => query("#bv-input").getAttribute("placeholder");
const consentText = () => query(".consent-text").textContent;
const becomes = (lang: typeof fi) => vi.waitFor(() => expect(placeholder()).toBe(lang.placeholder));

describe("language", () => {
  it("follows <html lang> live: every UI string, without losing anything typed", async () => {
    html.lang = "fi";
    await load();
    await mounted();
    query(".launcher").click();
    type("keskeneräinen");
    query(".contact-btn").click();
    query<HTMLInputElement>("#bv-lf-name").value = "Matti";
    submit("form.lead"); // leaves the email and checkbox errors showing
    expect(query("#bv-lf-email-err").textContent).toBe(fi.err_email);

    html.lang = "en-GB";
    await becomes(en);
    expect(query(".launcher-label").textContent).toBe(CONFIG.launcher_label.en);
    expect(query(".launcher").getAttribute("aria-label")).toBe(CONFIG.launcher_label.en);
    expect(query(".header p").textContent).toBe(en.assistant_label);
    expect(query(".notice").textContent).toBe(en.ai_notice + en.contact);
    expect(query(".header .icon-btn").getAttribute("title")).toBe(en.new_chat);
    expect(query(".send").getAttribute("aria-label")).toBe(en.send);
    expect(query(".log").textContent).toContain(CONFIG.greeting.en);
    expect(query(".chip").textContent).toBe(CONFIG.starter_questions.en[0]);
    expect(query("#bv-lf-title").textContent).toBe(en.lead_title);
    expect(query('label[for="bv-lf-name"]').textContent).toBe(`${en.field_name} (${en.required})`);
    expect(query("form.lead button[type=submit]").textContent).toBe(en.submit);
    expect(query("#bv-lf-email-err").textContent).toBe(en.err_email);
    expect(query("#bv-lf-name-err").textContent).toBe("");
    expect(query(".consent-text a").getAttribute("href")).toBe(CONFIG.privacy_notice_url.en);
    expect(query<HTMLInputElement>("#bv-lf-name").value).toBe("Matti");
    expect(query<HTMLTextAreaElement>("#bv-input").value).toBe("keskeneräinen");

    fillLeadForm();
    submit("form.lead");
    await vi.waitFor(() => expect(leadBodies[0]?.language).toBe("en"));
  });

  it("falls back to the tenant default for an unsupported or missing lang", async () => {
    html.lang = "en";
    await load();
    await mounted();
    expect(placeholder()).toBe(en.placeholder);
    html.lang = "sv";
    await becomes(fi);
    html.lang = "en";
    await becomes(en);
    html.removeAttribute("lang");
    await becomes(fi);
  });

  it("stays on data-lang whatever <html lang> says", async () => {
    script.dataset.lang = "en";
    html.lang = "fi";
    await load();
    await mounted();
    html.lang = "fi-FI";
    html.setAttribute("data-bizvision-hidden", ""); // proves the observer has run
    await vi.waitFor(() => expect(query(".bv").hidden).toBe(true));
    expect(placeholder()).toBe(en.placeholder);
  });

  it("keeps a streaming answer on screen when the language changes mid-stream", async () => {
    html.lang = "fi";
    let stream!: ReadableStreamDefaultController<Uint8Array>;
    const push = (events: [string, object][]) =>
      stream.enqueue(new TextEncoder().encode(sse(events)));
    await load({
      chat: () => new Response(new ReadableStream({ start: (c) => void (stream = c) })),
    });
    await mounted();
    query(".launcher").click();
    type("Hei");
    submit("form.composer");
    await vi.waitFor(() => expect(stream).toBeDefined());
    push([
      ["meta", { conversation_id: CONVERSATION }],
      ["token", { text: "Alku " }],
    ]);
    const answer = () =>
      query(".log").querySelectorAll(".msg-bot")[1]?.querySelector(".body")?.textContent;
    await vi.waitFor(() => expect(answer()).toContain("Alku"));

    html.lang = "en";
    await becomes(en);
    expect(query(".send").getAttribute("aria-label")).toBe(en.stop);
    push([["token", { text: "loppu" }]]);
    await vi.waitFor(() => expect(answer()).toContain("Alku loppu"));
    expect(query(".log").querySelectorAll(".msg-bot")).toHaveLength(2); // greeting + one answer
    stream.close();
    await vi.waitFor(() => expect(query(".send").getAttribute("aria-label")).toBe(en.send));
  });

  it("re-translates a visible local error", async () => {
    html.lang = "fi";
    await load({ chat: () => new Response("{}", { status: 503 }) });
    await mounted();
    await send("Hei", 1);
    expect(query(".alert span").textContent).toBe(fi.err_unavailable);
    html.lang = "en";
    await becomes(en);
    expect(query(".alert span").textContent).toBe(en.err_unavailable);
    expect(query(".alert .btn-link").textContent).toBe(en.retry);
  });
});

describe("contact checkbox", () => {
  it.each([
    ["fi", "Haluan, että minuun otetaan yhteyttä. Olen lukenut tietosuojaselosteen."],
    ["en", "I'd like to be contacted. I have read the privacy notice."],
  ] as const)("is worded as a request (%s), with the notice linked", async (lang, expected) => {
    html.lang = lang;
    await load();
    await mounted();
    expect(consentText()).toBe(expected);
    const link = query(".consent-text a");
    expect(link.textContent).toBe(lang === "fi" ? "tietosuojaselosteen" : "privacy notice");
    expect(link.getAttribute("href")).toBe(CONFIG.privacy_notice_url[lang]);
  });
});

describe("data-bizvision-hidden", () => {
  it("is honoured when already set at load", async () => {
    html.setAttribute("data-bizvision-hidden", "");
    await load();
    await mounted();
    expect(query(".bv").hidden).toBe(true);
  });

  it("hides and restores the widget, keeping the open panel and the draft", async () => {
    await load();
    await mounted();
    query(".launcher").click();
    type("luonnos");
    html.setAttribute("data-bizvision-hidden", "false"); // presence counts, not the value
    await vi.waitFor(() => expect(query(".bv").hidden).toBe(true));
    html.removeAttribute("data-bizvision-hidden");
    await vi.waitFor(() => expect(query(".bv").hidden).toBe(false));
    expect(query(".panel").hidden).toBe(false);
    expect(query<HTMLTextAreaElement>("#bv-input").value).toBe("luonnos");
  });
});
