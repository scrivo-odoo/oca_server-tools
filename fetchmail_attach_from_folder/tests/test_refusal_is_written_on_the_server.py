# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A pull of the folders that cannot reach or read a mailbox says so on its server.

A person looks at the fields "Last Error Date" and "Last Error Message" of a server to
know whether its mail is read. Odoo writes them when the pull of the INBOX fails, but
a server that is read by its folders only is not pulled by Odoo, and its refusal went
to the log alone: a mailbox whose login was refused for days looked healthy.

What the tests expect comes from these sentences, not from the code under test:

- a pull of the folders in which the login is refused, the mailbox is not reached, the
  archive folder is refused or the folder will not be read writes the first moment of
  the error and its words (one short line, with no password and no token of the
  server) on the server, and does not raise: the other mailboxes are read and the
  scheduled action is not switched off;
- the first moment is written once, the next refusal leaves it where it was;
- an error that has lasted more than MAIL_SERVER_DEACTIVATE_TIME stops the server
  (draft) and tells the administrator, as the pull of Odoo does; one that has lasted
  less does not;
- a server read by its folders only loses its error when every folder that is
  confirmed was read in the pass; one refused folder keeps it; a server's refusal
  does not touch another server;
- what is asked by a person (confirming a folder) raises to that person and writes
  nothing on the server.
"""

from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.addons.mail.models.fetchmail import (
    MAIL_SERVER_DEACTIVATE_TIME,
    FetchmailServer as CoreFetchmailServer,
)
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

FOLDER_LOGGER = "odoo.addons.fetchmail_attach_from_folder.models.fetchmail_server_folder"
PASSWORD = "a-password-of-the-mailbox-that-must-not-leave"
WORDS = "[AUTHENTICATIONFAILED] Invalid credentials (Failure)"


class Connection:
    """What a pull does with the connection it is given: it closes it and logs out. `logout_error` is what the log-out raises (a connection that broke is not logged out cleanly either)."""

    def __init__(self, logout_error=None):
        self.logout_error = logout_error

    def close(self):
        pass

    def logout(self):
        if self.logout_error:
            raise self.logout_error


class TestRefusalIsWrittenOnTheServer(TransactionCase):
    def setUp(self):
        super().setUp()
        self.patch(self.cr, "commit", lambda: None)
        self.patch(self.cr, "rollback", lambda: None)
        self.model = self.env.ref("base.model_res_partner")

    def server(self, name, folders=("INBOX",), **values):
        """A confirmed server read by its folders only, whose folders are confirmed."""
        record = self.env["fetchmail.server"].create(
            {
                "name": name,
                "server": "imap.example.test",
                "port": 993,
                "is_ssl": True,
                "server_type": "imap",
                "user": f"{name}@example.test",
                "password": PASSWORD,
                "folders_only": True,
                "folder_ids": [
                    Command.create(
                        {
                            "path": path,
                            "model_id": self.model.id,
                            "model_field": "email",
                            "match_algorithm": "email_exact",
                            "mail_field": "from",
                            "seen": "none",
                            "flag_nonmatching": False,
                        }
                    )
                    for path in folders
                ],
            }
        )
        record.write({"state": "done", **values})
        record.folder_ids.write({"state": "done"})
        return record

    def pulling(self, connect=None, archive=None, retrieve=None):
        """The steps of the pull of a folder, each reading well unless it is given what to do.

        Each argument is an exception to raise, or a function of the record that
        decides (and returns what the step returns).
        """

        def step(action, default):
            def run(record, *args, **kwargs):
                if isinstance(action, BaseException):
                    raise action
                if action is not None:
                    return action(record)
                return default

            return run

        stack = ExitStack()
        stack.enter_context(
            patch.object(
                self.registry["fetchmail.server"],
                "_connect__",
                step(connect, Connection()),
            )
        )
        stack.enter_context(
            patch.object(
                self.registry["fetchmail.server.folder"],
                "check_imap_archive_folder",
                step(archive, None),
            )
        )
        stack.enter_context(
            patch.object(
                self.registry["fetchmail.server.folder"],
                "retrieve_imap_folder",
                step(retrieve, None),
            )
        )
        stack.enter_context(mute_logger(FOLDER_LOGGER))
        return stack

    def written(self, server):
        server.invalidate_recordset()
        return server.error_date, server.error_message

    def pull(self, *servers):
        """One scheduled pull over these servers, the way Odoo makes it."""
        return self.env["fetchmail.server"].browse([s.id for s in servers])._fetch_mail()

    def pull_quietly(self, *servers):
        """The pull as the scheduled action makes it; a failure of the clean-up that comes out of it is the defect, said as a failure of the probe."""
        try:
            return self.pull(*servers)
        except Exception as error:  # noqa: BLE001
            self.fail(f"the pull raised {error!r}: what went wrong while the connection was closed came out of it, and the refusals and the servers after it were lost")

    def assertTransactionUsable(self):
        try:
            self.cr.execute("SELECT 1")
        except Exception as error:  # noqa: BLE001
            self.fail(f"a database error that was caught left the transaction unusable: {error!r}")

    def refused(self, error=None):
        return error or UserError(f"{WORDS} for {PASSWORD}")

    # ---- a refusal of any step is written on the server

    def test_a_refused_connection_is_written_on_the_server_and_the_pull_goes_on(self):
        server = self.server("refused")
        with self.pulling(connect=self.refused()):
            result = self.pull(server)
        self.assertIsNone(result, "the pull raised: the scheduled action would be switched off")
        date, words = self.written(server)
        self.assertTrue(date, "the refusal is only in the log: the server looks healthy")
        self.assertIn("Invalid credentials", words)
        self.assertEqual(server.state, "done", "a mailbox that failed for a moment is stopped")

    def test_each_step_of_the_pull_of_a_folder_that_refuses_is_written(self):
        for step in ("connect", "archive", "retrieve"):
            with self.subTest(step=step):
                server = self.server(f"step_{step}")
                with self.pulling(**{step: ConnectionRefusedError(111, "Connection refused")}):
                    self.pull(server)
                date, words = self.written(server)
                self.assertTrue(date, f"a refusal of the step {step} is not written")
                self.assertIn("Connection refused", words)

    def test_a_pass_that_reads_the_folder_writes_no_error(self):
        server = self.server("reads_well")
        with self.pulling():
            self.pull(server)
        self.assertEqual(self.written(server), (False, False))

    def test_the_words_are_one_short_line_without_the_password_of_the_server(self):
        server = self.server("words")
        long_error = UserError(f"{WORDS}\nfor {PASSWORD}\n" + "x" * 1000)
        with self.pulling(connect=long_error):
            self.pull(server)
        _date, words = self.written(server)
        self.assertNotIn(PASSWORD, words)
        self.assertIn("Invalid credentials", words)
        self.assertEqual(len(words.splitlines()), 1, "the words are one line")
        self.assertLessEqual(len(words), 300)

    def test_a_token_that_the_mailbox_names_in_its_refusal_is_not_written(self):
        names = [n for n in self.env["fetchmail.server"]._fields if n.endswith("_token")]
        if not names:
            self.skipTest("no server type of this database holds a token")
        server = self.server("token")
        token = "a-token-of-the-mailbox-that-must-not-leave"
        server.sudo().write({names[0]: token})
        with self.pulling(connect=UserError(f"{WORDS} for {token}")):
            self.pull(server)
        _date, words = self.written(server)
        self.assertNotIn(token, words)
        self.assertIn("Invalid credentials", words)

    # ---- the first moment, five days

    def test_the_first_moment_of_the_error_is_written_once(self):
        server = self.server("first_moment")
        with self.pulling(connect=self.refused()):
            self.pull(server)
            first = server.error_date - timedelta(hours=3)
            server.write({"error_date": first})
            self.pull(server)
        self.assertEqual(self.written(server)[0], first)

    def test_an_error_older_than_the_deactivation_time_stops_the_server_and_a_younger_one_does_not(self):
        old = self.server(
            "old",
            error_date=fields.Datetime.now() - MAIL_SERVER_DEACTIVATE_TIME - timedelta(days=1),
            error_message="Authentication failed.",
        )
        young = self.server(
            "young",
            error_date=fields.Datetime.now() - timedelta(days=2),
            error_message="Authentication failed.",
        )
        with self.pulling(connect=self.refused()), patch.object(
            self.registry["ir.cron"], "_notify_admin"
        ) as told:
            self.pull(old, young)
        old.invalidate_recordset()
        young.invalidate_recordset()
        self.assertEqual((old.state, young.state), ("draft", "done"))
        self.assertEqual(told.call_count, 1, "the administrator is told of the one server that was stopped")

    # ---- the error goes away only when every folder was read

    def test_a_pass_that_reads_every_folder_takes_the_error_away(self):
        server = self.server(
            "was_sick",
            folders=("INBOX", "Bills"),
            error_date=fields.Datetime.now() - timedelta(days=1),
            error_message="Authentication failed.",
        )
        with self.pulling():
            self.pull(server)
        self.assertEqual(self.written(server), (False, False))

    def test_a_server_with_two_folders_of_which_one_is_refused_keeps_its_error(self):
        server = self.server("two_folders", folders=("INBOX", "Bills"))
        refuse_bills = lambda folder: (  # noqa: E731
            (_ for _ in ()).throw(UserError("Could not open folder")) if folder.path == "Bills" else None
        )
        with self.pulling(retrieve=refuse_bills):
            self.pull(server)
        self.assertTrue(self.written(server)[0], "the folder that was read took the error away")

    def test_a_pass_over_one_folder_does_not_take_away_the_error_of_the_other(self):
        server = self.server(
            "one_of_two",
            folders=("INBOX", "Bills"),
            error_date=fields.Datetime.now() - timedelta(days=1),
            error_message="Authentication failed.",
        )
        with self.pulling():
            server.folder_ids.filtered(lambda f: f.path == "INBOX").fetch_mail()
            self.assertTrue(self.written(server)[0], "one folder read, the other not read: the error stays")
            server.folder_ids.fetch_mail()
        self.assertEqual(self.written(server), (False, False))

    def test_a_refused_server_does_not_touch_another(self):
        refused, other = self.server("refused_now"), self.server("read_now")

        def only_the_first(record):
            if record == refused:
                raise UserError(WORDS)
            return Connection()

        with self.pulling(connect=only_the_first):
            self.pull(refused, other)
        self.assertTrue(self.written(refused)[0])
        self.assertEqual(self.written(other), (False, False))

    # ---- a server that Odoo pulls too

    def test_a_server_that_odoo_pulls_keeps_the_first_moment_of_a_refused_folder(self):
        """Odoo clears the error when the INBOX is read; the folder that is refused writes it again, and the first moment stays the first."""
        server = self.server("plain", folders_only=False)
        first = fields.Datetime.now() - timedelta(days=3)
        server.write({"error_date": first, "error_message": "a folder is refused"})

        def inbox_read(servers, batch_limit=50):
            servers.write({"error_date": False, "error_message": False})

        with self.pulling(connect=self.refused()), patch.object(
            CoreFetchmailServer, "_fetch_mail", inbox_read
        ):
            self.pull(server)
        self.assertEqual(self.written(server)[0], first)

    def test_a_folder_that_is_read_does_not_take_away_the_error_of_the_inbox_that_odoo_pulls(self):
        server = self.server("plain_inbox", folders_only=False)

        def inbox_refused(servers, batch_limit=50):
            servers.write(
                {"error_date": fields.Datetime.now(), "error_message": "the inbox is refused"}
            )

        with self.pulling(), patch.object(CoreFetchmailServer, "_fetch_mail", inbox_refused):
            self.pull(server)
        self.assertEqual(self.written(server)[1], "the inbox is refused")

    # ---- every writer of the words, not one of them (the pull of Odoo writes the field too)

    def test_a_refusal_that_the_pull_of_odoo_writes_has_no_secret_of_the_server(self):
        """The pull of Odoo for the INBOX writes `exception_to_unicode(error)` as it is; the words must come out clean whoever writes them."""
        server = self.server("plain_core", folders_only=False)
        with self.pulling(connect=self.refused()):
            self.pull(server)
        _date, words = self.written(server)
        self.assertTrue(words, "the refusal of the INBOX was not written at all")
        self.assertNotIn(PASSWORD, words, "the pull of Odoo wrote the password of the server in the words")
        self.assertIn("Invalid credentials", words)
        self.assertEqual(len(words.splitlines()), 1)
        self.assertLessEqual(len(words), 300)

    def test_the_words_of_a_server_take_no_secret_by_a_write_or_a_create_of_the_field(self):
        server = self.server("any_writer")
        server.write({"error_message": f"{WORDS}\nfor {PASSWORD}"})
        self.assertNotIn(PASSWORD, self.written(server)[1])
        self.assertEqual(len(self.written(server)[1].splitlines()), 1)
        created = self.env["fetchmail.server"].create(
            {
                "name": "created_with_words",
                "server": "imap.example.test",
                "port": 993,
                "is_ssl": True,
                "server_type": "imap",
                "user": "created@example.test",
                "password": PASSWORD,
                "error_message": f"{WORDS} for {PASSWORD}",
            }
        )
        self.assertNotIn(PASSWORD, self.written(created)[1])
        self.assertIn("Invalid credentials", self.written(created)[1])

    def test_the_words_that_hold_no_secret_are_kept_as_they_are_and_the_error_can_be_taken_away(self):
        server = self.server("plain_words")
        server.write({"error_date": fields.Datetime.now(), "error_message": "Authentication failed."})
        self.assertEqual(self.written(server)[1], "Authentication failed.")
        server.write({"error_date": False, "error_message": False})
        self.assertEqual(self.written(server), (False, False))

    # ---- what goes wrong while the connection is closed does not hide a refusal or stop the others

    def test_a_close_that_fails_after_a_refused_archive_does_not_hide_the_refusal(self):
        server = self.server("close_after_archive")
        broken = lambda record: Connection(ConnectionError("disconnect failed"))  # noqa: E731
        with self.pulling(connect=broken, archive=ConnectionError("archive failed")):
            self.pull_quietly(server)
        date, words = self.written(server)
        self.assertTrue(date, "the refusal of the archive folder was lost with the failure of the close")
        self.assertIn("archive failed", words, "the first error is the one that is kept")
        self.assertNotIn("disconnect failed", words)

    def test_a_close_that_fails_after_a_folder_was_read_is_written_and_the_folder_is_not_counted_read(self):
        clean = self.server("close_after_read")
        sick = self.server(
            "close_after_read_sick",
            error_date=fields.Datetime.now() - timedelta(days=1),
            error_message="Authentication failed.",
        )
        broken = lambda record: Connection(ConnectionError("disconnect failed"))  # noqa: E731
        with self.pulling(connect=broken):
            self.pull_quietly(clean, sick)
        date, words = self.written(clean)
        self.assertTrue(date, "a close that failed is not written")
        self.assertIn("disconnect failed", words)
        self.assertTrue(self.written(sick)[0], "a folder whose connection did not close was counted read and took the old error away")

    def test_a_close_that_fails_on_one_server_does_not_stop_the_servers_after_it(self):
        first, second = self.server("close_fails_first"), self.server("close_fine_second")
        pulled = []

        def connect(record):
            return Connection(ConnectionError("disconnect failed") if record == first else None)

        with self.pulling(connect=connect, retrieve=lambda folder: pulled.append(folder.server_id.name)):
            self.pull_quietly(first, second)
        self.assertEqual(pulled, ["close_fails_first", "close_fine_second"], "the servers after the one whose close failed were not read")
        self.assertTrue(self.written(first)[0])
        self.assertEqual(self.written(second), (False, False))

    def test_a_server_whose_refusal_cannot_be_written_does_not_stop_the_others_from_being_written(self):
        old = self.server(
            "write_fails",
            error_date=fields.Datetime.now() - MAIL_SERVER_DEACTIVATE_TIME - timedelta(days=1),
            error_message="Authentication failed.",
        )
        fresh = self.server("write_goes_on")
        with self.pulling(connect=self.refused()), patch.object(self.registry["ir.cron"], "_notify_admin", side_effect=RuntimeError("no mail to the administrator")):
            self.pull_quietly(old, fresh)
        self.assertTrue(self.written(fresh)[0], "the refusal of the server after the one whose notice failed was not written")

    def test_a_server_that_odoo_pulls_keeps_its_error_when_odoo_clears_it_and_the_folder_and_its_close_both_fail(self):
        server = self.server("plain_both_fail", folders_only=False)
        first = fields.Datetime.now() - timedelta(days=3)
        server.write({"error_date": first, "error_message": "a folder is refused"})

        def inbox_read(servers, batch_limit=50):
            servers.write({"error_date": False, "error_message": False})

        broken = lambda record: Connection(ConnectionError("disconnect failed"))  # noqa: E731
        with self.pulling(connect=broken, retrieve=ConnectionError("folder cut")), patch.object(CoreFetchmailServer, "_fetch_mail", inbox_read):
            self.pull_quietly(server)
        self.assertEqual(self.written(server)[0], first, "Odoo cleared the error after the INBOX and a folder that failed twice did not put it back")

    # ---- what the door sees, a database error that is real, the order for a server that Odoo pulls too

    def test_a_new_secret_that_is_written_in_the_same_write_as_the_words_is_not_left_in_them(self):
        secret = "a-brand-new-password-that-must-not-leave"
        server = self.server("new_secret")
        server.write({"password": secret, "error_message": f"{WORDS}\nfor {secret}"})
        words = self.written(server)[1]
        self.assertNotIn(secret, words, "the door cleaned by the old password and left the one written with the words")
        self.assertIn("Invalid credentials", words)
        self.assertEqual(len(words.splitlines()), 1)
        sudoed = self.server("new_secret_sudo")
        sudoed.sudo().write({"password": secret + "-2", "error_message": f"{WORDS} for {secret}-2"})
        self.assertNotIn(secret + "-2", self.written(sudoed)[1])
        one, two = self.server("new_secret_one"), self.server("new_secret_two")
        (one | two).write({"password": secret + "-3", "error_message": f"{WORDS} for {secret}-3"})
        for record in (one, two):
            self.assertNotIn(secret + "-3", self.written(record)[1])

    def test_a_new_token_that_is_written_in_the_same_write_as_the_words_is_not_left_in_them(self):
        names = [n for n in self.env["fetchmail.server"]._fields if n.endswith("_token")]
        if not names:
            self.skipTest("no server type of this database holds a token")
        token = "a-brand-new-token-that-must-not-leave"
        server = self.server("new_token")
        server.sudo().write({names[0]: token, "error_message": f"{WORDS} for {token}"})
        self.assertNotIn(token, self.written(server)[1])

    def test_a_database_error_while_a_refusal_is_written_does_not_stop_the_others_and_leaves_the_transaction_usable(self):
        first, second = self.server("db_error_write_first"), self.server("db_error_write_second")
        original = self.registry["fetchmail.server"]._record_refusal

        def record(server, error):
            if server == first:
                self.env.cr.execute("SELECT 1/0")   # a real error of PostgreSQL: the transaction is aborted until it is taken back to a savepoint
            return original(server, error)

        with self.pulling(connect=self.refused()), patch.object(self.registry["fetchmail.server"], "_record_refusal", record):
            self.pull_quietly(first, second)
        self.assertTransactionUsable()
        self.assertTrue(self.written(second)[0], "the refusal of the server after the one whose write failed in the database was not written")

    def test_a_database_error_while_a_folder_is_read_is_written_and_stops_the_pass(self):
        """An error of the database stops the pass: the server it hit is refused, the servers after it are not read and not refused, and the transaction is usable."""
        first, second = self.server("db_error_read_first"), self.server("db_error_read_second")
        read = []

        def retrieve(folder):
            if folder.server_id == first:
                self.env.cr.execute("SELECT 1/0")   # a real error of PostgreSQL in the middle of the reading
            read.append(folder.server_id.name)

        with self.pulling(retrieve=retrieve):
            self.pull_quietly(first, second)
        self.assertTransactionUsable()
        self.assertTrue(self.written(first)[0], "the error of the database while the folder was read is not written on the server")
        self.assertEqual(read, [], "the pass went on after an error of the database")
        self.assertEqual(self.written(second), (False, False), "a server the pass never reached was refused")

    def test_a_refused_folder_of_a_server_that_odoo_pulls_is_in_the_database_before_odoo_begins_the_inbox_and_the_clearing_of_odoo_does_not_take_it_away(self):
        server = self.server("folders_before_inbox", folders_only=False)
        at_entry = []

        def inbox_read(servers, batch_limit=50):
            at_entry.append(servers.error_date)
            servers.write({"error_date": False, "error_message": False})   # what Odoo does when the INBOX is read

        with self.pulling(connect=self.refused()), patch.object(CoreFetchmailServer, "_fetch_mail", inbox_read):
            self.pull_quietly(server)
        self.assertTrue(at_entry and at_entry[0], "the refusal of the folder was not in the database when Odoo began the INBOX: the folders are read after it")
        self.assertTrue(self.written(server)[0], "the clearing of Odoo took the refusal of the folder away")

    def test_the_clearing_of_odoo_goes_through_when_no_folder_of_the_server_was_refused(self):
        server = self.server(
            "clearing_goes_through",
            folders_only=False,
            error_date=fields.Datetime.now() - timedelta(days=1),
            error_message="a refusal of a past pass",
        )

        def inbox_read(servers, batch_limit=50):
            servers.write({"error_date": False, "error_message": False})

        with self.pulling(), patch.object(CoreFetchmailServer, "_fetch_mail", inbox_read):
            self.pull_quietly(server)
        self.assertEqual(self.written(server), (False, False), "the error of a past pass stayed though every folder was read and Odoo cleared it")

    def test_a_refused_folder_of_a_server_that_odoo_did_not_reach_in_its_time_keeps_its_error(self):
        server = self.server("odoo_out_of_time", folders_only=False)
        with self.pulling(connect=self.refused()), patch.object(CoreFetchmailServer, "_fetch_mail", lambda servers, batch_limit=50: None):
            self.pull_quietly(server)
        self.assertTrue(self.written(server)[0], "the refusal of the folder was lost when Odoo did not reach the server")

    # ---- what a person asks is not a pass

    def test_the_confirmation_of_a_folder_raises_to_the_person_and_writes_nothing(self):
        server = self.server("asked")
        server.folder_ids.write({"state": "draft"})
        with self.pulling(connect=self.refused()):
            with self.assertRaises(UserError):
                server.folder_ids.button_confirm_folder()
        self.assertEqual(self.written(server), (False, False))
