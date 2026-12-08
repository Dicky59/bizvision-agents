# A6 — Assessment API contract for the website

**Audience:** a Claude Code session in the `bizvision` site repo (Next.js App Router, TypeScript,
Tailwind v4, shadcn/ui, next-intl: Finnish default unprefixed, English under `/en/`, pnpm,
Vercel). Everything the pages need is here; you do not need the `bizvision-agents` repo.

**Status:** the API side is implemented and is deployed before the site pages go live. The
assessment stays switched **off** until launch: create answers `403` until then (see §5.1;
the page must handle it).

Fixtures for every response shape are in [`a6-contract/fixtures/`](a6-contract/fixtures/)
(copy them into the site repo for mocks and tests). All example content is invented
("Esimerkki Oy"). A test in the API repo validates each fixture against the real response
models, so they match the API.

---

## 1. Basics

| | |
|---|---|
| API base | `https://agents.bizvision.fi` |
| Tenant | `bizvision` (in every path) |
| Allowed origins | `https://www.bizvision.fi`, `https://bizvision.fi`; local dev `http://localhost:3000` (against a local API only) |
| Vercel previews | **No access to the production API** (origins are exact-match; preview hostnames are random). Previews and tests use the fixtures through a mock (e.g. MSW, or a `NEXT_PUBLIC_ASSESSMENT_MOCK=1` switch). |
| Content type | `application/json; charset=utf-8` both ways |
| Token header | `X-Assessment-Token: <token>` |
| CORS | Handled by the API. The browser sends `Origin`; the token header is allowed; `Retry-After` is exposed. No credentials/cookies. |

**All calls are made from the browser** (client components). Never call the API from server
components, route handlers or server actions: the API checks `Origin`, and server-side calls
would put every visitor behind one rate-limit address.

**The token never goes into an API URL** (path or query) or into any log, analytics event,
error report or `console` output. It travels only in the `X-Assessment-Token` header. In page
URLs it appears only as the **fragment** (`#…`), which browsers never send to a server.

Responses carry `Cache-Control: no-store`. Do not cache them (no SWR/React Query persistence,
no `fetch` cache).

### Error shape
Every error is

```json
{"error": {"code": "<code>"}}
```

plus, for `invalid_request` only, `"fields": ["email", ...]` (top-level request field names;
the input is never echoed). Codes are listed per endpoint and in
[`errors.json`](a6-contract/fixtures/errors.json). `429` responses carry `Retry-After`
(seconds). Treat any other status, a network error or a non-JSON body as "something went
wrong, try again" (§5.4).

---

## 2. Endpoints

### 2.1 Create — `POST /v1/assessment/bizvision`
No token. Body:

| field | type | rules |
|---|---|---|
| `url` | string | required, 1–2000 chars after trimming. Scheme optional (`esimerkki.fi` is fine). http(s), ports 80/443, no IP addresses, no `user:pass@`. |
| `industry` | string | one id from §3.1 |
| `company_size` | string | one id from §3.2 |
| `pain_point` | string \| null | optional, ≤ 500 chars after trimming; send `null` or omit when empty |
| `visitor_has` | string[] | optional, ids from §3.3, each at most once; `[]` when nothing ticked |
| `language` | `"fi"` \| `"en"` | the page's locale |
| `fax` | string | the honeypot (§4.4). Always send the field's value (normally `""`). |

`202` → [`created.json`](a6-contract/fixtures/created.json):

```json
{"assessment_id": "<uuid>", "token": "<opaque string, ≤128 chars>"}
```

Errors:

| status | code | when | page shows (§5.1) |
|---|---|---|---|
| 403 | `forbidden` | the assessment is switched off (before launch, or paused) | "not available" |
| 422 | `invalid_url` | the URL is not allowed (IP, port, credentials, no dot...) | field error on `url` |
| 422 | `invalid_request` | a field fails validation; `fields` names them | field errors |
| 429 | `rate_limited` | per-IP: 3 per hour, 10 per day | "limit reached" with `Retry-After` |
| 429 | `daily_cap` | the site-wide daily limit is full | "busy today" |
| 503 | `unavailable` | budget spent or the service is unavailable | "temporarily unavailable" |

### 2.2 Status — `GET /v1/assessment/bizvision/{assessment_id}`
Header `X-Assessment-Token: <token>`. `200` → `AssessmentView` (§2.6). Use it for polling
during the flow. Not rate-limited.

Errors: `404 not_found` (missing, wrong, expired or mismatched token: one answer for all),
`422 invalid_request` (`fields: ["assessment_id"]`, not a UUID), `403 forbidden`.

### 2.3 Report by token — `GET /v1/assessment/bizvision/report`
Header `X-Assessment-Token: <token>`. No id in the path: the token finds the assessment.
`200` → `AssessmentView`. Used by the report page (§4.2). Errors: `404 not_found`,
`403 forbidden`.

A token from the emailed link always opens an unlocked report. A token from the flow
(`view` token) opens whatever state the assessment is in, possibly locked (then show the
preview and the unlock form).

### 2.4 Unlock — `POST /v1/assessment/bizvision/{assessment_id}/unlock`
Header `X-Assessment-Token: <token>`. Body:

| field | type | rules |
|---|---|---|
| `name` | string | required, 1–200 chars after trimming |
| `email` | string | required, a valid address, ≤ 320 chars |
| `contact_consent` | boolean | **must be `true`** (the required checkbox, §4.3) |
| `reminder_consent` | boolean | the optional checkbox, default `false` |
| `fax` | string | honeypot, as in create |

`200` → `AssessmentView` with `unlocked: true` and `report` set
([`ready-unlocked.json`](a6-contract/fixtures/ready-unlocked.json)). The report email is sent
after the response; the page does not wait for it. Repeating the call returns the report
again and changes nothing.

Errors: `404 not_found`, `409 not_ready` (status is not `ready`: keep polling), `422
invalid_request` (`fields` e.g. `["email"]`, `["contact_consent"]`), `429 rate_limited`
(3/h, 10/day per IP, separate from create), `403 forbidden`.

### 2.5 Unsubscribe — `POST /v1/assessment/bizvision/unsubscribe`
Header `X-Assessment-Token: <token from the unsubscribe link>`. No body. `204` (also when
already unsubscribed). `404 not_found` for an unknown token. Works even while the assessment
is switched off. **Only on the user's button click, never on page load** (mail scanners open
links).

### 2.6 `AssessmentView` (the response of 2.2, 2.3 and 2.4)

```ts
type Status = "pending" | "crawling" | "analysing" | "writing" | "ready" | "insufficient" | "failed";
type ErrorCode = "unreachable" | "blocked" | "robots_disallowed" | "internal";
type PackageId = "assistant" | "email_agent" | "reporting" | "custom";

interface AssessmentView {
  assessment_id: string;          // uuid
  status: Status;
  language: "fi" | "en";          // the report's language (the form page's locale at creation)
  error_code: ErrorCode | null;   // only when status === "failed"
  unlocked: boolean;
  preview: Preview | null;        // status "ready" and not unlocked
  report: Report | null;          // status "ready" and unlocked
  insufficient: NotEnoughInformation | null;  // status "insufficient"
}

interface Opportunity {
  process_name: string;
  why_time_consuming: string;
  how_ai_helps: string;
  hours_per_week_min: number;     // e.g. 1.5
  hours_per_week_max: number;
  package: PackageId;
  package_name: string;           // display name in the report's language
  builds_on_existing: string;     // "" unless it extends something the company has
}

interface Preview {
  title: string;
  company_summary: string;
  first_opportunity: Opportunity;
  other_titles: string[];         // process names of the locked opportunities
}

interface NextStep { text: string; audit_url: string }

interface Report {
  kind: "report";
  language: "fi" | "en";
  title: string;
  company_name: string;
  company_summary: string;
  opportunities: Opportunity[];   // 2–5
  pain_point_note: string;        // "" = do not show the section
  where_to_start: { process_name: string; reason: string };
  next_step: NextStep;
  honest_note: string;
}

interface NotEnoughInformation {
  kind: "insufficient";
  language: "fi" | "en";
  message: string;
  next_step: NextStep;
}
```

There are **no source links or page addresses** in any response, by design. Do not add any.

---

## 3. Form values

### 3.1 `industry` (select; ids → labels)

| id | fi | en |
|---|---|---|
| `accounting` | Tilitoimisto ja taloushallinto | Accounting and financial services |
| `legal` | Lakiasiaintoimisto | Legal services |
| `property` | Kiinteistönvälitys ja isännöinti | Real estate and property management |
| `construction` | Rakentaminen ja remontointi | Construction and renovation |
| `retail` | Kauppa ja verkkokauppa | Retail and e-commerce |
| `health` | Terveys- ja hyvinvointipalvelut | Health and wellbeing |
| `hospitality` | Ravintola ja majoitus | Hospitality |
| `it` | IT ja ohjelmistot | IT and software |
| `logistics` | Logistiikka ja kuljetus | Logistics and transport |
| `manufacturing` | Teollisuus ja valmistus | Manufacturing |
| `consulting` | Asiantuntija- ja konsultointipalvelut | Professional services and consulting |
| `education` | Koulutus | Education |
| `association_public` | Yhdistys tai julkinen sektori | Association or public sector |
| `other` | Muu | Other |

No free-text "other" field.

### 3.2 `company_size` (select)
Ids `1-4`, `5-19`, `20-49`, `50-249`, `250+` (ASCII hyphen). **Show them with an en dash**:
"1–4", "5–19", "20–49", "50–249", "250+", with "henkilöä" / "people".

### 3.3 `visitor_has` (optional multi-select, checkboxes)
Question (approved 2026-12-07): fi "Onko sivustollasi jo jokin näistä?" / en "Does your
website already have any of these?" Hint: fi "Valinnainen. Tämä auttaa meitä ehdottamaan jotain
uutta." / en "Optional. This helps us suggest something new."

| id | fi | en |
|---|---|---|
| `chat` | Chat | Chat |
| `booking` | Verkkoajanvaraus | Online booking |
| `client_portal` | Asiakasportaali | Client portal |
| `newsletter` | Uutiskirje | Newsletter |

No "other", no free text.

### 3.4 `pain_point`
Optional textarea, label fi "Mikä yrityksessäsi vie eniten aikaa? (valinnainen)" / en "What
takes the most time in your company? (optional)", max 500 characters with a counter.

---

## 4. Pages

| route (fi) | route (en) | purpose | indexing |
|---|---|---|---|
| `/kartoitus` | `/en/assessment` | form → progress → preview → unlock → report | indexed; in sitemap **from launch step 5** |
| `/kartoitus/raportti` | `/en/assessment/report` | opened from links: `#<token>` | `noindex`, never in sitemap |
| `/kartoitus/lopeta` | `/en/assessment/unsubscribe` | confirm unsubscribe: `#<token>` | `noindex`, never in sitemap |
| `/bot` | `/en/bot` | what BizVisionBot is (§4.6) | indexed; sitemap from launch step 5 |

The sitemap entries for `/kartoitus`, `/en/assessment` and the bot pages are **not** added when
the pages are first deployed: they come with the CTA links at launch (owner's launch step 5).
Ship them behind one switch (e.g. a constant or env var) so that step is a one-line change.

All assessment pages:
- send `Referrer-Policy: no-referrer` (the report and unsubscribe pages at least; all four is
  simplest), set in `next.config` headers or middleware;
- CSP `connect-src` includes `https://agents.bizvision.fi`;
- analytics must not record the fragment: send page views with `location.pathname` only, and
  load analytics only after the fragment has been removed (§4.2) or exclude these routes;
- keep the chat widget (it already strips the fragment from the page URL it sends).

### 4.1 Flow page `/kartoitus`
1. **Form** (§3) with the honeypot (§4.4). Submit → create (§2.1).
2. On `202`, store `{assessment_id, token}` in **`sessionStorage`** under
   `bv:assessment:flow` (JSON). Never `localStorage`, never a cookie.
3. **Progress**: poll status (§2.2) and show the step for the status:

   | status | fi | en |
   |---|---|---|
   | `pending`, `crawling` | Luetaan verkkosivujasi | Reading your website |
   | `analysing` | Etsitään automaatiomahdollisuuksia | Looking for automation opportunities |
   | `writing` | Kirjoitetaan raporttia | Writing your report |

   Copy under the steps: fi "Tämä kestää noin 1–2 minuuttia. Pidä tämä välilehti auki, kunnes
   raportti on valmis." / en "This takes about 1–2 minutes. Keep this tab open until the
   report is ready." Never promise a shorter time, and
   never promise access after the tab is closed. Polling rules in §5.3.
4. **`ready`, locked** ([`ready-locked.json`](a6-contract/fixtures/ready-locked.json)): the
   preview (§5.2) and the unlock form (§4.3).
5. **Unlock** (§2.4) → the full report from the response (§5.2), plus fi "Lähetämme linkin
   raporttiin myös sähköpostiisi. Jos viestiä ei näy, tarkista roskapostikansio." / en
   "We'll also send a link to the report to your email. If you don't see it, check your spam
   folder." (The mail goes out after the response, and the per-recipient limit can skip it:
   never say it has been sent.)
6. **`insufficient`** / **`failed`**: §5.2 / §5.1. Offer "Tee uusi kartoitus" / "Start a new
   assessment", which clears `bv:assessment:flow`.
7. **On load**, if `bv:assessment:flow` exists, resume: call status and continue from that
   state (polling, preview or report). A `404` clears it and shows the form.
8. **After a `ready` result** too, locked and unlocked, offer the same "Tee uusi kartoitus" /
   "Start a new assessment" control as a secondary button at the end: below the unlock form
   (locked) or after the report's next step (unlocked). It clears `bv:assessment:flow` and
   shows the empty form, so a visitor can assess a second site in the same tab. On the report
   page (§4.2) the same control is a link to `/kartoitus` (en `/en/assessment`).

### 4.2 Report page `/kartoitus/raportti#<token>`
The emailed links point here, as does a link from the flow if you add one.

On load, **in this order**:
1. Read the token from `location.hash` (strip the `#`). If there is one:
   1. **store it first** in `sessionStorage` under `bv:assessment:report` as
      `{"assessment_id": null, "token": "<token>"}`;
   2. **then** remove the fragment with
      `history.replaceState(null, "", location.pathname + location.search)`.
2. If there is no fragment, read `bv:assessment:report` from `sessionStorage`. This is what
   makes **F5 / reload** work after step 1.2 has removed the fragment. If neither exists:
   show fi "Linkistä puuttuu tunniste. Avaa linkki uudelleen sähköpostistasi." / en "This
   link is incomplete. Open it again from your email."
3. `GET /v1/assessment/bizvision/report` with the token (§2.3). On `200`, write the response's
   `assessment_id` into the stored object (needed for unlock).
4. Render by state:
   - `unlocked` → the report (§5.2);
   - `ready`, locked → preview + unlock form; unlock uses the stored `assessment_id`;
   - in progress → poll status (§2.2) with the stored id, as in the flow;
   - `insufficient` / `failed` → as in the flow.
5. `404` → fi "Linkki on vanhentunut tai virheellinen. Raportit ovat avattavissa 90 päivää."
   / en "This link has expired or is not valid. Reports can be opened for 90 days." plus a
   link to `/kartoitus`. Remove `bv:assessment:report`.

Do not render the token anywhere, do not put it in links, and do not send it to analytics.

### 4.3 Unlock form
Fields: name (fi "Nimi" / en "Name"), email (fi "Sähköposti" / en "Email"), two checkboxes,
honeypot (§4.4), submit (fi "Avaa koko raportti" / en "Open the full report").

Checkbox texts **verbatim**:
- **Required**, unchecked by default, the words "tietosuojaseloste"/"privacy notice" in the
  sentence after it, or a separate link line, linking `https://www.bizvision.fi/tietosuoja` /
  `https://www.bizvision.fi/en/privacy`:
  - fi: **Lähetä raportti sähköpostiini. BizVision voi olla minuun yhteydessä raportin
    tiimoilta.**
  - en: **Send the report to my email. BizVision may contact me about the report.**
  - Suggested link line: fi "Lue tietosuojaseloste." / en "Read the privacy notice."
- **Optional**, **unchecked by default**:
  - fi: **Saa lähettää yhden muistutusviestin**
  - en: **Send me one reminder email about the assessment**

Map `contact_consent` to the required box and `reminder_consent` to the optional one. The
submit button stays enabled; the required box is validated client-side and by the API (`422`,
`fields: ["contact_consent"]`).

### 4.4 Honeypot `fax`
In both the form and the unlock form: an input named `fax`, labelled "Fax" (screen-reader
users are told to leave it empty: fi "Jätä tämä kenttä tyhjäksi" / en "Leave this field
empty"), **visually hidden** with an off-screen class (`position:absolute; left:-10000px;
width:1px; height:1px; overflow:hidden`), `tabIndex={-1}`, `autoComplete="off"`, and
`aria-hidden` on the wrapper. Not `display:none` / `hidden` alone, which some bots skip. Send
its value as `fax` in the JSON (normally `""`). A bot that fills it gets a normal-looking
answer and nothing happens.

### 4.5 Unsubscribe page `/kartoitus/lopeta#<token>`
Same fragment handling as §4.2 (store first in `sessionStorage` under
`bv:assessment:unsubscribe`, then `replaceState`; reload reads storage).
What the button does: no reminder is sent to this address on any assessment that is still
stored (the reminder from this link has normally gone out already). It does not stop report
emails the person asks for later.

Show fi "Haluatko, ettemme lähetä sinulle muistutusviestejä?" / en "Do you want us to stop
sending you reminder emails?" and a button fi "Peru muistutusviestit" / en "Stop reminder
emails". **Nothing is sent on load.** On click → §2.5:
- `204` → fi "Valmis. Emme lähetä sinulle muistutusviestejä." / en "Done. We won't send you
  reminder emails."
- `404` → fi "Linkki on vanhentunut tai virheellinen." / en "This link has expired or is not
  valid."

### 4.6 Bot pages `/bot` and `/en/bot` (approved 2026-12-07)
The crawler's user agent is `BizVisionBot/1.0 (+https://bizvision.fi/bot)`, so
`https://bizvision.fi/bot` must reach the Finnish page. Text, verbatim:

**fi**

> # BizVisionBot
> BizVisionBot on BizVision Oy:n verkkolukija. Se lukee verkkosivuston julkisia sivuja kahdessa
> tilanteessa: kun joku pyytää sivustosta tekoälyautomaation kartoituksen osoitteessa
> bizvision.fi/kartoitus, ja kun BizVisionin asiakas haluaa oman sivustonsa sisällön
> chat-avustajansa tietopohjaksi.
>
> ## Mitä se tekee
> - Kartoituksessa se lukee pyydetyltä sivustolta enintään 15 julkista sivua sekä
>   robots.txt-tiedoston ja enintään viisi sivukarttaa yhdellä käynnillä, enintään noin 25
>   sekunnin ajan.
> - Se ei täytä lomakkeita, ei kirjaudu sisään eikä lataa PDF-tiedostoja.
> - Se noudattaa sivuston robots.txt-tiedostoa.
> - Kartoitusta varten luettu teksti säilytetään 7 päivää, ja se poistetaan seuraavassa
>   päivittäisessä siivouksessa. Jos sama sivusto kartoitetaan uudelleen sinä aikana, lukija
>   ei yleensä käy sivustolla uudelleen.
>
> ## Näin estät sen
> Lisää sivustosi robots.txt-tiedostoon:
>
>     User-agent: BizVisionBot
>     Disallow: /
>
> Kun lukija on estetty, sivustosta ei tehdä kartoitusta.
>
> ## Yhteystiedot
> Kysymykset ja pyynnöt: info@bizvision.fi

**en**

> # BizVisionBot
> BizVisionBot is BizVision Oy's web reader. It reads a website's public pages in two cases:
> when someone requests an AI automation assessment of the site at bizvision.fi/kartoitus,
> and when a BizVision customer wants their own site's content as the knowledge base for
> their chat assistant.
>
> ## What it does
> - For an assessment, it reads at most 15 public pages of the requested site, plus
>   robots.txt and up to five sitemap files, in one visit, for at most about 25 seconds.
> - It does not fill in forms, log in or download PDF files.
> - It follows the site's robots.txt.
> - Text read for an assessment is kept for 7 days and deleted at the next daily cleanup. If
>   the same site is assessed again within that time, the reader usually does not visit
>   again.
>
> ## How to block it
> Add this to your site's robots.txt:
>
>     User-agent: BizVisionBot
>     Disallow: /
>
> When the reader is blocked, no assessment of the site is made.
>
> ## Contact
> Questions and requests: info@bizvision.fi

---

## 5. Rendering and behaviour

### 5.1 Visitor messages for errors (approved 2026-12-07)

| case | fi | en |
|---|---|---|
| create `403 forbidden` | Kartoitus ei ole juuri nyt käytettävissä. Kokeile myöhemmin uudelleen tai varaa maksuton tekoälyauditointi. | The assessment is not available right now. Please try again later or book the free AI audit. |
| `invalid_url` | Tarkista verkkosivun osoite, esimerkiksi esimerkki.fi. | Check the website address, for example example.com. |
| `rate_limited` (create or unlock) | Tästä verkosta on tehty jo useita kartoituksia. Kokeile uudelleen myöhemmin. | Several assessments have already been made from this network. Please try again later. |
| `daily_cap` | Kartoituksia on tänään tehty enimmäismäärä. Kokeile huomenna uudelleen tai varaa maksuton tekoälyauditointi. | Today's assessments are fully booked. Please try again tomorrow or book the free AI audit. |
| `unavailable`, other 5xx, network | Palvelu on tilapäisesti poissa käytöstä. Kokeile hetken päästä uudelleen. | The service is temporarily unavailable. Please try again shortly. |
| status `403` on the report page | as `unavailable` | |
| `failed` + `unreachable` | Emme saaneet yhteyttä sivustoon. Tarkista osoite ja kokeile uudelleen. | We could not reach the website. Check the address and try again. |
| `failed` + `blocked` | Sivusto esti lukemisen, joten emme voineet tehdä kartoitusta. | The website blocked our reader, so we could not make the assessment. |
| `failed` + `robots_disallowed` | Sivuston asetukset (robots.txt) eivät salli sen lukemista, joten emme tehneet kartoitusta. | The website's settings (robots.txt) do not allow reading it, so we did not make the assessment. |
| `failed` + `internal` | Kartoituksessa tapahtui virhe. Kokeile uudelleen. | Something went wrong with the assessment. Please try again. |

Wherever "maksuton tekoälyauditointi" / "the free AI audit" appears, link it to
`https://www.bizvision.fi/ai-audit` / `https://www.bizvision.fi/en/ai-audit`. A `failed` or
`insufficient` result always offers that link too. Never show the raw `error_code`.

### 5.2 Showing results
- **Plain text only.** Every string from the API is rendered as React text. Never
  `dangerouslySetInnerHTML`, never Markdown. Use `white-space: pre-line` for line breaks.
- **Hours** as a range with an en dash, labelled as an estimate: fi `2–4 h/vko (arvio)`,
  en `2–4 h/week (estimate)`. Finnish uses a decimal comma: `0,5–1,5 h/vko`. Format with
  `Intl.NumberFormat(locale, {maximumFractionDigits: 1})`.
- **Package**: show `package_name`; `package` may pick an icon.
- `builds_on_existing`: show only when non-empty.
- **Preview** (locked): `title`, `company_summary`, `first_opportunity` in full, then
  `other_titles` as locked items (fi "Avaa koko raportti nähdäksesi loput" / en "Unlock the
  full report to see the rest").
- **Report**: `title`; section "Yrityksesi lyhyesti" / "Your company in brief"
  (`company_summary`); "Mahdollisuudet" / "Opportunities" (each `Opportunity`);
  `pain_point_note` under "Kertomasi aikaa vievä työ" / "What you told us takes time",
  **only if non-empty**; "Mistä aloittaa" / "Where to start" (`where_to_start.process_name` +
  `reason`); "Seuraava askel" / "Next step" (`next_step.text` and a button to
  `next_step.audit_url`); `honest_note` at the end, muted.
- **Insufficient**: `message`, then `next_step` as above.
- The **only** link from API data is `next_step.audit_url`; render it only if it starts with
  `https://`.
- The report's text is in `view.language`, which can differ from the page's locale (an `en`
  report opened on a Finnish page). Show it as it is; page chrome follows the page locale; set
  `lang` on the report container to `view.language`.

### 5.3 Polling
- Every **3 s** while the status is `pending`, `crawling`, `analysing` or `writing`; stop on
  `ready`, `insufficient` or `failed`. One request at a time (no overlapping polls). Stop
  while the tab is hidden (`visibilitychange`) and poll at once when it is visible again.
- After **3 min** without a terminal state, add fi "Tämä kestää tavallista kauemmin." / en
  "This is taking longer than usual." and keep polling.
- After **5 min** without a terminal state, **stop polling** and show an error:
  fi "Kartoitus ei valmistunut odotetussa ajassa. Voit tarkistaa tilanteen uudelleen tästä
  välilehdestä." / en "The assessment did not finish in the expected time. You can check again
  from this tab." with a button fi "Tarkista uudelleen" / en "Check again". The button makes
  **one** status call: a terminal state is shown; an unfinished one restarts polling (with a
  new 5-minute limit). **Do not promise an email**: none is sent before unlock.
- A network error or 5xx during polling: retry on the next tick; these count toward the 5
  minutes. A `404` ends polling with the expired-link message (§4.2 step 5).

### 5.4 Requests in general
- Disable the submit button while a request is in flight; prevent double submits.
- `429`: show the message; you may show the wait from `Retry-After` rounded up to minutes.
- Do not retry create or unlock automatically.

---

## 6. Acceptance checklist (site repo)

**Form**
- [ ] `/kartoitus` and `/en/assessment` show the form with all fields from §3, labels in the
      page locale, sizes with en dashes, `visitor_has` as four checkboxes, the 500-char
      counter.
- [ ] Hidden `fax` field in both forms, per §4.4 (not reachable by Tab, not visible, read as
      "leave empty" by a screen reader).
- [ ] Create sends exactly the §2.1 body; `language` matches the page locale.
- [ ] Create `403` shows the "not available right now" text with the audit link (testable now:
      the API answers 403 until launch).
- [ ] Each error in §5.1 is shown with its text (mock fixtures from `errors.json`).

**Flow**
- [ ] `{assessment_id, token}` stored in `sessionStorage` `bv:assessment:flow`, nothing in
      `localStorage` or cookies.
- [ ] Reload during progress resumes polling; reload after unlock shows the report.
- [ ] Progress copy per status and "noin 1–2 minuuttia" / "about 1–2 minutes"; no promise
      about closing the tab.
- [ ] Polling: 3 s, one at a time, paused while hidden, "taking longer" at 3 min, stops at 5
      min with the error and the "Check again" button, which makes one call and resumes if
      still running. No email promise.
- [ ] Ready-locked shows the preview only (fixture `ready-locked.json`), with the unlock form.
- [ ] Unlock checkbox texts verbatim; the required one with the privacy-notice link; the
      optional one unchecked by default; `contact_consent` and `reminder_consent` mapped
      correctly.
- [ ] After unlock the full report (fixtures `ready-unlocked.json`, `ready-unlocked-en.json`)
      and the "we'll also send a link" line (never "we have sent").
- [ ] `pain_point_note` section hidden when empty; `builds_on_existing` hidden when empty.
- [ ] Hours formatted per locale with "(arvio)" / "(estimate)".
- [ ] `insufficient` and each `failed-*` fixture show their texts and the audit link.

**Report page**
- [ ] `/kartoitus/raportti#<token>`: the token is stored in `sessionStorage`
      `bv:assessment:report` **before** `replaceState` removes the fragment; the address bar
      then shows no fragment.
- [ ] **F5 after opening an emailed link shows the report again** (reads storage), not
      "expired".
- [ ] Opening with no fragment and no storage shows the "link incomplete" text.
- [ ] A locked report (view token) shows the preview and the unlock form, which works using
      the `assessment_id` from the response.
- [ ] `404` shows the expired-link text and clears the stored token.
- [ ] `noindex`, `Referrer-Policy: no-referrer`; not in the sitemap.
- [ ] Analytics: page view without the fragment (check the network tab: no request contains
      the token); no `console` output with the token.

**Unsubscribe page**
- [ ] Fragment handled like the report page (store first, then `replaceState`; reload works).
- [ ] Nothing is sent on load; the button sends one POST; `204` and `404` texts.
- [ ] `noindex`, `Referrer-Policy: no-referrer`.

**General**
- [ ] All API calls from the browser; none from server code.
- [ ] Token only in the `X-Assessment-Token` header, never in an API URL.
- [ ] CSP `connect-src` allows `https://agents.bizvision.fi`.
- [ ] No `dangerouslySetInnerHTML` / Markdown rendering of API text.
- [ ] Vercel previews run on the mock (fixtures); no preview calls the production API.
- [ ] `/bot` and `/en/bot` pages exist (§4.6), and `https://bizvision.fi/bot` (no `www`, the
      address in the crawler's user agent) redirects to the bot page.
- [ ] Sitemap entries for the assessment and bot pages exist behind one switch, **off**.
- [ ] Chat widget still present on the assessment pages.
- [ ] Keyboard and screen reader: the form, the checkboxes, progress (a polite live region
      announcing each step, not every poll) and the report headings work.
- [ ] Real iPhone Safari and Android Chrome: form, progress, unlock, report link from the
      email app, F5 on the report page.

---

## 7. Testing against a real API
- **Local**: run the API from `bizvision-agents` (`uv run uvicorn api.main:app --port 8000`)
  with the `bizvision` tenant's local config (enabled, origin `http://localhost:3000`), and
  point the site at `http://localhost:8000` through an env var (e.g.
  `NEXT_PUBLIC_ASSESSMENT_API`). Real runs cost about EUR 0.10 each; use the mock by default.
- **Production**: only after launch, by the owner.
