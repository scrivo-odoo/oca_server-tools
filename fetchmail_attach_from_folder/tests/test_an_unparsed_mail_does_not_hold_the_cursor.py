# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A mail that cannot be parsed does not hold the cursor of its folder, and is not lost.

A mail that fails to be taken in stops the unbroken run of mail that the cursor counts, so the next pass reads it again: the right thing when what failed may pass (the mailbox did not
answer, the books refused for a moment). A mail whose own bytes cannot be parsed gives the same failure at every pass, and the folder stops at it for good. What the tests expect comes from
these sentences, not from the code under test:

- a mail is "unparsed" when it fails and parsing its bytes fails again; a mail that parses and fails later (the books, the mailbox) is not, and holds the cursor as before;
- an unparsed mail is handed to `_keep_unparsed_mail` (the folder, its UID, its bytes, the error) and the cursor goes past it: the folder is read to its end, its server is read, the error of the
  pass is not "a message failed"; when the hook itself fails the mail is not passed, since nothing was written down about it;
- an unparsed mail leaves the mailbox as the sender left it, whatever the settings of the folder: no flag, no delete, no copy. The pass fetches a mail without marking it seen; "Immediately on
  fetch" marks it when the mail was taken in, so a mail whose refusal could not be written is still unseen and the next pass reads it again;
- a folder without a cursor reads the same unparsed mail every pass and tells the hook every time (the hook keeps one note of it).
"""

import email
import email.policy
import itertools
from contextlib import ExitStack
from unittest.mock import patch

from odoo.exceptions import UserError

from .test_a_pass_keeps_its_progress import CURSOR, CronPassCase
from .test_one_pass_one_transaction import PAYER, STRANGER, number

UNKNOWN_TYPE = "chemical/x-mopac-input"
PLENTY = itertools.repeat(3600.0)


class UnparsedCase(CronPassCase):
    def unparsable(self, who, tag):
        """A mail whose second part has a type that the parser of the standard library has no reader for (`KeyError` at `get_content()`)."""
        sender = f"{self.token}-{who}" if who == PAYER else who
        token = f"{self.token}-{tag}"
        return (
            f"From: {sender}\r\nTo: books@example.test\r\nSubject: {token}\r\nMessage-ID: <{token}@example.test>\r\nDate: Sat, 21 Nov 2026 10:00:00 +0000\r\n"
            'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
            "--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
            f'--b\r\nContent-Type: {UNKNOWN_TYPE}; name="a.mop"\r\nContent-Disposition: attachment; filename="a.mop"\r\nContent-Transfer-Encoding: base64\r\n\r\nQUJD\r\n'
            "--b--\r\n"
        ).encode()

    def three(self, folder_options, middle=None):
        """A server of one folder that holds a mail, one that cannot be parsed, and a mail."""
        self.partner()
        mailbox = {"S1": [(self.letter(PAYER, "m1"), []), (middle or self.unparsable(PAYER, "u"), []), (self.letter(PAYER, "m3"), [])]}
        server = self.server("S", [("S1", folder_options)], mailbox=mailbox)
        self.commit()
        return server

    def watch_hook(self, raises=None):
        """The calls of `_keep_unparsed_mail`, as (uid, bytes, name of the error); `create` because a module without the hook must fail the probe on its own claim and not on a missing name."""
        calls = []

        def keep(folder, message_uid, message, error):
            calls.append((number(message_uid), bytes(message), type(error).__name__))
            if raises:
                raise raises

        return calls, patch.object(self.registry["fetchmail.server.folder"], "_keep_unparsed_mail", keep, create=True)

    def parsing_process(self):
        """`message_process` of the profile "Odoo Standard": parsing the mail is its first step, and the double does that step for real and nothing else."""
        def process(thread, model, message, **kwargs):
            if isinstance(message, bytes):
                message = email.message_from_bytes(message, policy=email.policy.SMTP)
            thread.message_parse(message, save_original=kwargs.get("save_original", False))
            return 1

        return patch.object(self.registry["mail.thread"], "message_process", process)

    def run_with(self, server, *patches):
        with self.cron_pass(PLENTY), ExitStack() as stack:
            for one in patches:
                stack.enter_context(one)
            self.servers(server)._fetch_mail()
        self.cr.commit()

    def letter_flags(self, server, uid):
        box = self.boxes[server.name]
        return next(sorted(letter["flags"]) for letter in box.folders["S1"] if letter["uid"] == uid)

    def box_commands_for(self, server, uid, names):
        return [step for step in self.boxes[server.name].trace if step[0] in names and len(step) > 2 and step[2] == uid]


class TestAnUnparsedMailIsPassed(UnparsedCase):
    def test_a_mail_that_does_not_parse_is_handed_to_the_hook_and_the_cursor_goes_past_it(self):
        server = self.three(CURSOR)
        calls, hook = self.watch_hook()
        self.run_with(server, hook)
        self.assertEqual(self.booked("m1", "u", "m3"), ["m1", "m3"], "the mails around the one that does not parse were not taken")
        self.assertEqual(self.cursor_of(server.folder_ids), ("3", "1"), "the cursor stands before a mail that will never parse")
        self.assertEqual([(uid, error) for uid, _raw, error in calls], [("2", "KeyError")], "the hook was not told of the mail that does not parse, once")
        self.assertEqual(calls[0][1], self.boxes[server.name].folders["S1"][1]["raw"], "the hook did not get the bytes of the mail")
        row = self.row_of(server)
        self.assertFalse(row["error_date"], "the pass says a message failed, though the mail was passed")
        self.assertTrue(row["read_date"], "a folder read to its end was not told read")

    def test_a_mail_that_parses_and_fails_later_holds_the_cursor_and_the_hook_is_not_told(self):
        server = self.three(CURSOR, middle=self.letter(PAYER, "u"))
        calls, hook = self.watch_hook()
        original = self.registry["fetchmail.server.folder"].apply_matching

        def apply(folder, connection, uid):
            if number(uid) == "2":
                raise UserError("the books refuse this mail for now")
            return original(folder, connection, uid)

        self.run_with(server, hook, patch.object(self.registry["fetchmail.server.folder"], "apply_matching", apply))
        self.assertEqual(calls, [], "a mail that parses was written down as one that does not")
        self.assertEqual(self.cursor_of(server.folder_ids), ("1", "1"), "the cursor passed a mail that may be taken in a later pass")
        self.assertTrue(self.row_of(server)["error_date"], "a mail that failed did not leave the pass with an error")

    def test_a_mail_that_cannot_be_fetched_again_is_not_told_unparsed_and_waits(self):
        server = self.three(CURSOR)
        calls, hook = self.watch_hook()
        folder_model = self.registry["fetchmail.server.folder"]
        original = folder_model.fetch_msg
        asked = []

        def fetch(folder, connection, uid, *args, **kwargs):
            asked.append(number(uid))
            if number(uid) == "2" and asked.count("2") > 1:
                raise UserError("the mailbox did not answer")
            return original(folder, connection, uid, *args, **kwargs)

        self.run_with(server, hook, patch.object(folder_model, "fetch_msg", fetch))
        self.assertEqual(calls, [], "a mail was written down as unparsed on an answer of the mailbox that never came")
        self.assertEqual(self.cursor_of(server.folder_ids), ("1", "1"), "the cursor passed a mail that was not shown to parse badly")
        self.assertTrue(self.row_of(server)["error_date"])

    def test_a_hook_that_fails_does_not_let_the_mail_pass(self):
        server = self.three(CURSOR)
        calls, hook = self.watch_hook(raises=UserError("nothing could be written"))
        self.run_with(server, hook)
        self.assertEqual([uid for uid, _raw, _error in calls], ["2"], "the hook was not asked")
        self.assertEqual(self.cursor_of(server.folder_ids), ("1", "1"), "the cursor passed a mail that nothing was written about")
        self.assertTrue(self.row_of(server)["error_date"], "the mail that was not written down left no error")

    def test_a_folder_without_a_cursor_tells_the_hook_at_every_pass(self):
        server = self.three({})
        calls, hook = self.watch_hook()
        self.run_with(server, hook)
        self.run_with(server, hook)
        self.assertEqual([uid for uid, _raw, _error in calls], ["2", "2"], "a folder that reads from its start must tell the hook of the mail each time, for the hook to keep one note")
        self.assertTrue(self.row_of(server)["read_date"])

    def test_every_profile_and_cursor_passes_the_mail_that_does_not_parse(self):
        for algorithm in ("odoo_standard", "email_exact", "email_domain"):
            for options in (CURSOR, {}):
                with self.subTest(algorithm=algorithm, cursor=bool(options)):
                    self.fresh()
                    server = self.three(dict(options, match_algorithm=algorithm))
                    calls, hook = self.watch_hook()
                    self.run_with(server, hook, self.parsing_process())
                    self.assertEqual([uid for uid, _raw, _error in calls], ["2"], "the mail that does not parse was not handed to the hook")
                    row = self.row_of(server)
                    self.assertFalse(row["error_date"], "the pass says a message failed")
                    self.assertTrue(row["read_date"], "the folder was not read to its end")
                    if options:
                        self.assertEqual(self.cursor_of(server.folder_ids), ("3", "1"))


class TestAnUnparsedMailLeavesTheMailbox(UnparsedCase):
    SETTINGS = {
        "on_fetch": {"seen": "on_fetch", "fetch_unseen_only": True},
        "all": {"seen": "all"},
        "matching": {"seen": "matching"},
        "none": {"seen": "none"},
        "delete_matching": {"seen": "none", "delete_matching": True},
        "flag_nonmatching": {"seen": "none", "flag_nonmatching": True},
        "archive": {"seen": "none", "archive_path": "Archive"},
    }

    def test_in_every_setting_the_mail_that_does_not_parse_is_left_as_the_sender_left_it(self):
        for name, options in self.SETTINGS.items():
            with self.subTest(setting=name):
                self.fresh()
                server = self.three(options)
                calls, hook = self.watch_hook()
                self.run_with(server, hook)
                self.assertEqual(self.letter_flags(server, "2"), [], "the mail that does not parse was marked in the mailbox")
                self.assertEqual(self.box_commands_for(server, "2", ("store", "copy")), [], "a command that changes the mailbox was sent for the mail that does not parse")
                self.assertTrue(any(letter["uid"] == "2" for letter in self.boxes[server.name].folders["S1"]), "the mail that does not parse is no longer in its folder")
                self.assertEqual([uid for uid, _raw, _error in calls], ["2"], "the hook was not told of the mail that does not parse")

    def test_a_refusal_that_fails_after_the_fetch_leaves_the_mail_unseen_and_the_next_pass_reads_it(self):
        server = self.three(self.SETTINGS["on_fetch"])
        _calls, failing = self.watch_hook(raises=UserError("nothing could be written"))
        self.run_with(server, failing)
        self.assertEqual(self.letter_flags(server, "2"), [], "the fetch marked the mail seen before the refusal was written, and a search of unseen mail does not find it again")
        calls, working = self.watch_hook()
        self.run_with(server, working)
        self.assertEqual([uid for uid, _raw, _error in calls], ["2"], "the next pass did not read the mail again")
        self.assertEqual(self.letter_flags(server, "2"), [])

    def test_pair_with_immediately_on_fetch_the_mails_that_were_taken_in_are_seen_after_the_pass(self):
        self.partner()
        mailbox = {"S1": [(self.letter(PAYER, "m1"), []), (self.letter(STRANGER, "nobody"), [])]}
        server = self.server("S", [("S1", self.SETTINGS["on_fetch"])], mailbox=mailbox)
        self.commit()
        self.run_with(server)
        self.assertEqual(self.boxes[server.name].state(), {"S1": [("1", ["\\Seen"]), ("2", ["\\Seen"])]}, "a mail that was taken in, or matched nothing, is not seen in 'Immediately on fetch'")
