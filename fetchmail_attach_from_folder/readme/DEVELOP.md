A matching algorithm of your own is added in a module that depends on this one,
without a change to it. Add a value to `match_algorithm` and answer it in
`_get_algorithm`, with an object that has `search_matches(folder, message_dict)`
and returns the records the mail belongs to:

.. code-block:: python

    class FetchmailServerFolder(models.Model):
        _inherit = "fetchmail.server.folder"

        match_algorithm = fields.Selection(
            selection_add=[("my_rule", "My rule")],
            ondelete={"my_rule": "cascade"},
        )

        def _get_algorithm(self):
            self.ensure_one()
            if self.match_algorithm == "my_rule":
                return MyRule()
            return super()._get_algorithm()

`fetch_msg(self, connection, message_uid, mark_seen=None)` takes a third
argument: whether the fetch itself marks the mail as seen (`None` follows the
folder's `Mark email as seen`). A scheduled pull calls it with `mark_seen=False`.
An override written for the older `fetch_msg(self, connection, message_uid)`
raises `TypeError` at every pull: add the argument and pass it on to `super()`.

A mailbox that is not IMAP (a mail API) is read through a connection of its own:
`server._connect__()` returns an object whose class has a `letters_after` method
and that answers these calls, and nothing else:

- `open(path, readonly)` opens the folder and raises `UserError` when it cannot;
- `validity()` is the text that says whose positions these are, or `False`;
- `letters_after(position)` lists the mails after the position, in order, as
  `(key, position)` pairs: the key is text, the position is the one of the change
  that brought the mail (mails of one change share it), and `False` reads the
  folder from its start;
- `raw(key)` is the bytes of the mail;
- `close()` and `logout()`.

The folder keeps the position in `last_uid` and the validity in `uid_validity`, as it
keeps the UID of an IMAP folder. The position goes to a change only when every mail of
it, and of every change before it, was taken, so a mail that failed is read again by the
next pass. Such a connection only reads: a folder that marks the mail as seen, flags it,
deletes it or archives it is refused before anything is read, and
`update_msg` and `_archive_msg` do nothing for it. The IMAP path does not change.

The tests of this module read a real IMAP server: see `tests/common.py` for
where they look for it. Without one they are skipped.
