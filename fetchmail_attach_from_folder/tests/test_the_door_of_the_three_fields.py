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
from unittest.mock import patch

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


class TestDefaultsTakeTheSameDoor(TransactionCase):
    """A value of the three fields reaches the database by the door of `write` also when nobody gave it: the core completes the values of a record that is made with the defaults of the context
    (`default_<field>`), of `ir.default` and of the field, and what it completes goes into the INSERT as it is. The door stands where every value of a made record passes, the given ones and the
    completed ones: `_create`, which is handed the stored values and inserts them."""

    def values(self, name, **extra):
        return TestCreateAndWriteShareOneDoor.values(self, name, **extra)

    def inserted_columns(self, make):
        """The columns of every `INSERT INTO fetchmail_server` that `make()` sent, and the whole text of those statements with their parameters."""
        seen = []
        original = type(self.cr).execute

        def execute(cursor, query, params=None, *args, **kwargs):
            text = str(query)
            if "INSERT INTO" in text and '"fetchmail_server"' in text and "fetchmail_server_folder" not in text:
                seen.append((text, repr(params)))
            return original(cursor, query, params, *args, **kwargs)

        with patch.object(type(self.cr), "execute", execute):
            made = make()
        return made, seen

    def test_a_moment_of_reading_that_the_context_gives_as_a_default_is_not_kept(self):
        made = self.env["fetchmail.server"].with_context(default_read_date=MOMENT).create(self.values("default-context"))
        self.assertFalse(made.read_date, "a server that was made with `default_read_date` in the context is told read")

    def test_words_that_the_context_gives_as_a_default_never_hold_the_password_of_the_server(self):
        made = self.env["fetchmail.server"].with_context(default_error_message=f"refused for {SECRET}").create(self.values("default-words"))
        self.assertNotIn(SECRET, made.error_message or "", "the default of the words reached the database as it was given")
        self.assertIn("refused for", made.error_message or "", "the words of the default were lost: the door cleans them, it does not drop them")

    def test_a_default_of_ir_default_on_the_moment_of_reading_is_not_kept(self):
        self.env["ir.default"].set("fetchmail.server", "read_date", "2026-11-27 10:00:00")
        made = self.env["fetchmail.server"].create(self.values("default-of-the-user"))
        self.assertFalse(made.read_date, "a default of `ir.default` told a server read")

    def test_several_servers_made_by_one_call_each_get_the_rule_with_the_defaults_and_with_their_own_values(self):
        Server = self.env["fetchmail.server"].with_context(default_read_date=MOMENT, default_error_message=f"refused {SECRET}")
        made = Server.create(
            [
                self.values("many-first", read_date=MOMENT),
                self.values("many-second"),
                self.values("many-third", error_message="own words"),
            ]
        )
        self.assertEqual(made.mapped("name"), ["many-first", "many-second", "many-third"], "the servers do not come back in the order they were given")
        self.assertEqual(made.mapped("read_date"), [False, False, False])
        self.assertEqual(made[2].error_message, "own words", "the value that a server was given lost to the default")
        for server in made[:2]:
            self.assertNotIn(SECRET, server.error_message or "")

    def test_no_value_of_the_three_fields_is_sent_to_the_database_by_the_making_of_a_record(self):
        """The proof that nothing is seen before the door: the INSERT of the record carries none of the three columns, whether the value was given or came from a default, so there is nothing for anyone to read before the door decides."""
        Server = self.env["fetchmail.server"].with_context(default_read_date=MOMENT, default_error_message=f"refused {SECRET}")
        made, statements = self.inserted_columns(lambda: Server.create(self.values("proof", read_date=MOMENT, error_date=MOMENT)))
        self.assertTrue(statements, "the probe did not see the INSERT of the server")
        for text, params in statements:
            for name in FIELDS:
                self.assertNotIn(f'"{name}"', text, f"the INSERT of the server carries the column {name}")
            self.assertNotIn(f"refused {SECRET}", params + text, "the INSERT of the server carries the words of the default with the password in them")
        self.assertEqual(made.error_date, MOMENT, "an error that is given is kept as given")

    def test_a_server_made_with_no_default_and_a_pass_that_writes_do_what_they_did(self):
        """The pair of the good case: no default, nothing is added; and a pass still writes the moment of reading of a server that was made."""
        made = self.env["fetchmail.server"].create(self.values("plain"))
        self.assertEqual(self.held_by_the_server(made), {"error_date": False, "error_message": False, "read_date": False})
        made.with_context(**INSIDE_A_PASS).write({"read_date": MOMENT})
        self.assertEqual(made.read_date, MOMENT)

    def held_by_the_server(self, server):
        return {name: server[name] for name in FIELDS}
