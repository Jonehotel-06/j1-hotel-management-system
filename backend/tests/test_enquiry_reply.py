"""Issue 1 — staff reply to a guest enquiry by email.

The desk must be able to answer an enquiry from inside the Enquiries page. The
tests below pin the parts that can silently go wrong in production:

    * the recipient is the ENQUIRY's own email, never one supplied by the caller;
    * a send that the provider refused is reported as NOT sent (``sent: false``)
      and stays retryable — it must never be reported as delivered;
    * a repeated submit (double click, retry after a timeout) does not email the
      guest twice;
    * header injection cannot smuggle Bcc/Cc recipients;
    * an enquiry without an email address is refused with a clear reason;
    * the history the page renders is the same record the audit log shows.

Provider calls are mocked at ``send_email_safe`` — no SMTP is contacted.
"""
from __future__ import annotations

from unittest import mock

from apps.enquiries.models import Enquiry
from apps.notifications.email_models import EmailLog
from .base import BaseAPITestCase
from .factories import make_staff

SEND_SITE = "apps.core.emails.send_email_safe"

PAYLOAD = {
    "subject": "Re: Your enquiry",
    "message": "Good afternoon. Yes, we have a room available for your dates.",
}


def make_enquiry(**overrides):
    values = {
        "name": "Ada Obi",
        "email": "ada.obi@example.test",
        "phone": "+2348000000000",
        "subject": "Room availability",
        "message": "Do you have a room for 12 December?",
        "status": Enquiry.Status.NEW,
    }
    values.update(overrides)
    return Enquiry.objects.create(**values)


class EnquiryReplyTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.staff = make_staff(role="RECEPTIONIST", email="desk@example.test")
        self.auth(self.staff)
        self.enquiry = make_enquiry()
        self.url = f"/api/admin/enquiries/{self.enquiry.pk}/reply/"

    def _sent_log(self, **kwargs):
        log = mock.Mock()
        log.status = EmailLog.Status.SENT
        log.pk = 1
        log.error_message = ""
        log.error_class = ""
        return log

    def test_reply_is_addressed_to_the_enquiry_email_and_recorded(self):
        with mock.patch(
            SEND_SITE, return_value=self._sent_log()
        ) as sender:
            response = self.client.post(self.url, PAYLOAD, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["data"]["sent"], response.data)
        # The recipient is the enquiry's own address — not the caller's choice.
        args, _ = sender.call_args
        self.assertEqual(args[2], ["ada.obi@example.test"])

        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.status, Enquiry.Status.IN_PROGRESS)
        replies = self.enquiry.email_events["staff_replies"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["recipient"], "ada.obi@example.test")
        self.assertTrue(replies[0]["sent"])

    def test_caller_cannot_redirect_the_recipient(self):
        payload = dict(PAYLOAD, to=["attacker@example.test"], email="attacker@example.test")
        with mock.patch(
            SEND_SITE, return_value=self._sent_log()
        ) as sender:
            response = self.client.post(self.url, payload, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        args, _ = sender.call_args
        self.assertEqual(args[2], ["ada.obi@example.test"])

    def test_provider_failure_is_reported_truthfully_and_stays_retryable(self):
        failed = mock.Mock()
        failed.status = EmailLog.Status.FAILED
        failed.pk = 2
        failed.error_message = "SMTP connection refused"
        failed.error_class = "SMTPConnectError"
        with mock.patch(SEND_SITE, return_value=failed):
            response = self.client.post(self.url, PAYLOAD, format="json")

        # 200 (not 5xx): the API client treats 5xx as "outcome unknown", and the
        # composer must stay usable so the desk can retry immediately.
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertFalse(data["sent"])
        self.assertIn("NOT sent", response.data["message"])

        self.enquiry.refresh_from_db()
        # The enquiry must NOT look answered just because the send was attempted.
        self.assertEqual(self.enquiry.status, Enquiry.Status.NEW)
        reply = self.enquiry.email_events["staff_replies"][0]
        self.assertFalse(reply["sent"])

    def test_repeated_submit_does_not_email_the_guest_twice(self):
        with mock.patch(
            SEND_SITE, return_value=self._sent_log()
        ) as sender:
            first = self.client.post(self.url, dict(PAYLOAD, idempotency_key="reply-1"), format="json")
            second = self.client.post(self.url, dict(PAYLOAD, idempotency_key="reply-1"), format="json")

        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(sender.call_count, 1, "the same reply must not be sent twice")
        self.assertTrue(second.data["data"].get("idempotent"))

        self.enquiry.refresh_from_db()
        self.assertEqual(len(self.enquiry.email_events["staff_replies"]), 1)

    def test_header_injection_in_the_subject_is_refused(self):
        payload = dict(PAYLOAD, subject="Re: your enquiry\r\nBcc: attacker@example.test")
        with mock.patch(SEND_SITE) as sender:
            response = self.client.post(self.url, payload, format="json")

        self.assertEqual(response.status_code, 400, response.data)
        sender.assert_not_called()

    def test_enquiry_without_an_email_address_cannot_be_replied_to(self):
        enquiry = make_enquiry(email="", name="Walk-in")
        url = f"/api/admin/enquiries/{enquiry.pk}/reply/"
        with mock.patch(SEND_SITE) as sender:
            response = self.client.post(url, PAYLOAD, format="json")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("email", str(response.data).lower())
        sender.assert_not_called()

    def test_a_role_without_enquiry_access_is_denied(self):
        outsider = make_staff(role="HOUSEKEEPING", email="hk@example.test")
        self.auth(outsider)
        with mock.patch(SEND_SITE) as sender:
            response = self.client.post(self.url, PAYLOAD, format="json")

        self.assertEqual(response.status_code, 403, response.data)
        sender.assert_not_called()

    def test_get_returns_the_history_the_page_renders(self):
        with mock.patch(
            SEND_SITE, return_value=self._sent_log()
        ):
            self.client.post(self.url, PAYLOAD, format="json")

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        history = response.data["data"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["subject"], PAYLOAD["subject"])

    def test_oversized_body_is_refused_before_any_send(self):
        with mock.patch(SEND_SITE) as sender:
            response = self.client.post(
                self.url, dict(PAYLOAD, message="x" * 8001), format="json"
            )
        self.assertEqual(response.status_code, 400, response.data)
        sender.assert_not_called()
