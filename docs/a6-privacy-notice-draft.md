# A6 — privacy notice draft: the assessment (for the owner's review)

**For:** `https://www.bizvision.fi/tietosuoja` and `https://www.bizvision.fi/en/privacy`. The
owner reviews, edits and publishes; this file is a draft and is not the published notice.

**How to use:** merge the sections below into the existing notice (they add a new purpose and
extend the processors and storage sections). Lines marked **TODO (owner)** are facts I could
not verify from the code; they must be checked before publishing, not guessed.

After publishing, set `handoff.privacy_notice_version: "2026-12"` in `tenants/bizvision.yaml`
and store it in the same change that enables the assessment (launch runbook step 3), so every
assessment lead records the notice that was shown.

**Every statement below was checked against the code on 2026-12-07** (sources in the last
section). If the code changes, re-check this list.

---

## Suomeksi

### Tekoälyautomaation kartoitus (bizvision.fi/kartoitus)

**Tarkoitus.** Teemme pyynnöstäsi automaattisen kartoituksen siitä, miten tekoäly voisi säästää
aikaa yrityksessäsi. Kartoitus perustuu ilmoittamaasi verkkosivustoon ja lomakkeen tietoihin.
Kun avaat koko raportin, lähetämme linkin siihen sähköpostiisi ja voimme olla sinuun yhteydessä
raportin tiimoilta. Jos annat erillisen luvan, lähetämme yhden muistutusviestin.

**Mitä tietoja käsittelemme**
- Lomakkeen tiedot: verkkosivuston osoite, toimiala, yrityksen koko, vapaamuotoinen kuvaus
  siitä, mikä vie aikaa (jos kirjoitit sen), ja tieto siitä, mitä sivustollasi jo on
  (esimerkiksi chat tai ajanvaraus), jos valitsit niitä.
- Kartoituksen tulos: sivustosi perusteella tekoälyllä laadittu raportti.
- Sivustosi julkisten sivujen teksti, jonka verkkolukijamme BizVisionBot lukee kartoitusta
  varten. Julkisilla sivuilla voi olla henkilötietoja (esimerkiksi yhteyshenkilöiden nimiä).
- Kun avaat koko raportin: nimesi ja sähköpostiosoitteesi, valintaruutujen valinnat ja niiden
  ajankohta sekä se, minkä version tästä selosteesta näit.
- Tieto siitä, milloin raporttisähköposti lähetettiin, oletko avannut sähköpostissa olleen
  linkin (avaus kirjataan vain sähköpostin linkistä, ei selaimessa avatusta raportista),
  milloin muistutus lähetettiin ja oletko perunut sen.
- Kartoituksen kustannus (euroina), ilman henkilötietoja.

**Oikeusperuste**
- Raportin laatiminen, näyttäminen ja lähettäminen sähköpostiisi sekä yhteydenotto raportin
  tiimoilta: pyyntösi perusteella tehtävä toimenpide (EU:n tietosuoja-asetus, 6 artiklan 1
  kohdan b alakohta) ja oikeutettu etumme vastata pyytämääsi kartoitukseen (f alakohta).
- Yksi muistutusviesti: suostumuksesi (a alakohta). Voit perua sen milloin tahansa
  muistutusviestin linkistä tai kirjoittamalla osoitteeseen info@bizvision.fi.
- Sivustosi julkisten sivujen lukeminen: oikeutettu etumme tehdä pyytämäsi kartoitus (f
  alakohta).

**Säilytysajat**
- Kartoitus, jota ei avattu kokonaan: 7 päivää luomisesta.
- Avattu raportti ja sen tiedot: 90 päivää avaamisesta. Sen jälkeen raporttilinkit lakkaavat
  toimimasta.
- Nimi, sähköpostiosoite ja yhteydenottotiedot (liidi): 365 päivää.
- Sivuston julkisten sivujen teksti: 7 päivää.
- Kustannustiedot säilytetään ilman henkilötietoja.
- Poistamme tiedot säilytysajan päätyttyä seuraavassa päivittäisessä ajossa. Voit pyytää tietojesi poistamista
  aiemmin osoitteesta info@bizvision.fi.

**Sähköpostit.** Lähetämme sinulle enintään raporttilinkin ja, jos annoit luvan, yhden
muistutuksen. Viestien sisältö on vakioteksti ja linkki. Saman osoitteen viestimäärää rajoitetaan
väärinkäytösten estämiseksi; rajat lasketaan edellä mainituista tiedoista, emmekä pidä
erillistä osoiteluetteloa.

**Selaimen tallennustila.** Kartoitussivu tallentaa kartoituksen tunnisteen selaimen
istuntokohtaiseen tallennustilaan (sessionStorage), jotta kartoitus jatkuu, jos lataat sivun
uudelleen. Tieto poistuu, kun suljet välilehden. Kartoitus ei käytä evästeitä.

**IP-osoitteet.** Palvelimemme käyttää IP-osoitettasi vain väärinkäytösten estämiseen
(pyyntöjen määrän rajoittamiseen), muistissa ja peitetyssä muodossa, josta osoitetta ei voi
palauttaa. Tieto poistetaan, kun viimeisestä pyynnöstäsi on kulunut vuorokausi (seuraavan
palvelimen käsittelemän pyynnön yhteydessä), tai viimeistään palvelun uudelleenkäynnistyksessä. Palvelimen lokeihin IP-osoitteita ei tallenneta.
**TODO (owner):** verkkosivuston ylläpitäjä (Vercel) käsittelee IP-osoitteita omissa
lokeissaan; tarkista, kuvaako nykyinen seloste tämän, ja lisää Vercel käsittelijäksi, jos se
puuttuu.

**Käsittelijät ja siirrot**
- **Anthropic** (tekoälymalli): saa sivustosi julkisten sivujen tekstin ja lomakkeen tiedot
  (toimiala, koko, kuvaus, valinnat) raportin laatimista varten. Ei saa nimeäsi eikä
  sähköpostiosoitettasi. **TODO (owner):** käsittelypaikka ja siirtoperuste (esim. EU:n ja
  Yhdysvaltojen välinen tietosuojakehys tai vakiolausekkeet) Anthropicin sopimuksesta.
- **Resend** (sähköpostin lähetys): saa sähköpostiosoitteesi ja viestin. **TODO (owner):**
  tietojen käsittelyalue ja siirtoperuste Resendin sopimuksesta ja hallintapaneelista.
- **Neon** (tietokanta, Frankfurt, EU).
- **Hetzner** (palvelin, Helsinki, EU).
- **TODO (owner):** liidi-ilmoitus tulee osoitteeseen info@bizvision.fi; tarkista, että
  sähköpostipalvelusi on selosteessa käsittelijänä.

Kartoitus ei käytä automaattista päätöksentekoa tai profilointia, jolla olisi sinuun
oikeusvaikutuksia.

---

## In English

### AI automation assessment (bizvision.fi/en/assessment)

**Purpose.** At your request we make an automated assessment of how AI could save time in
your company, based on the website you enter and the form details. When you unlock the full
report, we email you a link to it and may contact you about the report. With your separate
consent, we send one reminder.

**What we process**
- The form: the website address, industry, company size, a free-text description of what
  takes time (if you wrote one), and what your website already has (such as a chat or online
  booking), if you ticked any.
- The result: a report written with AI from your website.
- The text of your website's public pages, read for the assessment by our web reader
  BizVisionBot. Public pages can contain personal data (such as names of contact persons).
- When you unlock the full report: your name and email address, your checkbox choices and
  when you made them, and which version of this notice you saw.
- When the report email was sent, whether you opened the link in that email (recorded only
  for the emailed link, not for the report opened in your browser), when a reminder was sent
  and whether you cancelled it.
- The cost of the assessment (in euros), without personal data.

**Legal basis**
- Writing, showing and emailing the report, and contacting you about it: steps taken at
  your request (GDPR Article 6(1)(b)) and our legitimate interest in answering the assessment
  you asked for (Article 6(1)(f)).
- One reminder email: your consent (Article 6(1)(a)). You can withdraw it at any time with
  the link in the reminder or by writing to info@bizvision.fi.
- Reading your website's public pages: our legitimate interest in making the assessment you
  requested (Article 6(1)(f)).

**Retention**
- An assessment that was not unlocked: 7 days from creation.
- An unlocked report and its data: 90 days from unlocking. After that the report links stop
  working.
- Your name, email address and contact details (lead): 365 days.
- The text of the website's public pages: 7 days.
- Cost data is kept without personal data.
- Data is deleted in the daily run after its retention period ends. You can ask us to delete your data
  earlier at info@bizvision.fi.

**Emails.** We send you at most the report link and, if you consented, one reminder. The
messages are fixed text and a link. The number of messages to one address is limited to
prevent abuse; the limits are computed from the data listed above, and we keep no separate
list of addresses.

**Browser storage.** The assessment page stores the assessment's identifier in your
browser's session storage (sessionStorage), so the assessment continues if you reload the
page. It is removed when you close the tab. The assessment uses no cookies.

**IP addresses.** Our server uses your IP address only to prevent abuse (limiting the number
of requests), in memory and in a masked form from which the address cannot be recovered. It is
removed once a day has passed since your last request (when the server next handles a
request), or at the latest when the service restarts. IP
addresses are not written to the server's logs.
**TODO (owner):** the website host (Vercel) processes IP addresses in its own logs; check
that the current notice covers this, and add Vercel as a processor if it is missing.

**Processors and transfers**
- **Anthropic** (AI model): receives the text of your website's public pages and the form
  details (industry, size, description, choices) to write the report. It does not receive
  your name or email address. **TODO (owner):** processing location and transfer mechanism
  (e.g. the EU–US Data Privacy Framework or standard contractual clauses) from Anthropic's
  terms.
- **Resend** (email delivery): receives your email address and the message. **TODO (owner):**
  data region and transfer mechanism from Resend's terms and dashboard.
- **Neon** (database, Frankfurt, EU).
- **Hetzner** (server, Helsinki, EU).
- **TODO (owner):** the lead notification goes to info@bizvision.fi; check that your mail
  provider is listed as a processor.

The assessment involves no automated decision-making or profiling with legal effects on you.

---

## Sources (what each statement rests on, checked 2026-12-07)

| statement | where |
|---|---|
| form fields stored | `assessments` columns (spec §6); `api/routers/assessment.py` `CreateRequest` |
| page text kept 7 days, not tenant-bound | `core/assessments/crawl_cache.py` `CACHE_TTL` |
| not unlocked: 7 days; unlocked: 90 days from unlock | `repository.LOCKED_RETENTION`; `report_retention_days` in `tenants/bizvision.yaml` |
| lead 365 days | `handoff.lead_retention_days` |
| daily deletion | systemd `bv-cleanup.timer` (ADR-008), `bv cleanup` |
| link-open recorded only for the emailed token | `api/routers/assessment.py` `_show`, ADR-009 |
| consent timestamp and notice version | `leads.consent_at`, `leads.privacy_notice_version` |
| per-recipient limits computed, no list | `repository.recipient_may_be_mailed`, `recipient_may_be_reminded` |
| cost without personal data | `assessments.cost_eur`, `usage_events` (ids, tokens, cost) |
| sessionStorage only, no cookies | `docs/a6-api-contract.md` §4 (the site must follow it) |
| IPs: memory only, keyed hash, pruned (idle 24 h, checked at most every 10 min while requests come in; all gone at restart), never logged | `api/ratelimit.py` (`ip_key`, `prune`), ADR-008 log tests; `deploy/Caddyfile` filter; uvicorn `--no-proxy-headers` |
| Anthropic gets page text and form inputs, not name/email | `agents/assessment/` prompts take profile, form and pages only; unlock data never reaches the pipeline |
| Resend gets the address and fixed text | `core/notify/assessment.py` |
| Neon Frankfurt | ADR-001 (AWS eu-central-1) |
| Hetzner Helsinki | ADR-008 |

**Server check before publishing (owner, launch runbook step 0):** that the Caddy and API
logs hold no visitor IPs, as the code says.
