# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A pass over the folders keeps what a database error cannot be allowed to take, and takes back only what the pass wrote.

The tests run on real cursors, outside the test mode of Odoo: in it `registry.cursor()` is a
cursor in the same transaction, and "it was committed" cannot be told from "it is still
pending". Data is committed in the database of the run and removed in `tearDown`; what a
pass did is read by a third connection, a cursor of its own that sees only what was committed.

What the tests expect comes from these sentences, not from the code under test:

- a refusal of a mailbox survives an error of the database in the middle of a pass, and survives
  the caller rolling back afterwards; what the caller wrote before the pass (a row, the refusal
  of a guard) is not taken back by the error: a pass takes back what it wrote and nothing else;
- an error of the database stops the pass: the servers after it are not read, no command goes to
  their mailboxes, and they are not refused (their mailbox did not answer wrongly);
- the words of that refusal are fixed words, not the text of the database;
- a pass that goes well fixes nothing: the caller fixes or rolls back;
- what a pass does to a mailbox (seen, flagged, deleted, copied, expunged) is what it did before
  the change, mail by mail, on a server with real flags;
- a server counts as read ("Last read") only when every confirmed folder was opened and read to
  its end in this pass and no mail of it raised; a mail that matched nothing, or that the books
  already hold, is an ordinary outcome and does not stop that;
- a server whose folders were not read to their end in a pass does not lose the error of an
  earlier pass because Odoo read its INBOX well.
"""

import ast
import json
import logging
import pathlib
import uuid
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from odoo import SUPERUSER_ID, Command, api, fields
from odoo.addons.mail.models.fetchmail import FetchmailServer as CoreFetchmailServer
from odoo.exceptions import UserError
from odoo.modules.registry import Registry
from odoo.tests.common import BaseCase, get_db_name
from odoo.tools import mute_logger

_logger = logging.getLogger(__name__)
LOGGERS = (
    "odoo.addons.fetchmail_attach_from_folder.models.fetchmail_server_folder",
    "odoo.addons.mail.models.fetchmail",
)
BASELINE = pathlib.Path(__file__).with_name("data_pull_as_before.json")
DATABASE_WORDS = (
    "The books could not take what was read from this server (a database error); "
    "the pass was stopped and will start again."
)
PAYER = "payer@example.test"
STRANGER = "stranger@example.test"


def number(uid):
    """The number of a mail as text: a pull holds it as bytes, as a server answers it."""
    return uid.decode() if isinstance(uid, bytes) else str(uid)


def raw_mail(sender, token):
    return (
        f"From: {sender}\r\nTo: books@example.test\r\nSubject: {token}\r\n"
        f"Message-ID: <{token}@example.test>\r\n"
        "Date: Sat, 21 Nov 2026 10:00:00 +0000\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    ).encode()


class Box:
    """The mailbox of one server, with real flags, and every command that reached it."""

    def __init__(self, folders):
        self.folders = {
            path: [{"uid": str(i), "raw": raw, "flags": set(flags)} for i, (raw, flags) in enumerate(letters, 1)]
            for path, letters in folders.items()
        }
        self.trace = []

    def state(self):
        return {
            path: [(letter["uid"], sorted(letter["flags"])) for letter in letters]
            for path, letters in sorted(self.folders.items())
        }


class Imap:
    """What a pull does with a connection, on a Box. It answers like an IMAP server and also like the connection that Odoo reads an INBOX with."""

    def __init__(self, box):
        self.box = box
        self.path = None

    def _letters(self, path=None):
        return self.box.folders.get(path or self.path, [])

    def select(self, path, readonly=False):
        self.box.trace.append(("select", path, "ro" if readonly else "rw"))
        if path not in self.box.folders:
            return "NO", [b"no such folder"]
        self.path = path
        return "OK", [str(len(self._letters())).encode()]

    def response(self, name):
        return name, [b"1"]

    def create(self, path):
        self.box.trace.append(("create", path))
        self.box.folders.setdefault(path, [])
        return "OK", [b""]

    def uid(self, command, *args):
        if command == "search":
            criteria = args[1]
            self.box.trace.append(("search", self.path, criteria))
            found = [
                letter["uid"]
                for letter in self._letters()
                if not ("UNSEEN" in criteria and "\\Seen" in letter["flags"])
                and not ("UNDELETED" in criteria and "\\Deleted" in letter["flags"])
            ]
            return "OK", [" ".join(found).encode()]
        uid = args[0].decode() if isinstance(args[0], bytes) else str(args[0])
        letter = next((m for m in self._letters() if m["uid"] == uid), None)
        if letter is None:
            raise AssertionError(f"the double of the server has no mail {uid} in {self.path}: the probe asks for what is not there")
        if command == "fetch":
            self.box.trace.append(("fetch", self.path, uid, args[1]))
            if args[1] == "(RFC822)":
                letter["flags"].add("\\Seen")
            return "OK", [(b"%s (RFC822)" % uid.encode(), letter["raw"]), b")"]
        if command == "store":
            self.box.trace.append(("store", self.path, uid, args[1], args[2]))
            if args[1] == "+FLAGS":
                letter["flags"].add(args[2])
            else:
                letter["flags"].discard(args[2])
            return "OK", [b""]
        if command == "copy":
            self.box.trace.append(("copy", self.path, uid, args[1]))
            target = self.box.folders.setdefault(args[1], [])
            target.append({"uid": str(len(target) + 1), "raw": letter["raw"], "flags": set()})
            return "OK", [b""]
        raise AssertionError(f"the double of the server does not know uid {command}")

    def expunge(self):
        self.box.trace.append(("expunge", self.path))
        self.box.folders[self.path] = [m for m in self._letters() if "\\Deleted" not in m["flags"]]
        return "OK", [b""]

    def close(self):
        self.box.trace.append(("close", self.path))

    def logout(self):
        self.box.trace.append(("logout",))

    # what Odoo reads the INBOX with
    def check_unread_messages(self):
        return len([m for m in self._letters("INBOX") if "\\Seen" not in m["flags"]])

    def retrieve_unread_messages(self):
        self.box.trace.append(("inbox",))
        for letter in list(self._letters("INBOX")):
            if "\\Seen" not in letter["flags"]:
                yield letter["uid"], letter["raw"]

    def handled_message(self, num):
        self.box.trace.append(("handled", num))
        for letter in self._letters("INBOX"):
            if letter["uid"] == num:
                letter["flags"].add("\\Seen")

    def disconnect(self):
        self.box.trace.append(("disconnect",))


class PassCase(BaseCase):
    """A caller with a transaction of its own, a third connection that reads what was fixed, and servers whose mailboxes are doubles."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.registry = Registry(get_db_name())

        # As the test cases of Odoo do: the signalling of the registry is not simulated, so a commit of a probe does not make the registry reload in the middle of a run.
        def signal_changes(cr, names):
            pass

        def get_sequences(cr):
            return cls.registry.registry_sequence, {name: val[0] for name, val in cls.registry.registry_caches__.items()}

        cls.startClassPatcher(patch.object(cls.registry, "_signal_changes", signal_changes))
        cls.startClassPatcher(patch.object(cls.registry, "get_sequences", get_sequences))

    def setUp(self):
        super().setUp()
        self.cr = None
        self.addCleanup(self.clean)
        self.fresh()

    def fresh(self):
        """A new caller with a transaction of its own; what the one before it made is removed."""
        self.clean()
        self.token = uuid.uuid4().hex[:10]
        self.cr = self.registry.cursor()
        self.env = api.Environment(self.cr, SUPERUSER_ID, {})
        self.boxes = {}
        self.refuse = {}
        self.made = []

    def clean(self):
        if self.cr is None:
            return
        self.cr.rollback()
        self.cr.close()
        self.cr = None
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            env["fetchmail.server"].browse(self.made).exists().unlink()
            cr.execute("DELETE FROM mail_message WHERE message_id LIKE %s", (f"<{self.token}-%",))
            cr.execute("DELETE FROM res_partner WHERE name LIKE %s", (f"%{self.token}%",))

    # ---- the books

    def server(self, name, folders=(), plain=False, mailbox=None, **values):
        """A confirmed server; `folders` are the paths of its confirmed folders, or (path, values)."""
        name = f"{name}-{self.token}"
        model = self.env.ref("base.model_res_partner")
        vals = {
            "name": name,
            "server": "imap.example.test",
            "port": 993,
            "is_ssl": True,
            "server_type": "imap",
            "user": f"{name}@example.test",
            "password": "a-password-that-must-not-leave",
            "folders_only": not plain,
            "object_id": model.id,
            "folder_ids": [
                Command.create(
                    {
                        "path": path,
                        "model_id": model.id,
                        "model_field": "email",
                        "match_algorithm": "email_exact",
                        "mail_field": "from",
                        "seen": "none",
                        "flag_nonmatching": False,
                        "fetch_unseen_only": False,
                        **extra,
                    }
                )
                for path, extra in ((f, {}) if isinstance(f, str) else f for f in folders)
            ],
        }
        record = self.env["fetchmail.server"].create(vals)
        record.write({"state": "done", **values})
        record.folder_ids.write({"state": "done"})
        self.made.append(record.id)
        self.boxes[name] = Box(mailbox if mailbox is not None else {path: [] for path, _ in ((f, 0) if isinstance(f, str) else f for f in folders)})
        return record

    def partner(self, email=PAYER):
        return self.env["res.partner"].create({"name": f"Payer {self.token}", "email": f"{self.token}-{email}"})

    def letter(self, who, tag):
        """The raw mail from `who` that carries the id `<token-tag@example.test>`; the payer is the partner made by `partner()`."""
        sender = f"{self.token}-{who}" if who in (PAYER,) else who
        return raw_mail(sender, f"{self.token}-{tag}")

    def commit(self):
        self.cr.commit()

    # ---- the third connection

    def fixed(self, *servers):
        """{name: row} of what the database holds for the servers, as a connection of its own sees it."""
        with self.registry.cursor() as cr:
            cr.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name='fetchmail_server' AND column_name='read_date'"
            )
            has_read = bool(cr.fetchall())
            cr.execute(
                "SELECT name, error_date, error_message, date, state"
                + (", read_date" if has_read else ", NULL")
                + " FROM fetchmail_server WHERE id = ANY(%s)",
                ([s.id for s in servers],),
            )
            return {
                row[0].rsplit("-", 1)[0]: {
                    "error_date": row[1],
                    "error_message": row[2],
                    "date": row[3],
                    "state": row[4],
                    "read_date": row[5],
                }
                for row in cr.fetchall()
            }

    def booked(self, *tags):
        """The tags of the mails that the books hold, as a connection of its own sees them."""
        with self.registry.cursor() as cr:
            cr.execute(
                "SELECT message_id FROM mail_message WHERE message_id LIKE %s ORDER BY id", (f"<{self.token}-%",)
            )
            held = [row[0] for row in cr.fetchall()]
        names = [f"<{self.token}-{tag}@example.test>" for tag in tags]
        return [tag for tag, name in zip(tags, names) if name in held]

    def row_seen_by_third(self, name):
        with self.registry.cursor() as cr:
            cr.execute("SELECT count(*) FROM res_partner WHERE name = %s", (name,))
            return cr.fetchone()[0]

    def caller_row(self):
        """What a caller wrote before the pass and has not fixed: a row of its own."""
        name = f"Caller {self.token}"
        self.env["res.partner"].create({"name": name})
        return name

    # ---- the doubles

    def pulling(self, db_error_in=(), core_letters_raise=(), process=None):
        """Every server answers with its Box; a folder named in `db_error_in` (path) hits a real error of PostgreSQL on the cursor of the pass when it is read."""
        test = self
        original_retrieve = self.registry["fetchmail.server.folder"].retrieve_imap_folder

        def connect(server, allow_archived=False):
            box = test.boxes[server.name]
            box.trace.append(("connect",))
            if server.name in test.refuse:
                raise test.refuse[server.name]
            return Imap(box)

        def retrieve(folder, connection):
            if (folder.server_id.name, folder.path) in db_error_in:
                folder.env.cr.execute("SELECT 1/0")
            return original_retrieve(folder, connection)

        routed = []

        def message_process(thread, model, message, **kwargs):
            routed.append(message)
            if core_letters_raise and len(routed) in core_letters_raise:
                raise UserError("the mail cannot be processed")
            return 1

        stack = ExitStack()
        self.routed = routed
        stack.enter_context(patch.object(self.registry["fetchmail.server"], "_connect__", connect))
        stack.enter_context(patch.object(self.registry["fetchmail.server.folder"], "retrieve_imap_folder", retrieve))
        stack.enter_context(patch.object(self.registry["mail.thread"], "message_process", message_process))
        stack.enter_context(patch.object(self.registry["ir.cron"], "_commit_progress", lambda cron, *a, **k: 3600.0))
        stack.enter_context(patch.object(self.registry["ir.cron"], "_rollback_progress", lambda cron: None))
        for name in LOGGERS:
            stack.enter_context(mute_logger(name))
        return stack

    def servers(self, *records):
        return self.env["fetchmail.server"].browse([r.id for r in records])

    def trace(self, record):
        return self.boxes[record.name].trace

    def tag(self, record):
        return record.name.rsplit("-", 1)[0]


class TestAnErrorOfTheDatabaseStopsThePass(PassCase):
    """P1-P5: the scenario of the stop, by the three entries of a pass, and what is fixed."""

    def scenario(self, plain_b=False):
        """G: refused by a guard before the pass, written by the caller; the guard leaves it out of the pass, so the pass is over the others. A reads and takes a mail. B: B1 takes a mail, B2 hits an error of the database. C after B. P: a server Odoo reads the INBOX of (Odoo commits after each server it reads, so a pass with P in it cannot show what the pass itself fixed: the tests that show it leave P out)."""
        payer = self.partner()
        self.commit()
        guard = self.server("G", ["G1"])
        a = self.server("A", ["A1"], mailbox={"A1": [(self.letter(PAYER, "a"), [])]})
        b = self.server(
            "B", ["B1", "B2"], plain=plain_b, mailbox={"B1": [(self.letter(PAYER, "b1"), [])], "B2": [(self.letter(PAYER, "b2"), [])]}
        )
        c = self.server("C", ["C1"], mailbox={"C1": [(self.letter(PAYER, "c"), [])]})
        p = self.server("P", [], plain=True, mailbox={"INBOX": [(self.letter(STRANGER, "p"), [])]})
        self.commit()
        # what a guard does before the pass: the refusal of an unsafe server, on the cursor of the caller
        guard._record_refusal(UserError("the guard refuses G"))
        return payer, guard, a, b, c, p

    def run_entry(self, entry, servers, folders):
        if entry == "server":
            return servers._fetch_mail()
        if entry == "folder":
            return folders.fetch_mail()
        # the schedule
        env = self.env(context=dict(self.env.context, cron_id=self.env.ref("mail.ir_cron_mail_gateway_action").id, cron_end_time=10**12))
        return env["fetchmail.server"].browse(servers.ids)._fetch_mail()

    def test_p1_a_database_error_in_the_second_folder_fixes_the_refusals_and_stops_the_pass(self):
        payer, guard, a, b, c, p = self.scenario()
        caller = self.caller_row()
        with self.pulling(db_error_in={(b.name, "B2")}):
            self.servers(a, b, c)._fetch_mail()
        rows = self.fixed(guard, a, b, c)
        self.assertTrue(rows["G"]["error_date"], "the refusal of the guard did not survive the error of the database")
        self.assertTrue(rows["B"]["error_date"], "the server on whose folder the database failed has no refusal that a person can see")
        self.assertFalse(rows["A"]["error_date"], "a server that read well was refused")
        self.assertFalse(rows["C"]["error_date"], "a server the pass never reached was refused")
        self.assertEqual(self.trace(c), [], "a server after the error was connected to: the pass went on")
        self.assertEqual(self.booked("a", "b1"), [], "the mail that this pass took stayed in the books after the error")
        self.assertEqual(self.row_seen_by_third(caller), 1, "what the caller wrote before the pass was taken back")

    def test_p1_odoo_reads_the_inbox_of_a_plain_server_after_the_stop(self):
        payer, guard, a, b, c, p = self.scenario()
        with self.pulling(db_error_in={(b.name, "B2")}):
            self.servers(a, b, c, p)._fetch_mail()
        flags = [f for m in self.boxes[p.name].folders["INBOX"] for f in m["flags"]]
        self.assertIn("\\Seen", flags, "Odoo did not read the INBOX of the plain server")
        self.assertEqual(self.trace(c), [], "a server after the error was connected to")

    def test_p1_pair_a_pass_with_no_error_of_the_database_fixes_nothing(self):
        payer, guard, a, b, c, p = self.scenario()
        caller = self.caller_row()
        with self.pulling():
            self.servers(a, b, c)._fetch_mail()
        self.assertEqual(self.booked("a", "b1", "c"), [], "a pass that went well fixed the mail it took: the caller fixes")
        self.assertEqual(self.row_seen_by_third(caller), 0, "a pass that went well fixed what the caller wrote")
        self.assertEqual(self.fixed(a, b, c)["B"]["error_date"], None)

    def test_p1_pair_a_refusal_of_a_mailbox_does_not_stop_the_pass_and_fixes_nothing(self):
        payer, guard, a, b, c, p = self.scenario()
        caller = self.caller_row()
        self.refuse[b.name] = UserError("the mailbox refuses the login")
        with self.pulling():
            self.servers(a, b, c)._fetch_mail()
        self.assertNotEqual(self.trace(c), [], "the pass stopped at a refusal of a mailbox")
        self.assertEqual(self.row_seen_by_third(caller), 0, "a refusal of a mailbox fixed what the caller wrote")
        self.assertFalse(self.fixed(b)["B"]["error_date"], "the refusal was fixed with no reason: the caller does it")

    def test_p2_the_three_entries_stop_alike_whatever_the_kind_of_server(self):
        for entry in ("schedule", "server", "folder"):
            for plain_b in (False, True):
                with self.subTest(entry=entry, plain=plain_b):
                    self.fresh()
                    payer, guard, a, b, c, p = self.scenario(plain_b=plain_b)
                    folders = b.folder_ids
                    with self.pulling(db_error_in={(b.name, "B2")}):
                        self.run_entry(entry, self.servers(a, b, c), folders)
                    rows = self.fixed(b, c)
                    self.assertTrue(rows["B"]["error_date"], f"{entry}: no refusal on the server whose folder the database failed on")
                    self.assertFalse(rows["C"]["error_date"], f"{entry}: a server after the error was refused")
                    self.assertEqual(self.booked("b1"), [], f"{entry}: the mail of the pass stayed after the error")

    def test_p3_the_refusal_outlives_the_caller_rolling_back(self):
        payer, guard, a, b, c, p = self.scenario()
        caller = self.caller_row()
        with self.pulling(db_error_in={(b.name, "B2")}):
            self.servers(a, b, c)._fetch_mail()
        self.cr.rollback()
        rows = self.fixed(guard, b)
        self.assertTrue(rows["B"]["error_date"], "the caller rolled back and the refusal went with it")
        self.assertTrue(rows["G"]["error_date"], "the caller rolled back and the refusal of the guard went with it")
        self.assertEqual(self.booked("a", "b1"), [])

    def test_p4_what_the_caller_wrote_before_the_pass_is_fixed_with_the_refusals_and_is_not_taken_back(self):
        payer, guard, a, b, c, p = self.scenario()
        caller = self.caller_row()
        with self.pulling(db_error_in={(b.name, "B2")}):
            self.servers(a, b, c)._fetch_mail()
        self.cr.rollback()
        self.assertEqual(self.row_seen_by_third(caller), 1, "the error took back what the caller wrote before the pass")
        self.assertEqual(self.booked("a", "b1"), [], "the error did not take back what the pass wrote")

    def test_p5_the_words_of_the_stop_are_fixed_words_and_not_the_text_of_the_database(self):
        payer, guard, a, b, c, p = self.scenario()
        with self.pulling(db_error_in={(b.name, "B2")}):
            self.servers(a, b, c)._fetch_mail()
        words = self.fixed(b)["B"]["error_message"]
        self.assertEqual(words, DATABASE_WORDS)
        self.assertNotIn("division", (words or "").lower())


class TestTheErrorOfAnEarlierPassIsNotClearedBeforeTheFoldersAreRead(PassCase):
    """P8: Odoo reads the INBOX well and the folders were not read to their end."""

    def test_p8_a_server_that_the_pass_did_not_reach_keeps_its_error_though_its_inbox_was_read(self):
        payer = self.partner()
        failing = self.server("X", ["X1"], mailbox={"X1": [(self.letter(PAYER, "x"), [])]})
        p = self.server(
            "P",
            ["P1"],
            plain=True,
            mailbox={"INBOX": [(self.letter(STRANGER, "p"), [])], "P1": [(self.letter(PAYER, "p1"), [])]},
            error_date=fields.Datetime.now() - timedelta(days=1),
            error_message="an error of an earlier pass",
        )
        self.commit()
        with self.pulling(db_error_in={(failing.name, "X1")}):
            self.servers(failing, p)._fetch_mail()
        row = self.fixed(p)["P"]
        self.assertEqual(row["error_message"], "an error of an earlier pass", "Odoo cleared the error of a server whose folders were not read")
        self.assertTrue(row["error_date"])
        # the pair: a pass in which every folder is read clears it
        with self.pulling():
            self.servers(p)._fetch_mail()
        self.assertFalse(self.fixed(p)["P"]["error_date"], "a pass that read every folder did not clear the error")

    def test_p8_a_server_that_was_read_and_taken_back_by_the_common_point_keeps_its_error(self):
        payer = self.partner()
        a = self.server(
            "A",
            ["A1"],
            plain=True,
            mailbox={"INBOX": [(self.letter(STRANGER, "i"), [])], "A1": [(self.letter(PAYER, "a"), [])]},
            error_date=fields.Datetime.now() - timedelta(days=1),
            error_message="an error of an earlier pass",
        )
        b = self.server("B", ["B1"], mailbox={"B1": [(self.letter(PAYER, "b"), [])]})
        self.commit()
        with self.pulling(db_error_in={(b.name, "B1")}):
            self.servers(a, b)._fetch_mail()
        self.assertTrue(self.fixed(a)["A"]["error_date"], "the error of A went with the clearing of Odoo, and its mail was taken back")
        self.assertEqual(self.booked("a"), [])

    def test_p8_pair_a_plain_server_without_folders_loses_its_error_when_its_inbox_is_read(self):
        q = self.server(
            "Q", [], plain=True, mailbox={"INBOX": [(self.letter(STRANGER, "q"), [])]},
            error_date=fields.Datetime.now() - timedelta(days=1), error_message="an earlier error",
        )
        self.commit()
        with self.pulling():
            self.servers(q)._fetch_mail()
        self.assertFalse(self.fixed(q)["Q"]["error_date"], "a server with no folder to read keeps an error that Odoo clears")


class TestReadIsTold(PassCase):
    """P9, P10: when a server counts as read, and when it does not."""

    def two(self, plain=False):
        payer = self.partner()
        s = self.server("S", ["S1", "S2"], plain=plain, mailbox={
            "INBOX": [(self.letter(STRANGER, "i"), [])],
            "S1": [(self.letter(PAYER, "s1"), [])], "S2": [(self.letter(PAYER, "s2"), [])],
        })
        self.commit()
        return s

    def test_p9_a_clean_pass_makes_a_folders_only_server_read_and_moves_the_last_attempt(self):
        s = self.two()
        with self.pulling():
            self.servers(s)._fetch_mail()
            self.cr.commit()
        row = self.fixed(s)["S"]
        self.assertTrue(row["read_date"], "a server whose every folder was read is not told read")
        self.assertTrue(row["date"], "the last attempt did not move")

    def test_p9_a_server_the_pass_did_not_reach_is_not_read_and_its_attempt_does_not_move(self):
        payer = self.partner()
        failing = self.server("F", ["F1"], mailbox={"F1": [(self.letter(PAYER, "f"), [])]})
        c = self.server("C", ["C1"], mailbox={"C1": [(self.letter(PAYER, "c"), [])]})
        self.commit()
        with self.pulling(db_error_in={(failing.name, "F1")}):
            self.servers(failing, c)._fetch_mail()
        row = self.fixed(c)["C"]
        self.assertFalse(row["read_date"], "a server that was never reached is told read")
        c.invalidate_recordset()
        self.assertFalse(c.date, "the attempt moved for a server that was never attempted")

    def test_p9_a_server_whose_mail_was_taken_back_by_the_common_point_is_not_read(self):
        payer = self.partner()
        a = self.server("A", ["A1"], mailbox={"A1": [(self.letter(PAYER, "a"), [])]})
        b = self.server("B", ["B1"], mailbox={"B1": [(self.letter(PAYER, "b"), [])]})
        self.commit()
        with self.pulling(db_error_in={(b.name, "B1")}):
            self.servers(a, b)._fetch_mail()
        self.assertFalse(self.fixed(a)["A"]["read_date"], "a server whose mail the books took back was told read")

    def test_p9_a_plain_server_is_never_told_read(self):
        for case in ("clean", "mail_raises", "batch_limit", "not_reached"):
            with self.subTest(case=case):
                self.fresh()
                letters = [(self.letter(STRANGER, f"i{n}"), []) for n in range(51 if case == "batch_limit" else 3)]
                s = self.server("S", [], plain=True, mailbox={"INBOX": letters})
                self.commit()
                core = {}
                if case == "not_reached":
                    core = {"patch_core": True}
                with self.pulling(core_letters_raise={2} if case == "mail_raises" else ()):
                    if case == "not_reached":
                        with patch.object(CoreFetchmailServer, "_fetch_mail", lambda servers, batch_limit=50: None):
                            self.servers(s)._fetch_mail()
                    else:
                        self.servers(s)._fetch_mail()
                row = self.fixed(s)["S"]
                self.assertFalse(row["read_date"], f"{case}: a server whose INBOX Odoo reads is told read")
                if case == "not_reached":
                    self.assertFalse(row["date"], "the attempt moved though Odoo never reached the server")
                else:
                    self.assertTrue(row["date"], f"{case}: Odoo wrote the last attempt and the page cannot tell")

    def test_p9_a_writer_outside_the_pass_does_not_make_a_server_read(self):
        s = self.two()
        s.write({"error_date": fields.Datetime.now(), "error_message": "refused"})
        s.write({"error_date": False, "error_message": False})
        self.commit()
        self.assertFalse(self.fixed(s)["S"]["read_date"], "clearing an error is not reading the mailbox")

    def test_p10_a_mail_that_matches_nothing_and_a_mail_the_books_hold_are_ordinary_outcomes(self):
        payer = self.partner()
        s = self.server("S", ["S1"], mailbox={"S1": [
            (self.letter(PAYER, "ok"), []), (self.letter(STRANGER, "nobody"), []), (self.letter(PAYER, "again"), []),
        ]}, error_date=fields.Datetime.now() - timedelta(days=1), error_message="an earlier pass")
        self.commit()
        with self.pulling():
            self.servers(s)._fetch_mail()
            self.cr.commit()
        row = self.fixed(s)["S"]
        self.assertTrue(row["read_date"], "an ordinary outcome stopped the server from being read")
        self.assertFalse(row["error_date"], "an ordinary outcome kept the earlier error")
        self.assertEqual(self.booked("ok", "again"), ["ok", "again"])

    def test_p10_a_mail_that_raises_means_the_folder_was_not_read_to_its_end(self):
        payer = self.partner()
        letters = [(self.letter(PAYER, "one"), []), (self.letter(PAYER, "two"), []), (self.letter(PAYER, "three"), [])]
        fresh = self.server("S", ["S1"], mailbox={"S1": list(letters)})
        sick = self.server(
            "T", ["T1"], mailbox={"T1": list(letters)},
            error_date=fields.Datetime.now() - timedelta(days=1), error_message="an earlier pass",
        )
        self.commit()
        folder_model = self.registry["fetchmail.server.folder"]
        original = folder_model.apply_matching

        def apply(folder, connection, uid):
            if number(uid) == "2":
                raise UserError("the mail cannot be read")
            return original(folder, connection, uid)

        with self.pulling(), patch.object(folder_model, "apply_matching", apply):
            self.servers(fresh, sick)._fetch_mail()
            self.cr.commit()
        rows = self.fixed(fresh, sick)
        self.assertFalse(rows["S"]["read_date"], "a server with a mail that raised was told read")
        self.assertIn("1 message", rows["S"]["error_message"] or "", "the refusal does not say that one mail was not taken")
        self.assertNotIn("cannot be read", rows["S"]["error_message"] or "", "the text of the error of the mail is in the words")
        self.assertFalse(rows["T"]["read_date"])
        self.assertEqual(rows["T"]["error_message"], "an earlier pass", "the earlier error was cleared, or its first words were replaced, by a folder that did not read to its end")
        # the pair: the next pass, in which no mail raises, clears both and the servers are read
        with self.pulling():
            self.servers(fresh, sick)._fetch_mail()
            self.cr.commit()
        for name, row in self.fixed(fresh, sick).items():
            self.assertFalse(row["error_date"], f"{name}: a pass in which no mail raised did not clear the refusal")
            self.assertTrue(row["read_date"], f"{name}: not told read")

    def test_p10_a_database_error_inside_the_point_of_a_mail_stops_the_pass_and_refuses_only_the_started(self):
        payer = self.partner()
        a = self.server("A", ["A1"], mailbox={"A1": [(self.letter(PAYER, "a1"), []), (self.letter(PAYER, "a2"), [])]})
        c = self.server("C", ["C1"], mailbox={"C1": [(self.letter(PAYER, "c1"), [])]})
        self.commit()
        folder_model = self.registry["fetchmail.server.folder"]
        original = folder_model.apply_matching

        def apply(folder, connection, uid):
            if number(uid) == "2":
                folder.env.cr.execute("SELECT 1/0")
            return original(folder, connection, uid)

        with self.pulling(), patch.object(folder_model, "apply_matching", apply):
            self.servers(a, c)._fetch_mail()
        self.cr.rollback()
        rows = self.fixed(a, c)
        self.assertTrue(rows["A"]["error_date"], "the server of the failed mail has no refusal")
        self.assertFalse(rows["C"]["error_date"], "a server that was not started was refused")
        self.assertEqual((rows["C"]["read_date"], rows["C"]["date"]), (None, None))
        self.assertEqual(self.trace(c), [], "a server after the error was connected to")
        self.assertEqual(self.booked("a1", "a2", "c1"), [], "the mail of the pass stayed")


class TestNoSecondCursor(BaseCase):
    """P7: the pass has one transaction; the field of a refusal has the writers that the design names."""

    GUARDED = {"error_date", "error_message", "read_date"}
    ALLOWED = {"_record_refusal", "_clear_refusal", "_mark_read", "write", "_write_words_cleaned"}

    def sources(self):
        models = pathlib.Path(__file__).resolve().parent.parent / "models"
        return {path.name: ast.parse(path.read_text()) for path in models.glob("*.py")}

    def test_p7_no_module_opens_a_second_cursor(self):
        for name, tree in self.sources().items():
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    function = node.func
                    called = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
                    self.assertNotIn(called, {"db_connect"}, f"{name}:{node.lineno} opens a connection of its own")
                    if called == "cursor":
                        self.fail(f"{name}:{node.lineno} opens a cursor of its own: the pass has one transaction")

    def test_p7_the_fields_of_a_refusal_are_written_by_the_named_places_only(self):
        for name, tree in self.sources().items():
            for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                for node in ast.walk(function):
                    written = None
                    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in self.GUARDED:
                        written = node.attr
                    if isinstance(node, ast.Dict):
                        keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
                        if keys & self.GUARDED and function.name not in self.ALLOWED:
                            written = "a dictionary of values"
                    if written and function.name not in self.ALLOWED:
                        self.fail(f"{name}:{node.lineno} writes {written} in {function.name}, which is not a door of the refusal")


SCENARIOS = {
    "seen_on_fetch": {"seen": "on_fetch"},
    "seen_all": {"seen": "all"},
    "seen_matching": {"seen": "matching"},
    "seen_none": {"seen": "none"},
    "delete_matching": {"seen": "none", "delete_matching": True},
    "archive": {"seen": "none", "archive_path": "Archive"},
    "flag_nonmatching": {"seen": "none", "flag_nonmatching": True},
}


class TestThePassDoesToTheMailboxWhatItDidBefore(PassCase):
    """P6: on a server with real flags, copy and expunge, what a pass does to the mailbox, mail by mail, is what the module did before this change.

    The data of `data_pull_as_before.json` was taken by running these same scenarios on the
    module as it stood at the sha it names (without this change), in a copy of its own. Where the
    change is meant to differ (a database error stops the pass), the expectation is written in
    the test and not taken from that file. The scenario `seen_on_fetch` is the one exception in the file: it was taken again when a pass began to fetch a mail without marking it
    seen and to mark it after it was taken in (a mail that fails, or that is refused, stays unseen); its commands differ, the flags of the mailbox and the books at the end are the same.
    """

    def run_scenario(self, options, folders=("S1",), db_error=None):
        payer = self.partner()
        self.env["mail.message"].create(
            {
                "message_id": f"<{self.token}-dup@example.test>",
                "model": "res.partner",
                "res_id": payer.id,
                "message_type": "email",
                "body": "the books hold it already",
            }
        )
        mailbox = {
            path: [
                (self.letter(PAYER, "ok"), []),
                (self.letter(STRANGER, "nobody"), []),
                (self.letter(PAYER, "dup"), []),
            ]
            for path in folders
        }
        server = self.server("S", [(path, dict(options, **({"fetch_new_uids_only": True} if db_error == "after_the_mails" else {}))) for path in folders], mailbox=mailbox)
        self.commit()
        folder_model = self.registry["fetchmail.server.folder"]
        patches = []
        if db_error == "after_the_mails":
            patches.append(patch.object(folder_model, "_remember_uids", lambda folder, *a, **k: folder.env.cr.execute("SELECT 1/0")))
        if db_error == "in_the_point_of_a_mail":
            original = folder_model.update_msg

            def update(folder, connection, uid, *a, **k):
                if number(uid) == "2":
                    folder.env.cr.execute("SELECT 1/0")
                return original(folder, connection, uid, *a, **k)

            patches.append(patch.object(folder_model, "update_msg", update))
        with self.pulling(), ExitStack() as stack:
            for one in patches:
                stack.enter_context(one)
            self.servers(server)._fetch_mail()
        self.cr.commit()
        box = self.boxes[server.name]
        return {
            "trace": [list(step) for step in box.trace],
            "mailbox": {path: [[uid, flags] for uid, flags in letters] for path, letters in box.state().items()},
            "books": self.booked("ok", "nobody", "dup"),
        }

    def baseline(self):
        if not BASELINE.exists():
            return None
        return json.loads(BASELINE.read_text())

    def test_p6_every_setting_of_a_folder_does_to_the_mailbox_what_it_did_before(self):
        taken = {}
        for name, options in SCENARIOS.items():
            self.fresh()
            taken[name] = self.run_scenario(options)
        known = self.baseline()
        if known is None:
            # no baseline yet: the module as it stood is being measured; the numbers are in the log
            _logger.warning("BASELINE-BEGIN %s BASELINE-END", json.dumps(taken, sort_keys=True))
            self.fail("there is no data of what the pull did before the change (data_pull_as_before.json)")
        for name, got in taken.items():
            with self.subTest(setting=name):
                self.assertEqual(got, known["scenarios"][name], f"{name}: the pass does to the mailbox, or to the books, other than it did")

    def test_p6_a_database_error_after_the_mails_of_a_folder_stops_the_pass_before_the_next_folder(self):
        got = self.run_scenario(SCENARIOS["seen_all"], folders=("S1", "S2"), db_error="after_the_mails")
        trace = [tuple(step) for step in got["trace"]]
        self.assertIn(("fetch", "S1", "3", "(BODY.PEEK[])"), trace, "the mails of the first folder were read as before the error")
        self.assertFalse([step for step in trace if step[:2] == ("select", "S2")], "the pass went on to the next folder after a database error")
        self.assertEqual(got["books"], ["dup"], "the mail of a pass that stopped on a database error stayed in the books (only the duplicate, held before the pass, is there)")

    def test_p6_a_database_error_in_the_point_of_a_mail_stops_the_pass_at_that_mail(self):
        got = self.run_scenario(SCENARIOS["seen_all"], folders=("S1", "S2"), db_error="in_the_point_of_a_mail")
        trace = [tuple(step) for step in got["trace"]]
        self.assertIn(("fetch", "S1", "2", "(BODY.PEEK[])"), trace)
        self.assertFalse([step for step in trace if step[:3] == ("fetch", "S1", "3")], "the pass went on to the next mail after a database error in its point")
        self.assertFalse([step for step in trace if step[:2] == ("select", "S2")], "the pass went on to the next folder")
        self.assertEqual(got["books"], ["dup"], "the mail of the pass stayed in the books (only the duplicate, held before the pass, is there)")
