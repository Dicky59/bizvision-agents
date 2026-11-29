/**
 * Entry point: finds its own <script data-tenant="..."> tag, loads the tenant config and mounts the
 * widget inside a Shadow DOM. Fails silently (one console warning, no details) when the API is
 * unreachable or the origin is not allowed: a broken widget must never break the host page.
 */

import { makeApi } from "./api";
import { removeLegacyVisitorId, Session, sessionStore } from "./storage";
import css from "./styles.css?inline";
import type { Lang } from "./types";
import { mountApp } from "./ui/app";

declare global {
  interface Window {
    __bizvisionWidget?: boolean;
  }
}

function findScript(): HTMLScriptElement | null {
  const current = document.currentScript;
  if (current instanceof HTMLScriptElement && current.dataset.tenant) return current;
  return document.querySelector<HTMLScriptElement>("script[data-tenant]");
}

function matchLang(tag: string | undefined, supported: Lang[]): Lang | undefined {
  const base = tag?.toLowerCase().split("-")[0];
  return supported.find((l) => l === base);
}

/** On <html>: while present (any value), the host page keeps the widget off screen. */
const HIDDEN_ATTR = "data-bizvision-hidden";

async function init(): Promise<void> {
  removeLegacyVisitorId(); // first: must happen even if the widget fails to load
  if (window.__bizvisionWidget) return; // one widget per page, even if the tag is included twice
  const script = findScript();
  const tenant = script?.dataset.tenant;
  if (!script || !tenant) {
    console.warn("[bizvision-widget] missing data-tenant attribute");
    return;
  }
  window.__bizvisionWidget = true;

  const base = script.dataset.api || (script.src ? new URL(script.src).origin : "");
  const api = makeApi(base, tenant);
  let config;
  try {
    config = await api.getConfig();
  } catch {
    console.warn("[bizvision-widget] could not load the configuration");
    window.__bizvisionWidget = false;
    return;
  }

  // A usable data-lang pins the language; otherwise <html lang> is followed, also when it changes.
  const pinned = matchLang(script.dataset.lang, config.languages);
  const pageLang = () =>
    matchLang(document.documentElement.lang, config.languages) ?? config.default_language;
  const requested = script.dataset.position;
  const position =
    requested === "bottom-left" || requested === "bottom-right"
      ? requested
      : config.position === "bottom-left"
        ? "bottom-left"
        : "bottom-right";

  const host = document.createElement("div");
  host.id = "bizvision-widget";
  document.body.appendChild(host);
  const root = host.attachShadow({ mode: "open" });
  const app = mountApp({
    root,
    api,
    config,
    lang: pinned ?? pageLang(),
    position,
    startOpen: script.dataset.open === "true",
    session: new Session(sessionStore, tenant),
    pageUrl: () => location.href.split("#")[0] ?? location.href,
    css,
  });

  // Client-side navigation does not reload this script: watch <html> instead.
  const html = document.documentElement;
  const followHost = () => {
    if (!pinned) app.setLang(pageLang());
    app.setHidden(html.hasAttribute(HIDDEN_ATTR));
  };
  followHost();
  new MutationObserver(followHost).observe(html, {
    attributes: true,
    attributeFilter: ["lang", HIDDEN_ATTR],
  });
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => void init());
} else {
  void init();
}
