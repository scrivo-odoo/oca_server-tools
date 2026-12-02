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
    """What a pull does with the connection it is given: it closes it and logs out."""

    def close(self):
        pass

    def logout(self):
        pass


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

    # ---- what a person asks is not a pass

    def test_the_confirmation_of_a_folder_raises_to_the_person_and_writes_nothing(self):
        server = self.server("asked")
        server.folder_ids.write({"state": "draft"})
        with self.pulling(connect=self.refused()):
            with self.assertRaises(UserError):
                server.folder_ids.button_confirm_folder()
        self.assertEqual(self.written(server), (False, False))
