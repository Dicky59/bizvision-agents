"""The emailed link, taken from the mails as sent, records the opening (launch step 4).

The link's token comes out of the rendered messages (text part and HTML part), not from
`tokens.derive`, so a mismatch between what the mail carries and what unlock stores is caught.
The lead notification's link carries the view token and never counts.
"""

import re
from html.parser import HTMLParser

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.deps import ApiDeps
from core.notify.sender import EmailMessage, SendResult
from tests.api_helpers import client_for
from tests.test_api_assessment import (
    PERSON,
    FakeRunner,
    create,
    finish,
    rows,
    secret,  # noqa: F401  (autouse fixture: sets the token secret)
    tenant,
    with_token,
)

SM = async_sessionmaker[AsyncSession]


class Outbox:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []

    async def send(self, message: EmailMessage) -> SendResult:
        self.messages.append(message)
        return SendResult(ok=True)


class Hrefs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found += [v for k, v in attrs if tag == "a" and k == "href" and v]


def fragment(url: str) -> str:
    assert "#" in url
    return url.split("#", 1)[1]


def text_token(text: str) -> str:
    [url] = re.findall(r"https://\S+#\S+", text)
    return fragment(url)


def html_token(html: str | None) -> str:
    assert html
    page = Hrefs()
    page.feed(html)
    [url] = [h for h in page.found if "#" in h]
    return fragment(url)


async def test_the_token_in_the_report_email_records_the_opening_and_the_lead_mails_does_not(
    sessionmaker: SM,
) -> None:
    outbox = Outbox()
    api = ApiDeps(
        sessionmaker=lambda: sessionmaker,
        job_runner=lambda: FakeRunner(),
        sender=lambda: outbox,
        notify_backoff=(0.0,),
    )
    async with tenant(sessionmaker) as t, client_for(api) as c:
        made = (await create(c, t)).json()
        await finish(sessionmaker, t.id, made["assessment_id"])
        url = f"/v1/assessment/{t.slug}/{made['assessment_id']}/unlock"
        opened = await c.post(url, json=PERSON, headers=with_token(made["token"]))
        assert opened.status_code == 200
        [visitor] = [m for m in outbox.messages if m.to == PERSON["email"]]
        [notification] = [m for m in outbox.messages if m.to != PERSON["email"]]
        by_token = f"/v1/assessment/{t.slug}/report"

        async def opened_at() -> object:
            [row] = await rows(sessionmaker, t.id)
            return row.email_link_opened_at

        assert await opened_at() is None  # sending or reading the mail is not an opening

        # the lead notification's link is the view token: the report shows, nothing is recorded
        view = text_token(notification.text)
        assert view == made["token"]
        shown = await c.get(by_token, headers=with_token(view))
        assert shown.status_code == 200 and shown.json()["report"] is not None
        assert await opened_at() is None

        # both parts of the visitor's mail carry the same token, and it is not the view token
        emailed = text_token(visitor.text)
        assert html_token(visitor.html) == emailed and emailed != view
        shown = await c.get(by_token, headers=with_token(emailed))
        assert shown.status_code == 200 and shown.json()["report"] is not None
        assert await opened_at() is not None


@pytest.mark.parametrize("part", ["text", "html"])
async def test_each_part_of_the_visitors_mail_carries_the_emailed_token(
    sessionmaker: SM, part: str
) -> None:
    outbox = Outbox()
    api = ApiDeps(
        sessionmaker=lambda: sessionmaker,
        job_runner=lambda: FakeRunner(),
        sender=lambda: outbox,
        notify_backoff=(0.0,),
    )
    async with tenant(sessionmaker) as t, client_for(api) as c:
        made = (await create(c, t)).json()
        await finish(sessionmaker, t.id, made["assessment_id"])
        url = f"/v1/assessment/{t.slug}/{made['assessment_id']}/unlock"
        await c.post(url, json=PERSON, headers=with_token(made["token"]))
        [visitor] = [m for m in outbox.messages if m.to == PERSON["email"]]
        token = text_token(visitor.text) if part == "text" else html_token(visitor.html)
        await c.get(f"/v1/assessment/{t.slug}/report", headers=with_token(token))
        [row] = await rows(sessionmaker, t.id)
        assert row.email_link_opened_at is not None
