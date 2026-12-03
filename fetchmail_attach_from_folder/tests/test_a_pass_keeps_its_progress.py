# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A pass run by the job of the cron keeps what it took, and stops when the job has no time left.

The job of the cron has two minutes (`cron_end_time`), and the server kills a pass that goes on after them and takes back everything it did. A pass that reads a folder of thousands of mails
in one transaction then never ends: nothing it took reaches the books, the cursor stays where it was, the error of an earlier pass is never taken away, and a healthy server that stands
after it in the order is read again and again and never saved. What the tests expect comes from these sentences, not from the code under test:

- in the job of the cron every mail is fixed with the cursor that says where the unbroken run of mail taken ends (`ir.cron._commit_progress`, the way the core of Odoo fixes the mails of a plain
  server), so a pass that is killed, or that stops because the time is out, loses at most the mail it was on;
- when the time is out the pass stops: what it took stays, the folder is "not read to its end" (no refusal, no moment of reading, a moment of its own, `unfinished_date`), and the next pass goes on
  from the cursor;
- a pass that connected and took mail takes the error of an earlier pass away, unless another folder of the server refused or was never reached;
- a folder without a cursor reads from its start every time, so it is read after the folders that have one, and does not take their time;
- a pass of a caller that owns its transaction (a button, a test) fixes nothing: the caller does.
"""

import itertools
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError

from .test_one_pass_one_transaction import PAYER, PassCase, number

CURSOR = {"fetch_new_uids_only": True}


class Killed(BaseException):
    """What kills a pass when the server reloads: not an `Exception`, so nothing of the pass catches it."""


class CronPassCase(PassCase):
    def mails(self, *tags):
        return [(self.letter(PAYER, tag), []) for tag in tags]

    def cron_pass(self, budget):
        """The pulling doubles, the pass in the job of the cron, and a `_commit_progress` that commits for real and answers the seconds the script gives, then none."""
        self.env = self.env(context=dict(self.env.context, ir_cron_progress_id=1, cron_id=self.env.ref("mail.ir_cron_mail_gateway_action").id, cron_end_time=10**12))
        seconds = iter(budget)
        self.commits = []

        def commit_progress(cron, processed=0, *, remaining=None, deactivate=False):
            cron.env.cr.commit()
            self.commits.append(processed)
            return next(seconds, 0.0)

        stack = self.pulling()
        stack.enter_context(patch.object(self.registry["ir.cron"], "_commit_progress", commit_progress))
        return stack

    def run_pass(self, budget, *servers):
        with self.cron_pass(budget):
            self.servers(*servers)._fetch_mail()
        self.cr.commit()

    def cursor_of(self, folder):
        with self.registry.cursor() as cr:
            cr.execute("SELECT last_uid, uid_validity FROM fetchmail_server_folder WHERE id = %s", (folder.id,))
            return cr.fetchone()

    def row_of(self, server):
        """{error_date, error_message, read_date, unfinished_date, date} as a connection of its own sees them; a moment the model does not have yet reads as None."""
        with self.registry.cursor() as cr:
            cr.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'fetchmail_server'")
            columns = {row[0] for row in cr.fetchall()}
            names = ("error_date", "error_message", "read_date", "unfinished_date", "date")
            cr.execute("SELECT " + ", ".join(name if name in columns else "NULL" for name in names) + " FROM fetchmail_server WHERE id = %s", (server.id,))
            return dict(zip(names, cr.fetchone()))

    def earlier_error(self):
        return {"error_date": fields.Datetime.now() - timedelta(days=1), "error_message": "an earlier pass"}


class TestACronPassKeepsWhatItTook(CronPassCase):
    def six(self, **values):
        self.partner()
        server = self.server("S", [("S1", CURSOR)], mailbox={"S1": self.mails("m1", "m2", "m3", "m4", "m5", "m6")}, **values)
        self.commit()
        return server

    def test_a_pass_that_runs_out_of_time_keeps_the_mails_it_took_and_the_cursor_and_the_next_pass_goes_on(self):
        server = self.six(**self.earlier_error())
        # the seconds the job has left: before the folder, after each mail; the fourth mail takes the last
        self.run_pass([100.0] * 4 + [0.0], server)
        self.assertEqual(self.booked("m1", "m2", "m3", "m4", "m5", "m6"), ["m1", "m2", "m3", "m4"], "what the pass took before the time was out is not in the books")
        self.assertEqual(self.cursor_of(server.folder_ids), ("4", "1"), "the cursor does not say where the unbroken run of mail taken ends")
        row = self.row_of(server)
        self.assertFalse(row["error_date"], "the pass connected and took mail, and the error of an earlier pass stays")
        self.assertFalse(row["read_date"], "a folder that was not read to its end was told read")
        self.assertTrue(row["unfinished_date"], "nothing says that the folder was not read to its end")
        self.assertTrue(row["date"], "the last attempt did not move")
        # the pair: the next pass, with time, goes on from the cursor and reads the rest
        self.run_pass(itertools.repeat(3600.0), server)
        self.assertEqual(self.booked("m1", "m2", "m3", "m4", "m5", "m6"), ["m1", "m2", "m3", "m4", "m5", "m6"])
        self.assertEqual(self.cursor_of(server.folder_ids), ("6", "1"))
        row = self.row_of(server)
        self.assertTrue(row["read_date"], "a folder that was read to its end is not told read")
        self.assertFalse(row["unfinished_date"], "the moment of 'not read to its end' stays after the folder was read to its end")

    def test_a_pass_with_all_the_time_it_needs_takes_every_mail_and_the_server_is_read(self):
        server = self.six()
        self.run_pass(itertools.repeat(3600.0), server)
        self.assertEqual(self.booked("m1", "m2", "m3", "m4", "m5", "m6"), ["m1", "m2", "m3", "m4", "m5", "m6"])
        row = self.row_of(server)
        self.assertTrue(row["read_date"])
        self.assertFalse(row["unfinished_date"])
        self.assertEqual(self.commits, [0] + [1] * 6, "the pass did not fix once before the folder and once after every mail")

    def test_a_pass_that_is_killed_loses_only_the_mail_it_was_on(self):
        server = self.six()
        folder_model = self.registry["fetchmail.server.folder"]
        original = folder_model.apply_matching

        def apply(folder, connection, uid):
            if number(uid) == "5":
                raise Killed()
            return original(folder, connection, uid)

        # not `assertRaises`: the one of Odoo opens a point on the cursor of the test, and a pass that fixes cannot run inside a point
        with patch.object(folder_model, "apply_matching", apply):
            try:
                self.run_pass(itertools.repeat(3600.0), server)
            except Killed:
                pass
            else:
                self.fail("the probe did not kill the pass")
        self.assertEqual(self.booked("m1", "m2", "m3", "m4", "m5", "m6"), ["m1", "m2", "m3", "m4"], "a pass that was killed took back the mails it had taken")
        self.assertEqual(self.cursor_of(server.folder_ids), ("4", "1"), "the cursor of a pass that was killed is not where its last fixed mail is")

    def test_a_mail_that_raises_is_not_taken_the_cursor_stays_before_it_and_the_others_are_taken(self):
        server = self.six()
        folder_model = self.registry["fetchmail.server.folder"]
        original = folder_model.apply_matching

        def apply(folder, connection, uid):
            if number(uid) == "3":
                raise UserError("the mail cannot be read")
            return original(folder, connection, uid)

        with patch.object(folder_model, "apply_matching", apply):
            self.run_pass(itertools.repeat(3600.0), server)
        self.assertEqual(self.booked("m1", "m2", "m3", "m4", "m5", "m6"), ["m1", "m2", "m4", "m5", "m6"])
        self.assertEqual(self.cursor_of(server.folder_ids), ("2", "1"), "the cursor went past a mail that was not taken")
        row = self.row_of(server)
        self.assertIn("1 message", row["error_message"] or "", "the refusal does not say that one mail was not taken")
        self.assertFalse(row["read_date"])


class TestAPartialPassAndTheErrorOfAnEarlierPass(CronPassCase):
    def test_a_folder_not_reached_because_the_time_ran_out_keeps_the_error_of_its_server(self):
        self.partner()
        server = self.server("S", [("S1", CURSOR), ("S2", CURSOR)], mailbox={"S1": self.mails("a1", "a2", "a3"), "S2": self.mails("b1")}, **self.earlier_error())
        self.commit()
        self.run_pass([100.0, 0.0], server)
        row = self.row_of(server)
        self.assertEqual(self.booked("a1", "a2", "a3", "b1"), ["a1"], "the pass did not stop when the time was out")
        self.assertEqual(row["error_message"], "an earlier pass", "the error was taken away by a pass that never reached the second folder")
        self.assertFalse(row["unfinished_date"], "a server with a folder that was never reached is told 'not read to its end': it is not read at all")

    def test_a_pass_with_no_time_before_the_first_folder_reads_nothing_and_moves_nothing(self):
        self.partner()
        server = self.server("S", [("S1", CURSOR)], mailbox={"S1": self.mails("a1")}, **self.earlier_error())
        self.commit()
        self.run_pass([0.0], server)
        row = self.row_of(server)
        self.assertEqual(self.trace(server), [], "the pass connected to a mailbox with no time left")
        self.assertEqual(row["error_message"], "an earlier pass")
        self.assertFalse(row["date"], "the last attempt moved for a server that was not tried")


class TestAFolderWithoutACursorDoesNotTakeTheTimeOfTheOthers(CronPassCase):
    def two(self, cursor_of_a):
        self.partner()
        a = self.server("A", [("A1", CURSOR if cursor_of_a else {})], mailbox={"A1": self.mails("a1", "a2", "a3", "a4", "a5")})
        b = self.server("B", [("B1", CURSOR)], mailbox={"B1": self.mails("b1", "b2", "b3")})
        self.commit()
        return a, b

    def test_the_folders_with_a_cursor_are_read_before_the_folder_without_one(self):
        a, b = self.two(cursor_of_a=False)
        # the time is for six steps: the check before each folder and four mails
        self.run_pass([100.0] * 5 + [0.0], a, b)
        # `booked` answers in the order of the names it is asked: the folder that has a cursor took its three mails, the one without took the one step that was left
        self.assertEqual(self.booked("a1", "a2", "a3", "a4", "a5", "b1", "b2", "b3"), ["a1", "b1", "b2", "b3"], "the folder without a cursor, first in the order, took the time of the folder that has one")

    def test_the_folders_that_all_have_a_cursor_keep_the_order_they_were_given(self):
        a, b = self.two(cursor_of_a=True)
        self.run_pass([100.0] * 5 + [0.0], a, b)
        self.assertEqual(self.booked("a1", "a2", "a3", "a4", "a5", "b1", "b2", "b3"), ["a1", "a2", "a3", "a4", "a5"])


class TestADatabaseErrorInTheJobKeepsTheMailsBeforeIt(CronPassCase):
    def test_the_mails_fixed_before_the_error_stay_and_the_pass_is_over_at_the_error(self):
        self.partner()
        a = self.server("A", [("A1", CURSOR)], mailbox={"A1": self.mails("a1", "a2")})
        b = self.server("B", [("B1", CURSOR)], mailbox={"B1": self.mails("b1")})
        c = self.server("C", [("C1", CURSOR)], mailbox={"C1": self.mails("c1")})
        self.commit()
        with self.cron_pass(itertools.repeat(3600.0)):
            with patch.object(self.registry["fetchmail.server.folder"], "get_message_uids", self.failing_in(b)):
                self.servers(a, b, c)._fetch_mail()
        self.cr.commit()
        self.assertEqual(self.booked("a1", "a2", "b1", "c1"), ["a1", "a2"], "what the pass fixed before the error was taken back")
        self.assertTrue(self.row_of(b)["error_date"], "the server on whose folder the database failed has no refusal")
        self.assertFalse(self.row_of(a)["error_date"])
        self.assertEqual(self.trace(c), [], "the pass went on after an error of the database")

    def failing_in(self, server):
        original = self.registry["fetchmail.server.folder"].get_message_uids

        def get_message_uids(folder, connection, criteria):
            if folder.server_id.id == server.id:
                folder.env.cr.execute("SELECT 1/0")
            return original(folder, connection, criteria)

        return get_message_uids


class TestAPassOfACallerThatOwnsItsTransactionFixesNothing(CronPassCase):
    def test_the_button_of_a_folder_does_not_fix_what_the_caller_wrote(self):
        self.partner()
        server = self.server("S", [("S1", CURSOR)], mailbox={"S1": self.mails("m1", "m2")})
        self.commit()
        caller = self.caller_row()
        calls = []
        with self.pulling() as stack:
            stack.enter_context(patch.object(self.registry["ir.cron"], "_commit_progress", lambda cron, *a, **k: calls.append(a) or 3600.0))
            server.folder_ids.fetch_mail()
        self.assertEqual(calls, [], "a pass that is not in the job of the cron fixed the transaction of its caller")
        self.assertEqual(self.row_seen_by_third(caller), 0, "the button fixed what the caller wrote before it")
        self.assertEqual(self.booked("m1", "m2"), [], "the button fixed the mails it took")
