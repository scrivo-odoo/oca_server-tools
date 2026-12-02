# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A server takes `error_date`, `error_message` and `read_date` through one door, whether the record is made or changed.

What the tests expect comes from these sentences, not from the code under test:

- "Last read" says that a pass read every confirmed folder of the server to its end and
  accepted it, so a value of it that comes with the making of a server, outside a pass,
  is not kept: a server that was never read is never told read, whichever way the value
  arrives (`create` or `write`);
- a pass puts `fetchmail_held_servers` in the context; inside it the moment of reading
  is written for a server that is not held, and a server that is held keeps none;
- whatever `create` is given for the three fields, the made server holds what the same
  values would have left on a server that was made without them and then written: the
  words of an error never hold a secret, the moment of reading follows the pass, and
  an error that is given is kept as given (a refusal may be written at any time).
"""

from datetime import datetime

from odoo import Command
from odoo.tests.common import TransactionCase

SECRET = "a-password-of-the-mailbox-that-must-not-leave"
MOMENT = datetime(2026, 11, 27, 10, 0, 0)
FIELDS = ("error_date", "error_message", "read_date")
INSIDE_A_PASS = {"fetchmail_held_servers": frozenset()}


class TestCreateAndWriteShareOneDoor(TransactionCase):
    def values(self, name, folders_only=True, **extra):
        model = self.env.ref("base.model_res_partner")
        return {
            "name": name,
            "server": "imap.example.test",
            "port": 993,
            "is_ssl": True,
            "server_type": "imap",
            "user": f"{name}@example.test",
            "password": SECRET,
            "folders_only": folders_only,
            "folder_ids": [
                Command.create(
                    {
                        "path": "INBOX",
                        "model_id": model.id,
                        "model_field": "email",
                        "match_algorithm": "email_exact",
                        "mail_field": "from",
                        "seen": "none",
                        "flag_nonmatching": False,
                    }
                )
            ],
            **extra,
        }

    def held_by(self, server):
        return {name: server[name] for name in FIELDS}

    def test_a_moment_of_reading_given_at_the_making_of_a_server_outside_a_pass_is_not_kept(self):
        for folders_only in (True, False):
            with self.subTest(folders_only=folders_only):
                server = self.env["fetchmail.server"].create(
                    self.values(f"made-{folders_only}", folders_only, read_date=MOMENT)
                )
                self.assertFalse(
                    server.read_date,
                    "a server that was made with a moment of reading, with no pass, is told read",
                )

    def test_a_moment_of_reading_given_to_a_server_outside_a_pass_is_not_kept_either_way(self):
        """The pair on the side of `write`: the door that already held, held for a server that was made first and written after."""
        server = self.env["fetchmail.server"].create(self.values("written"))
        server.write({"read_date": MOMENT})
        self.assertFalse(server.read_date)

    def test_a_pass_still_writes_the_moment_of_reading_and_a_held_server_keeps_none(self):
        """The pair of the good case: inside a pass the moment is written, for a server that is not held; a server that is held keeps none."""
        server = self.env["fetchmail.server"].create(self.values("passing"))
        server.with_context(**INSIDE_A_PASS).write({"read_date": MOMENT})
        self.assertEqual(server.read_date, MOMENT, "a pass could not write the moment it read a server")
        other = self.env["fetchmail.server"].create(self.values("held"))
        other.with_context(fetchmail_held_servers=frozenset({other.id})).write({"read_date": MOMENT})
        self.assertFalse(other.read_date, "a server whose folders were not read to their end was told read")

    def test_what_a_server_holds_of_the_three_fields_is_the_same_whether_it_was_given_at_the_making_or_written_after(self):
        cases = {
            "a moment of reading": {"read_date": MOMENT},
            "a first moment of an error": {"error_date": MOMENT},
            "words with the password in them": {"error_message": f"login refused for {SECRET}"},
            "an error with its words": {"error_date": MOMENT, "error_message": "login refused"},
            "all three": {"error_date": MOMENT, "error_message": f"refused {SECRET}", "read_date": MOMENT},
        }
        for label, given in cases.items():
            for where, context in (("outside a pass", {}), ("inside a pass", INSIDE_A_PASS)):
                with self.subTest(case=label, where=where):
                    Server = self.env["fetchmail.server"].with_context(**context)
                    made_with = Server.create(self.values(f"with {label} {where}", **given))
                    made_then_written = Server.create(self.values(f"then {label} {where}"))
                    made_then_written.write(given)
                    self.assertEqual(
                        self.held_by(made_with),
                        self.held_by(made_then_written),
                        f"{label}, {where}: the making of a server and the writing of it do not leave the same",
                    )
                    self.assertNotIn(SECRET, made_with.error_message or "", f"{label}, {where}: the words of the server hold its password")
