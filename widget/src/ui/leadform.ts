import { ApiFailure, type Api } from "../api";
import { strings, type StringKey } from "../i18n";
import { safeHttpUrl } from "../markdown";
import type { Lang, WidgetConfig } from "../types";
import { el } from "./dom";

export interface LeadFormDeps {
  config: WidgetConfig;
  lang: Lang;
  api: Api;
  conversationId: () => string | null;
  onDone: () => void;
  onCancel: () => void;
}

export interface LeadForm {
  el: HTMLFormElement;
  /** Reset the fields and focus the first one. */
  open(): void;
  /** Re-label in place: typed values, the checkbox and shown errors are kept. */
  setLang(lang: Lang): void;
}

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export function createLeadForm(d: LeadFormDeps): LeadForm {
  let lang = d.lang;
  let t = strings(lang);
  let sending = false;
  let formError: StringKey | null = null;
  const relabel: (() => void)[] = [];
  /** A text node that follows the language. */
  const text = (get: () => string) => {
    const node = document.createTextNode("");
    relabel.push(() => (node.data = get()));
    return node;
  };

  const name = el("input", {
    id: "bv-lf-name",
    name: "name",
    type: "text",
    autocomplete: "name",
    required: true,
    maxlength: "200",
    "aria-describedby": "bv-lf-name-err",
  });
  const email = el("input", {
    id: "bv-lf-email",
    name: "email",
    type: "email",
    autocomplete: "email",
    inputmode: "email",
    required: true,
    maxlength: "320",
    "aria-describedby": "bv-lf-email-err",
  });
  const phone = el("input", {
    id: "bv-lf-phone",
    name: "phone",
    type: "tel",
    autocomplete: "tel",
    maxlength: "64",
  });
  const message = el("textarea", {
    id: "bv-lf-message",
    name: "message",
    rows: "3",
    maxlength: "5000",
  });
  const consent = el("input", {
    id: "bv-lf-consent",
    name: "consent",
    type: "checkbox",
    required: true,
    "aria-describedby": "bv-lf-consent-err",
  });
  // Honeypot: real visitors never see or reach it; bots that fill every field give themselves away.
  const trap = el("input", {
    name: "website",
    type: "text",
    tabindex: "-1",
    autocomplete: "off",
  });

  const err = (id: string) => el("p", { id: `bv-lf-${id}-err`, class: "field-err" });
  const nameErr = err("name");
  const emailErr = err("email");
  const consentErr = err("consent");
  const formErr = el("p", { class: "form-err", role: "alert" });

  const field = (
    key: StringKey,
    input: HTMLElement,
    id: string,
    error?: HTMLElement,
    req = false,
  ) =>
    el(
      "div",
      { class: "field" },
      el(
        "label",
        { for: id },
        text(() => t[key]),
        req
          ? el(
              "span",
              { class: "sr-only" },
              text(() => ` (${t.required})`),
            )
          : "",
      ),
      input,
      ...(error ? [error] : []),
    );

  const consentLabel = el("label", { for: "bv-lf-consent", class: "consent-text" });
  relabel.push(() => {
    const url = safeHttpUrl(d.config.privacy_notice_url[lang] ?? "");
    const link = url
      ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, t.consent_link)
      : t.consent_link;
    consentLabel.replaceChildren(t.consent_pre, link, t.consent_post);
  });

  const submit = el("button", { type: "submit", class: "btn btn-primary" });
  relabel.push(() => (submit.textContent = sending ? t.sending : t.submit));
  const cancel = el(
    "button",
    { type: "button", class: "btn btn-quiet" },
    text(() => t.cancel),
  );
  cancel.addEventListener("click", () => d.onCancel());

  const form = el(
    "form",
    { class: "lead", novalidate: true, "aria-labelledby": "bv-lf-title" },
    el(
      "h2",
      { id: "bv-lf-title" },
      text(() => t.lead_title),
    ),
    el(
      "p",
      { class: "lead-intro" },
      text(() => t.lead_intro),
    ),
    field("field_name", name, "bv-lf-name", nameErr, true),
    field("field_email", email, "bv-lf-email", emailErr, true),
    field("field_phone", phone, "bv-lf-phone"),
    field("field_message", message, "bv-lf-message"),
    el("div", { class: "trap", "aria-hidden": "true" }, trap),
    el("div", { class: "consent" }, consent, consentLabel),
    consentErr,
    formErr,
    el("div", { class: "actions" }, submit, cancel),
  );

  const setError = (input: HTMLElement, box: HTMLElement, error: string) => {
    box.textContent = error;
    if (error) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
  };
  const setFormError = (key: StringKey | null) => {
    formError = key;
    formErr.textContent = key ? t[key] : "";
  };

  relabel.push(() => {
    if (nameErr.textContent) nameErr.textContent = t.err_name;
    if (emailErr.textContent) emailErr.textContent = t.err_email;
    if (consentErr.textContent) consentErr.textContent = t.err_consent;
    setFormError(formError);
  });
  const applyStrings = () => relabel.forEach((apply) => apply());
  applyStrings();

  function validate(): HTMLElement | null {
    const n = name.value.trim();
    const e = email.value.trim();
    setError(name, nameErr, n ? "" : t.err_name);
    setError(email, emailErr, EMAIL_RE.test(e) ? "" : t.err_email);
    setError(consent, consentErr, consent.checked ? "" : t.err_consent);
    setFormError(null);
    return [name, email, consent].find((i) => i.getAttribute("aria-invalid") === "true") ?? null;
  }

  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const bad = validate();
    if (bad) {
      bad.focus();
      return;
    }
    submit.disabled = true;
    sending = true;
    submit.textContent = t.sending;
    const conv = d.conversationId();
    d.api
      .postLead({
        name: name.value.trim(),
        email: email.value.trim(),
        phone: phone.value.trim() || undefined,
        message: message.value.trim() || undefined,
        consent: true,
        language: lang,
        conversation_id: conv ?? undefined,
        website: trap.value,
      })
      .then(() => d.onDone())
      .catch((e: unknown) => {
        setFormError(e instanceof ApiFailure && e.status === 429 ? "err_lead_rate" : "err_lead");
      })
      .finally(() => {
        submit.disabled = false;
        sending = false;
        submit.textContent = t.submit;
      });
  });

  return {
    el: form,
    open() {
      form.reset();
      for (const [i, b] of [
        [name, nameErr],
        [email, emailErr],
        [consent, consentErr],
      ] as const) {
        setError(i, b, "");
      }
      setFormError(null);
      name.focus();
    },
    setLang(next) {
      lang = next;
      t = strings(next);
      applyStrings();
    },
  };
}
