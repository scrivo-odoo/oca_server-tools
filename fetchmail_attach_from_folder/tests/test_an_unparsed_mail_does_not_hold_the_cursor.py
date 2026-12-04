# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A mail that cannot be read does not hold the cursor of its folder, and is not lost.

A mail that fails to be taken in stops the unbroken run of mail that the cursor counts, so the next pass reads it again: the right thing when what failed may pass (the mailbox did not
answer, the books refused for a moment). A mail that the image has no reader for gives the same failure at every pass, and the folder stops at it for good. What the tests expect comes from
these sentences, not from the code under test:

- the cursor goes past a mail only when the exception of the pass is one that decoding the bytes of a mail raises, and only that: the content manager of the `email` package has no handler for the
  type of a part (`KeyError` from `get_content`), or the codec of a text part is not registered (`LookupError` from `get_text_content`). The pair is the exact class and the function of the
  `email.contentmanager` that raises it. Anything else holds the mail as it did before: a resource or access failure (`MemoryError`, `OSError`, `AccessError`), the books, the same class from another
  place, a subclass, an exception that has no trace. The chain of causes of the exception does not count: only the exception itself and where it was raised;
- a mail that is passed is handed to `_keep_unparsed_mail` (the folder, its UID, its bytes, the error), the folder is read to its end and its server is read; when the hook itself fails, or the mailbox
  does not give the bytes, nothing was written down and the mail waits;
- the pass does not change the flags of a mail that is passed, whatever the settings of the folder: no flag, no delete, no copy; a mail that was unseen stays unseen and one that was seen stays seen.
  The pass fetches a mail without marking it seen; "Immediately on fetch" marks it when it was taken in, so a mail whose refusal could not be written is still unseen and the next pass reads it again;
- a folder without a cursor reads the same mail every pass and tells the hook every time (the hook keeps one note of it);
- a reader that appears later (a codec or a handler registered in the running process) lets `Attach Mail Manually` take the mail the pass passed; the pass does not take it again by itself.
"""

import codecs
import email
import email.contentmanager
import email.policy
import itertools
import re
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase

from .test_a_pass_keeps_its_progress import CURSOR, CronPassCase
from .test_one_pass_one_transaction import PAYER, STRANGER, number

UNKNOWN_TYPE = "chemical/x-mopac-input"
CONTENT_MANAGER_FILE = email.contentmanager.__file__
PLENTY = itertools.repeat(3600.0)
SEEN = ["\\Seen"]


class SubKeyError(KeyError):
    """A subclass of an exception of the list: a different class."""


def thrown_in_the_content_manager(function_name, decide, original, make):
    """A function that the interpreter takes for `function_name` of `email/contentmanager.py`: it raises `make()` when `decide(message)` and otherwise gives the answer of `original`.

    A failure that stands at the place of a failure of the bytes, whatever it is: the class and the place are told apart by the probes that use it, not by the way the failure is made.
    """
    source = f"def {function_name}(message, *args, **kwargs):\n    if decide(message):\n        raise make()\n    return original(message, *args, **kwargs)\n"
    namespace = {"decide": decide, "original": original, "make": make}
    exec(compile(source, CONTENT_MANAGER_FILE, "exec"), namespace)  # noqa: S102
    return namespace[function_name]


def says_boom(message):
    """The text part that the probes mark as the one that fails."""
    payload = message.get_payload(decode=True) or b""
    return b"boom" in payload


@contextmanager
def a_codec_registered(name):
    def search(requested):
        # Python hands a search function the name with hyphens turned into underscores
        return codecs.lookup("utf-8") if requested == name.replace("-", "_") else None

    codecs.register(search)
    try:
        yield
    finally:
        codecs.unregister(search)


@contextmanager
def a_handler_registered(maintype):
    manager = email.contentmanager.raw_data_manager
    standing = manager.get_handlers.get(maintype)
    manager.add_get_handler(maintype, email.contentmanager.get_non_text_content)
    try:
        yield
    finally:
        if standing is None:
            manager.get_handlers.pop(maintype, None)
        else:
            manager.get_handlers[maintype] = standing


class UnparsedCase(CronPassCase):
    def mail(self, who, tag, *parts, body="body"):
        """A mail with a text part and the parts (as the lines of their headers and their body) that follow it."""
        sender = f"{self.token}-{who}" if who == PAYER else who
        token = f"{self.token}-{tag}"
        text = (
            f"From: {sender}\r\nTo: books@example.test\r\nSubject: {token}\r\nMessage-ID: <{token}@example.test>\r\nDate: Sat, 21 Nov 2026 10:00:00 +0000\r\n"
            'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
            f"--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n"
        )
        for part in parts:
            text += f"--b\r\n{part}\r\n"
        return (text + "--b--\r\n").encode()

    def unparsable(self, who, tag):
        """A mail whose second part has a type that the parser of the standard library has no reader for (`KeyError` at `get_content()`)."""
        return self.mail(who, tag, f'Content-Type: {UNKNOWN_TYPE}; name="a.mop"\r\nContent-Disposition: attachment; filename="a.mop"\r\nContent-Transfer-Encoding: base64\r\n\r\nQUJD')

    def with_charset(self, who, tag, charset):
        """A mail whose second part is text in a charset (`LookupError` at `get_content()` when no codec has the name)."""
        return self.mail(who, tag, f'Content-Type: text/plain; charset="{charset}"\r\n\r\nhello')

    def three(self, folder_options, middle=None, middle_flags=()):
        """A server of one folder that holds a mail, one that cannot be parsed (or the mail given), and a mail."""
        self.partner()
        mailbox = {"S1": [(self.letter(PAYER, "m1"), []), (middle or self.unparsable(PAYER, "u"), list(middle_flags)), (self.letter(PAYER, "m3"), [])]}
        server = self.server("S", [("S1", folder_options)], mailbox=mailbox)
        self.commit()
        return server

    def watch_hook(self, raises=None):
        """The calls of `_keep_unparsed_mail`, as (uid, bytes, name of the error); `create` because a module without the hook must fail the probe on its own claim and not on a missing name."""
        calls = []
        self.chains = []

        def keep(folder, message_uid, message, error):
            calls.append((number(message_uid), bytes(message), type(error).__name__))
            self.chains.append((type(error.__cause__).__name__, type(error.__context__).__name__))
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

    def folder_model(self):
        return self.registry["fetchmail.server.folder"]

    def gate(self):
        """The decision of the pass about an exception, as the model gives it; None when the model has none (a probe of it then fails on its own claim)."""
        return getattr(self.folder_model(), "_raised_by_the_bytes", None)

    def holds(self, server, calls, why):
        """The mail stays before the cursor, the hook was not told, the pass left an error."""
        self.assertEqual(calls, [], f"{why}: the mail was passed")
        self.assertEqual(self.cursor_of(server.folder_ids), ("1", "1"), f"{why}: the cursor went past the mail")
        self.assertTrue(self.row_of(server)["error_date"], f"{why}: the mail that failed left no error")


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
        original = self.folder_model().apply_matching

        def apply(folder, connection, uid):
            if number(uid) == "2":
                raise UserError("the books refuse this mail for now")
            return original(folder, connection, uid)

        self.run_with(server, hook, patch.object(self.folder_model(), "apply_matching", apply))
        self.holds(server, calls, "a mail that parses and fails later")

    def test_a_mail_that_cannot_be_fetched_again_is_not_told_unparsed_and_waits(self):
        server = self.three(CURSOR)
        calls, hook = self.watch_hook()
        original = self.folder_model().fetch_msg
        asked = []

        def fetch(folder, connection, uid, *args, **kwargs):
            asked.append(number(uid))
            if number(uid) == "2" and asked.count("2") > 1:
                raise UserError("the mailbox did not answer")
            return original(folder, connection, uid, *args, **kwargs)

        self.run_with(server, hook, patch.object(self.folder_model(), "fetch_msg", fetch))
        self.holds(server, calls, "a mailbox that does not give the bytes")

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

    def test_both_pairs_of_the_list_pass_a_mail(self):
        """The unknown type (`KeyError`, the case of the live folder) and the charsets no codec has (`LookupError`): the mail is passed and the hook is told its class."""
        for label, charset in (("unknown type", None), ("unknown charset", "unknown-8bit"), ("charset of no name", ""), ("charset that no codec has", "x-no-such-charset")):
            with self.subTest(label):
                self.fresh()
                middle = self.unparsable(PAYER, "u") if charset is None else self.with_charset(PAYER, "u", charset)
                server = self.three(CURSOR, middle=middle)
                calls, hook = self.watch_hook()
                self.run_with(server, hook)
                self.assertEqual([(uid, error) for uid, _raw, error in calls], [("2", "KeyError" if charset is None else "LookupError")], f"{label}: the mail was not passed")
                self.assertEqual(self.cursor_of(server.folder_ids), ("3", "1"), f"{label}: the cursor stands before the mail")


class TestTheBoundaryOfWhatPasses(UnparsedCase):
    """Everything that is not a failure of the bytes in the place that decodes them holds the mail; the mails around it are taken as before."""

    def three_with(self, middle):
        server = self.three(CURSOR, middle=middle)
        calls, hook = self.watch_hook()
        return server, calls, hook

    def boom(self):
        return self.mail(PAYER, "u", body="boom")

    def test_a_failure_of_the_process_from_the_place_of_the_bytes_holds_the_mail(self):
        """`MemoryError()` raised in `get_text_content`: the class alone keeps it out of the list, whatever the place; a repeat of the parse would give the same exception again."""
        server, calls, hook = self.three_with(self.boom())
        manager = email.contentmanager.raw_data_manager
        text = thrown_in_the_content_manager("get_text_content", says_boom, manager.get_handlers["text"], MemoryError)
        with patch.dict(manager.get_handlers, {"text": text}):
            self.run_with(server, hook)
        self.holds(server, calls, "a failure of memory from the place that decodes a part")
        self.assertEqual(self.booked("m1", "u", "m3"), ["m1", "m3"])

    def test_a_refused_search_of_the_parent_holds_a_good_mail_and_it_is_taken_when_it_is_allowed(self):
        """`AccessError` where the parent of a reply is looked for: the bytes are good, the mail waits, and the next pass, with the right restored, takes it."""
        server, calls, hook = self.three_with(self.letter(PAYER, "g"))
        original = self.registry["mail.thread"]._get_parent_message

        def parent(thread, msg_dict):
            if "-g@" in msg_dict["message_id"]:
                raise AccessError("the search of the parent is not allowed")
            return original(thread, msg_dict)

        self.run_with(server, hook, patch.object(self.registry["mail.thread"], "_get_parent_message", parent))
        self.holds(server, calls, "a refused search of the parent")
        self.run_with(server, hook)
        self.assertEqual(self.booked("m1", "g", "m3"), ["m1", "g", "m3"], "the mail that waited was not taken when the search was allowed")
        self.assertEqual(self.cursor_of(server.folder_ids), ("3", "1"))
        self.assertEqual(calls, [], "the mail that waited was written down as one that cannot be read")

    def test_a_refusal_of_the_domain_of_the_aliases_and_a_failure_of_the_disk_hold_a_good_mail(self):
        for label, failure in (("the domain of the aliases is refused", UserError("the domain of the aliases cannot be read")), ("the disk fails", OSError("no space left"))):
            with self.subTest(label):
                self.fresh()
                server, calls, hook = self.three_with(self.letter(PAYER, "g"))
                original = self.registry["mail.thread"]._get_parent_message

                def parent(thread, msg_dict, failure=failure, original=original):
                    if "-g@" in msg_dict["message_id"]:
                        raise failure
                    return original(thread, msg_dict)

                self.run_with(server, hook, patch.object(self.registry["mail.thread"], "_get_parent_message", parent))
                self.holds(server, calls, label)

    def test_an_error_of_the_database_stops_the_pass_and_the_hook_is_not_told(self):
        server, calls, hook = self.three_with(self.letter(PAYER, "g"))
        original = self.registry["mail.thread"]._get_parent_message

        def parent(thread, msg_dict):
            if "-g@" in msg_dict["message_id"]:
                thread.env.cr.execute("SELECT 1/0")
            return original(thread, msg_dict)

        self.run_with(server, hook, patch.object(self.registry["mail.thread"], "_get_parent_message", parent))
        self.holds(server, calls, "an error of the database")

    def test_a_place_that_is_not_the_content_manager_does_not_pass_a_mail_whatever_the_class(self):
        """The class of the list from somewhere else: the post-processing of a module, the environment, the code of another module."""
        failures = {
            "the post-processing of a module": ("mail.thread", "_message_parse_extract_payload_postprocess", lambda: KeyError("a module's own")),
            "a model that is not there": ("mail.thread", "_get_parent_message", lambda: KeyError("no.such.model")),
            "a lookup of another module's codec": ("mail.thread", "_get_parent_message", lambda: LookupError("unknown encoding: x-other")),
        }
        for label, (model, method, make) in failures.items():
            with self.subTest(label):
                self.fresh()
                server, calls, hook = self.three_with(self.boom() if "post-processing" in label else self.letter(PAYER, "g"))
                original = getattr(self.registry[model], method)

                def replaced(thread, *args, make=make, original=original, label=label):
                    marked = ("boom" in str(args[1].get("body", ""))) if "post-processing" in label else ("-g@" in args[0]["message_id"])
                    if marked:
                        raise make()
                    return original(thread, *args)

                self.run_with(server, hook, patch.object(self.registry[model], method, replaced))
                self.holds(server, calls, label)

    def test_the_chain_of_causes_does_not_count_only_the_exception_and_its_place(self):
        """An exception of the list passes with a `__cause__` from the environment, and with a `__context__` of a handler the caller was in; a subclass of the class does not."""
        manager = email.contentmanager.raw_data_manager
        original = manager.get_handlers["text"]

        def from_the_environment():
            try:
                raise AccessError("the right of a record")
            except AccessError as cause:
                error = KeyError("with a cause")
                error.__cause__ = cause
                return error

        server, calls, hook = self.three_with(self.boom())
        caused = thrown_in_the_content_manager("get_content", says_boom, original, from_the_environment)
        with patch.dict(manager.get_handlers, {"text": caused}):
            self.run_with(server, hook)
        self.assertEqual(self.chains, [("AccessError", "NoneType")], "the probe did not build an exception with a cause")
        self.assertEqual([uid for uid, _raw, _error in calls], ["2"], "an exception of the list with a cause was not passed")
        self.fresh()
        server, calls, hook = self.three_with(self.with_charset(PAYER, "u", "unknown-8bit"))
        try:
            raise OSError("a handler the caller is in")
        except OSError:
            self.run_with(server, hook)
        self.assertEqual(self.chains, [("NoneType", "OSError")], "the pass did not run inside the handler of the caller")
        self.assertEqual([(uid, error) for uid, _raw, error in calls], [("2", "LookupError")], "an exception of the list that carries a context was not passed")
        self.fresh()
        server, calls, hook = self.three_with(self.boom())
        sub = thrown_in_the_content_manager("get_content", says_boom, original, lambda: SubKeyError("a subclass"))
        with patch.dict(manager.get_handlers, {"text": sub}):
            self.run_with(server, hook)
        self.holds(server, calls, "a subclass of the class of the list")

    def test_an_exception_that_has_no_trace_and_a_failure_that_stands_elsewhere_are_not_failures_of_the_bytes(self):
        gate = self.gate()
        self.assertIsNotNone(gate, "the model has no decision about the exception of the pass")
        self.assertFalse(gate(KeyError("never raised")), "an exception that has no trace was taken for a failure of the bytes")
        try:
            raise KeyError("raised here")
        except KeyError as error:
            self.assertFalse(gate(error), "a KeyError raised in a test was taken for a failure of the bytes")

    def test_the_decision_sees_the_exceptions_the_email_package_raises_on_bytes_and_none_on_the_rest(self):
        gate = self.gate()
        self.assertIsNotNone(gate, "the model has no decision about the exception of the pass")
        defects = {
            "unknown type": (self.unparsable(PAYER, "x"), True),
            "unknown charset": (self.with_charset(PAYER, "x", "x-no-such-charset"), True),
            "charset of no name": (self.with_charset(PAYER, "x", ""), True),
            "base64 garbage": (self.mail(PAYER, "x", "Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: base64\r\n\r\n@@@@!!!!"), False),
            "quoted-printable garbage": (self.mail(PAYER, "x", "Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n=ZZ=\r\n=4"), False),
            "uuencode garbage": (self.mail(PAYER, "x", "Content-Type: application/octet-stream\r\nContent-Transfer-Encoding: x-uuencode\r\n\r\nnot uu"), False),
        }
        thread = self.env["mail.thread"]
        for label, (raw, fails) in defects.items():
            with self.subTest(label):
                message = email.message_from_bytes(raw, policy=email.policy.SMTP)
                try:
                    thread._message_parse_extract_payload(message, {})
                except Exception as error:  # noqa: BLE001
                    self.assertTrue(fails, f"{label}: the parse of the part raised {error!r}, which the lab says it does not")
                    self.assertTrue(gate(error), f"{label}: the exception of the email package was not taken for a failure of the bytes")
                else:
                    self.assertFalse(fails, f"{label}: the parse of the part raised nothing, which the lab says it does")


class TestTheReaderComesLater(UnparsedCase):
    """What the pass passed is taken by hand once a reader is there: a codec or a handler registered in the running process."""

    VARIANTS = {
        "a charset no codec has": ("x-company", lambda case: case.with_charset(PAYER, "u", "x-company"), lambda: a_codec_registered("x-company")),
        "a type no handler reads": ("chemical", lambda case: case.unparsable(PAYER, "u"), lambda: a_handler_registered("chemical")),
    }

    def test_before_the_reader_the_pass_passes_the_mail_and_leaves_its_flag_and_after_it_the_wizard_takes_the_mail(self):
        for label, (_name, make, reader) in self.VARIANTS.items():
            for initial in ([], SEEN):
                with self.subTest(variant=label, flag="seen" if initial else "unseen"):
                    self.fresh()
                    partner = self.partner()
                    mailbox = {"S1": [(make(self), list(initial))]}
                    server = self.server("S", [("S1", {})], mailbox=mailbox)
                    self.commit()
                    calls, hook = self.watch_hook()
                    self.run_with(server, hook)
                    self.assertEqual([uid for uid, _raw, _error in calls], ["1"], "the mail was not passed")
                    self.assertEqual(self.letter_flags(server, "1"), initial, "the pass changed the flag of the mail")
                    self.assertEqual(self.booked("u"), [], "the mail was in the books before a reader was there")
                    folder = server.folder_ids
                    with self.cron_pass(PLENTY):
                        wizard_model = self.env["fetchmail.attach.mail.manually"].with_context(folder_id=folder.id)
                        # not `assertRaises`: the one of Odoo opens a point on the cursor of the test
                        try:
                            before = wizard_model.create({})
                        except (KeyError, LookupError):
                            before = None
                        self.assertIsNotNone(before, "the wizard did not open for a folder with a mail that no reader can read")
                        self.assertEqual(len(before.mail_ids), 0, "the wizard listed a mail that no reader can read")
                        with reader():
                            wizard = wizard_model.create({})
                            self.assertEqual(len(wizard.mail_ids), 1)
                            wizard.mail_ids.object_id = f"res.partner,{partner.id}"
                            wizard.attach_mails()
                    self.cr.commit()
                    self.assertEqual(self.booked("u"), ["u"], "the wizard did not take the mail when the reader was there")
                    self.assertEqual(self.letter_flags(server, "1"), initial, "taking the mail by hand changed the flag of a mailbox that marks nothing")
                    self.run_with(server, hook)
                    self.assertEqual([uid for uid, _raw, _error in calls], ["1", "1"], "without the reader the pass did not pass the mail again")


WIZARD_LOGGER = "odoo.addons.fetchmail_attach_from_folder.wizard.attach_mail_manually"


class TestTheManualWizardOpensWithOneUnreadableMail(UnparsedCase):
    """`Attach Mail Manually` lists the mails of a folder that can be read and leaves out the one nothing can read, and only that one.

    A mail that no reader can read is passed by the pass and waits for the wizard (see above). The wizard that refuses to open because of it takes the other mails of the folder away from the
    person too. What it does with a failure that is not a failure of the bytes of a mail (the mailbox, the access, the books) stays as it was: the person is told.
    """

    def wizard_of(self, server):
        return self.env["fetchmail.attach.mail.manually"].with_context(folder_id=server.folder_ids.id)

    def opened(self, server):
        """The wizard the person gets for the folder, and the exception that stopped the opening (not `assertRaises`: the one of Odoo opens a point on the cursor of the test)."""
        with self.cron_pass(PLENTY):
            try:
                return self.wizard_of(server).create({}), None
            except Exception as error:  # noqa: BLE001
                return None, error

    def test_the_wizard_opens_with_the_mails_that_can_be_read_and_names_the_one_that_cannot(self):
        for label, charset in (("unknown type", None), ("unknown charset", "unknown-8bit")):
            with self.subTest(label):
                self.fresh()
                middle = self.unparsable(PAYER, "u") if charset is None else self.with_charset(PAYER, "u", charset)
                server = self.three({}, middle=middle)
                with self.assertLogs(WIZARD_LOGGER, "WARNING") as logged:
                    wizard, error = self.opened(server)
                    self.assertIsNone(error, f"{label}: the wizard did not open: {error!r}")
                self.assertEqual([line.message_uid for line in wizard.mail_ids], ["1", "3"], f"{label}: the wizard does not hold the mails that can be read, and only them")
                self.assertTrue(
                    any(re.search(r"\b2\b", line) and "S1" in line for line in logged.output),
                    f"{label}: the mail that was left out is not named in the log with its UID and folder",
                )

    def test_a_folder_of_one_mail_that_cannot_be_read_opens_an_empty_wizard(self):
        self.partner()
        server = self.server("S", [("S1", {})], mailbox={"S1": [(self.unparsable(PAYER, "only"), [])]})
        self.commit()
        wizard, error = self.opened(server)
        self.assertIsNone(error, f"the wizard did not open: {error!r}")
        self.assertEqual(len(wizard.mail_ids), 0)

    def test_a_failure_that_is_not_of_the_bytes_of_a_mail_still_stops_the_wizard(self):
        """Each failure is raised for the second mail only, a mail that reads well: the stop is the wizard's answer to the failure, not to the mail."""
        failures = {
            "the mailbox does not give the mail": ("fetchmail.server.folder", "fetch_msg", lambda args: number(args[1]) == "2", lambda: UserError("the mailbox did not answer")),
            "the access is refused": ("mail.thread", "_get_parent_message", lambda args: "-g@" in args[0]["message_id"], lambda: AccessError("the search of the parent is not allowed")),
            "the disk fails": ("mail.thread", "_get_parent_message", lambda args: "-g@" in args[0]["message_id"], lambda: OSError("no space left")),
            "a KeyError of the environment": ("mail.thread", "_get_parent_message", lambda args: "-g@" in args[0]["message_id"], lambda: KeyError("no.such.model")),
        }
        for label, (model, method, marks, make) in failures.items():
            with self.subTest(label):
                self.fresh()
                server = self.three({}, middle=self.letter(PAYER, "g"))
                original = getattr(self.registry[model], method)

                def replaced(owner, *args, marks=marks, make=make, original=original):
                    if marks(args):
                        raise make()
                    return original(owner, *args)

                with patch.object(self.registry[model], method, replaced):
                    wizard, error = self.opened(server)
                self.assertIsNone(wizard, f"{label}: the wizard opened over a failure that is not of the bytes of a mail")
                self.assertIsNotNone(error)


class TestTheHelperPutsBackWhatItFound(TransactionCase):
    """`a_handler_registered` returns the handler the key had before it, and leaves no key where there was none: a handler that was there is not lost to a probe."""

    KEY = "xprobe"

    def setUp(self):
        super().setUp()
        self.manager = email.contentmanager.raw_data_manager
        self.addCleanup(self.manager.get_handlers.pop, self.KEY, None)

    def test_the_handler_that_stood_under_the_key_is_there_after_it(self):
        def standing(message, *args, **kwargs):
            return None

        self.manager.add_get_handler(self.KEY, standing)
        with a_handler_registered(self.KEY):
            self.assertIsNot(self.manager.get_handlers[self.KEY], standing, "the helper registered no handler of its own")
        self.assertIs(self.manager.get_handlers.get(self.KEY), standing, "the handler that stood under the key was lost")

    def test_a_key_that_had_no_handler_has_none_after_it(self):
        self.assertNotIn(self.KEY, self.manager.get_handlers)
        with a_handler_registered(self.KEY):
            self.assertIn(self.KEY, self.manager.get_handlers)
        self.assertNotIn(self.KEY, self.manager.get_handlers, "the helper left its handler behind")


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

    def test_in_every_setting_the_mail_that_does_not_parse_keeps_the_flag_it_had(self):
        for name, options in self.SETTINGS.items():
            for initial in ([], SEEN):
                # a mail that was seen is not found by a search of unseen mail: the pair with it is read by the setting that does not search for unseen mail
                taken = {key: value for key, value in options.items() if not (initial and key == "fetch_unseen_only")}
                with self.subTest(setting=name, flag="seen" if initial else "unseen"):
                    self.fresh()
                    server = self.three(taken, middle_flags=initial)
                    calls, hook = self.watch_hook()
                    self.run_with(server, hook)
                    self.assertEqual(self.letter_flags(server, "2"), initial, "the flag of the mail that does not parse changed in the mailbox")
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
