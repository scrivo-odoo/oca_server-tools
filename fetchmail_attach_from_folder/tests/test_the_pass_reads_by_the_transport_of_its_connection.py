# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
"""A pass reads a folder through the transport of its connection, and its cursor is a position, not the number of a mail (plan 83, stage 83.2, step 1: the probes are red before the seam).

A mailbox that is not IMAP (a mail API) has no number that grows with every mail: a mail has a key that is
text, and the folder has a position that grows with every change of the folder, a change that may bring
several mails at once. The connection of such a mailbox is an object that answers what the pass asks, and
nothing else:

- `open(path, readonly)`: opens the folder, raises `UserError` when it cannot;
- `validity()`: the text that says whose positions these are, or False;
- `letters_after(position)`: the mails after the position, in order, as `(key, position)` pairs (a position
  of a pair is the one of the change that brought the mail; mails of one change share it); `position` is
  False for a folder read from its start;
- `raw(key)`: the bytes of the mail;
- `close()`, `logout()`.

What the probes expect comes from these sentences, not from the code under test:

- a pass over a folder whose mails have keys that are not numbers takes every mail once, and the folder
  remembers the position of the last mail and the validity; the next pass asks after that position and
  takes nothing when there is nothing;
- the position never goes past a change with a mail that was not taken: of a change with two mails, the
  second raised, so the position stays before the change, and the pass after it reads the change again;
- a mailbox that cannot list the mails refuses the folder and leaves the position where it was;
- the validity of a folder is what the connection says once it opened the folder, and none when it says none;
- a list of mails by IMAP criteria (what the wizard Attach Mail Manually asks) is refused in words for such a folder, and the connection is not asked;
- the pass asks the connection for nothing outside the five calls above: the double raises on any other.

The mails of a pass are routed by `message_process`, which is replaced here by a counter (as in
`test_one_pass_one_transaction`); the connection, the pass and the folder are the real ones.
"""

from contextlib import ExitStack
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tools import mute_logger

from .test_one_pass_one_transaction import LOGGERS, PAYER, PassCase

FOLDER = "Label_Invoices"


class Changes:
    """A mailbox that is read by changes: the changes in order, each with its position and its mails (key, raw)."""

    def __init__(self, changes, validity="label-1"):
        self.changes = changes
        self.validity = validity
        self.asked_after = []
        self.cannot_list = None
        self.calls = []

    def transport(self):
        return Transport(self)

    def raw(self, key):
        return self.transport().raw(key)


class Transport:
    """The connection of a mailbox that is read by changes. Anything it is asked beyond the five calls is a pass that writes or that speaks IMAP, and the double refuses."""

    def __init__(self, box):
        self._box = box

    def open(self, path, readonly=True):
        self._box.calls.append(("open", path, readonly))
        if path != FOLDER:
            raise UserError(f"no folder {path}")

    def validity(self):
        return self._box.validity

    def letters_after(self, position):
        self._box.asked_after.append(position)
        if self._box.cannot_list:
            raise self._box.cannot_list
        after = int(position) if position else 0
        return [(key, str(at)) for at, letters in self._box.changes for key, _raw in letters if at > after]

    def raw(self, key):
        for _at, letters in self._box.changes:
            for each, raw in letters:
                if each == key:
                    return raw
        raise AssertionError(f"the double has no mail {key}")

    def close(self):
        self._box.calls.append(("close",))

    def logout(self):
        self._box.calls.append(("logout",))

    def __getattr__(self, name):
        raise AssertionError(f"a pass asked a connection by changes for `{name}`: only open, validity, letters_after, raw, close and logout are in the seam")


class TestAPassReadsByTheTransportOfItsConnection(PassCase):
    def mailbox_by_changes(self, *changes, **values):
        """A confirmed server and a folder that remembers its position, over a mailbox of `changes`: (position, [(key, token)])."""
        self.partner()
        named = [(at, [(key, self.letter(PAYER, token)) for key, token in letters]) for at, letters in changes]
        box = Changes(named, **values)
        server = self.server("by-changes", [(FOLDER, {"fetch_new_uids_only": True, "match_algorithm": "odoo_standard"})])
        self.commit()
        return box, server, server.folder_ids

    def reading(self, box, failing=()):
        """The pass reads `box`; the mails whose bytes are in `failing` raise when they are routed. Returns the stack and the list of mails routed."""
        routed = []

        def message_process(thread, model, message, **kwargs):
            routed.append(message)
            if message in failing:
                raise UserError("the mail cannot be processed")
            return 1

        stack = ExitStack()
        stack.enter_context(patch.object(self.registry["fetchmail.server"], "_connect__", lambda server, allow_archived=False: box.transport()))
        stack.enter_context(patch.object(self.registry["mail.thread"], "message_process", message_process))
        stack.enter_context(patch.object(self.registry["ir.cron"], "_commit_progress", lambda cron, *a, **k: 3600.0))
        stack.enter_context(patch.object(self.registry["ir.cron"], "_rollback_progress", lambda cron: None))
        for name in LOGGERS:
            stack.enter_context(mute_logger(name))
        return stack, routed

    def pull(self, server, box, failing=()):
        stack, routed = self.reading(box, failing)
        with stack:
            self.servers(server).folder_ids.fetch_mail()
        server.folder_ids.invalidate_recordset()
        return routed

    def test_mails_with_keys_that_are_not_numbers_are_taken_once_and_the_position_is_remembered(self):
        box, server, folder = self.mailbox_by_changes((3, [("18f3a0c1", "a")]), (5, [("18f3b1d2", "b")]))
        routed = self.pull(server, box)
        self.assertEqual(routed, [box.raw("18f3a0c1"), box.raw("18f3b1d2")], "the two mails were not both taken, in order")
        self.assertEqual((folder.last_uid, folder.uid_validity), ("5", "label-1"))
        self.assertEqual(self.pull(server, box), [], "a pass with nothing after the position took a mail")
        self.assertEqual(box.asked_after[-1], "5", "the pass did not ask after the position it remembers")

    def test_the_position_stays_before_a_change_whose_second_mail_raised(self):
        box, server, folder = self.mailbox_by_changes((3, [("aa01", "a")]), (7, [("bb02", "b"), ("cc03", "c")]), (9, [("dd04", "d")]))
        self.pull(server, box, failing=(box.raw("cc03"),))
        self.assertEqual(folder.last_uid, "3", "the position went past a change with a mail that was not taken")
        self.pull(server, box)
        self.assertEqual(folder.last_uid, "9", "the pass after it did not read the change again and reach the end")

    def test_a_mailbox_that_cannot_list_refuses_the_folder_and_keeps_the_position(self):
        box, server, folder = self.mailbox_by_changes((3, [("aa01", "a")]))
        self.pull(server, box)
        self.assertEqual(folder.last_uid, "3")
        box.cannot_list = UserError("the service does not answer")
        box.changes.append((6, [("bb02", self.letter(PAYER, "b"))]))
        routed = self.pull(server, box)
        self.assertEqual(routed, [])
        self.assertEqual(folder.last_uid, "3", "a pass that could not list moved the position")
        server.invalidate_recordset()
        self.assertTrue(server.error_message, "the refusal is not written on the server")

    def test_the_validity_of_a_folder_read_by_changes_is_the_one_its_connection_gives_after_it_opened_the_folder(self):
        box, server, folder = self.mailbox_by_changes((3, [("aa01", "a")]))
        connection = box.transport()
        self.assertEqual(folder._uid_validity(connection), "label-1")
        self.assertEqual(box.calls, [("open", FOLDER, True)], "the folder was not opened read only before its validity was asked")
        box.validity = None
        self.assertFalse(folder._uid_validity(box.transport()), "a connection that gives no validity gave one")

    def test_a_list_of_mails_by_imap_criteria_is_refused_in_words_for_a_folder_read_by_changes(self):
        box, server, folder = self.mailbox_by_changes((3, [("aa01", "a")]))
        with self.assertRaises(UserError):
            folder.get_message_uids(box.transport(), "ALL")
        self.assertEqual(box.calls, [], "the connection was asked for something before the refusal")

