# Copyright - 2013-2026 Therp BV <https://therp.nl>.
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
import ast
import email
import email.contentmanager
import email.policy
import logging
import os
from collections import namedtuple
from xmlrpc import client as xmlrpclib

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.mail import decode_message_header, email_split_and_format

from .. import match_algorithm

_logger = logging.getLogger(__name__)

DATABASE_WORDS = (
    "The books could not take what was read from this server (a database error); "
    "the pass was stopped and will start again."
)
MAILS_NOT_TAKEN_WORDS = (
    "%d message(s) of the folder failed, so the folder was not read to its end."
)


# Seconds the job of the cron must have left for the pass to start a folder or a mail. The pass is fixed after every mail, so a kill costs the mail it was on; this keeps it from starting what it
# cannot finish. One call to the mailbox that is already going can still take MAIL_TIMEOUT (60 s) of the core: that is the mail a kill takes back, no more.
STOP_BEFORE = 10.0

# (class of the exception, function that raised it) in the file `email/contentmanager.py`: the two places where the email package gives up on the bytes of a part, because there is no
# handler for its type (`get_content`) or no codec for its charset (`get_text_content`). The mail that raised one of them is passed by the cursor, see `_raised_by_the_bytes`.
UNREADABLE_MAIL = frozenset({(KeyError, "get_content"), (LookupError, "get_text_content")})

Pass = namedtuple("Pass", ["held", "skipped", "unfinished"], defaults=[frozenset()])
Pass.__doc__ = """What a pass says to its caller. `held`: ids of the servers whose folders were not all read to their end and accepted, or never reached, so that nothing may take their error away. `skipped`: ids of the servers the walk never tried (an error of the database, or no time left). `unfinished`: ids of the servers whose folders were reached and read well but left before their end because the job had no time left."""


class MailsNotTaken(int):
    """The number of mails of a folder that raised, as before; `unfinished` says the folder was left before its end because the job had no time left."""

    unfinished = False


class FetchmailServerFolder(models.Model):
    """Define folders (IMAP mailboxes) from which to fetch mail."""

    _name = "fetchmail.server.folder"
    _description = __doc__
    _rec_name = "path"
    _order = "sequence"

    server_id = fields.Many2one("fetchmail.server")
    sequence = fields.Integer()
    state = fields.Selection(
        [("draft", "Not Confirmed"), ("done", "Confirmed")],
        string="Status",
        readonly=True,
        required=True,
        copy=False,
        default="draft",
    )
    path = fields.Char(
        required=True,
        string="Fetch from Folder",
        help="Specify the IMAP folder path to retrieve emails from. "
        "Typically, this would be something like 'INBOX.myfolder'.",
    )
    archive_path = fields.Char(
        string="Archive Folder",
        help="Specify the folder where successfully retrieved emails will be moved "
        "after processing. If left empty, emails will remain in the original folder.",
    )
    model_id = fields.Many2one(
        comodel_name="ir.model",
        required=True,
        ondelete="cascade",
        string="Target Model",
        help="The model to attach emails to",
    )
    model_field = fields.Char(
        help="Specify the field in the model that will be used for email matching.\n"
        "Examples:\n"
        "- 'email' if your model is res.partner\n"
        "- 'partner_id.email' if matching sale orders.",
    )
    model_order = fields.Char(
        help="Specify the field(s) to order by when matching emails. "
        "This is mostly useful in conjunction with 'Use 1st Match'.",
    )
    match_algorithm = fields.Selection(
        selection=[
            ("odoo_standard", "Odoo Standard"),
            ("email_domain", "Domain of Email Address"),
            ("email_exact", "Exact Email Address"),
        ],
        required=True,
        string="Matching Algorithm",
        help="Select the algorithm used to determine which object an email matches.",
    )
    custom_values = fields.Text(
        help='Values for the record that "Odoo Standard" makes from a mail, as a '
        "Python dictionary of field names and values, for example "
        "{'move_type': 'in_invoice'}. Left empty, the model's own defaults apply.",
    )
    mail_field = fields.Char(
        string="Email Field",
        help="Specify the field in the email used for matching. "
        "Typically, this is 'to', 'from' or 'reply_to'.",
    )
    delete_matching = fields.Boolean(
        string="Delete Matched Emails",
        help="Enable this option to delete emails after they are successfully "
        "processed and matched.",
    )
    flag_nonmatching = fields.Boolean(
        string="Flag Non-Matching Emails",
        default=True,
        help="Enable this option to mark emails as important if they do not match "
        "any object in Odoo.",
    )
    match_first = fields.Boolean(
        string="Use First Match",
        help="If there are multiple matches, use the first one. "
        "If disabled, multiple matches will be considered as no match.",
    )
    domain = fields.Char(
        string="Matching Domain",
        help="Define a search filter to narrow down objects for email matching.",
    )
    msg_state = fields.Selection(
        selection=[("sent", "Sent"), ("received", "Received")],
        string="Message state",
        default="received",
        help="The state messages fetched from this folder should be assigned in Odoo",
    )
    active = fields.Boolean(default=True)
    action_id = fields.Many2one(
        comodel_name="ir.actions.server",
        string="Server Action",
        help="Specify an optional custom server action to trigger for each incoming"
        " email. The action will run on the record that was created or updated by"
        " this email.",
    )
    fetch_unseen_only = fields.Boolean(
        help="By default, all undeleted emails are retrieved. "
        "Enable this option to fetch only unread emails.",
    )
    fetch_last_day_only = fields.Boolean(
        string="Fetch Last 24 Hours Only",
        help="By default, all emails in the folder are searched. Enable this "
        "option to only fetch emails received in the last 24 hours. This helps "
        "avoid reprocessing emails if they are not deleted after processing.",
    )
    fetch_new_uids_only = fields.Boolean(
        string="Fetch New Mail Only",
        help="By default every pull reads the whole folder again, and the mail it "
        "already took is dropped after it was downloaded. Enable this option to "
        "remember where the unbroken run of mail taken by the pulls ends and ask "
        "the server only for what came after it. A mail that fails stops that run "
        "before it, and is read again by the next pull. Meant for a folder that "
        "does not mark, flag, delete or archive the mail (where nothing else tells "
        "a pull what is new).",
    )
    last_uid = fields.Char(
        string="Last UID",
        readonly=True,
        copy=False,
        help="The UID where the unbroken run of mail taken by the pulls ends: "
        "every mail up to it was taken, and the next pull asks for the ones after "
        "it. It stays before a mail that failed. Used with 'Fetch New Mail Only'. "
        "A text, because a UID is 32 bits unsigned.",
    )
    uid_validity = fields.Char(
        string="UIDVALIDITY",
        readonly=True,
        copy=False,
        help="The UIDVALIDITY of the folder when the last UID was taken. A text, "
        "because the server's number is 32 bits unsigned. When the server answers "
        "another value, or none, its UIDs mean other mail: the folder is not read "
        "and goes back to draft.",
    )
    uid_validity_stopped_at = fields.Datetime(
        string="Stopped at",
        readonly=True,
        copy=False,
        help="When the folder was stopped because the server answered another "
        "UIDVALIDITY than the one it remembers. Whoever sets the position of the "
        "folder again can start it from the mail that came after this moment.",
    )
    seen = fields.Selection(
        selection=[
            ("on_fetch", "Immediately on Fetch"),
            ("all", "After Processing"),
            ("matching", "When matching"),
            ("none", "Never"),
        ],
        string="Mark email as seen",
        required=True,
        default="on_fetch",
    )

    @api.constrains("custom_values")
    def _check_custom_values(self):
        for this in self:
            this._get_custom_values()

    def _get_custom_values(self):
        """The dictionary that `custom_values` holds, or None when it is empty.

        Only a literal is read (`ast.literal_eval`), never run.
        """
        self.ensure_one()
        if not (self.custom_values or "").strip():
            return None
        try:
            values = ast.literal_eval(self.custom_values.strip())
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            values = None
        if not isinstance(values, dict) or not all(
            isinstance(key, str) for key in values
        ):
            raise ValidationError(
                _(
                    "Custom Values of folder %(folder)s must be a Python dictionary "
                    "of field names and values, for example "
                    "{'move_type': 'in_invoice'}.",
                    folder=self.path,
                )
            )
        return values

    def button_confirm_folder(self):
        self.write({"state": "draft"})
        for this in self:
            if not this.active:
                continue
            connection = this.server_id._connect__()
            if this._select_folder(connection)[0] != "OK":
                raise ValidationError(_("Invalid folder %s!") % this.path)
            connection.close()
            this.write({"state": "done"})

    def _writes_to_mailbox(self):
        """Whether pulling this folder changes the mailbox: marks, flags, deletes, archives."""
        self.ensure_one()
        return bool(
            self.seen != "none"
            or self.flag_nonmatching
            or self.delete_matching
            or self.archive_path
        )

    def _select_folder(self, connection):
        """Open the folder, read-only when pulling it changes nothing.

        A folder opened for writing is closed with CLOSE, which deletes the mail its
        owner marked as deleted. A folder opened read-only has nothing to delete, and
        the server will not change a flag in it either.
        """
        self.ensure_one()
        if self._reads_by_changes(connection):
            connection.open(self.path, readonly=True)
            return "OK", []
        return connection.select(self.path, readonly=not self._writes_to_mailbox())

    @staticmethod
    def _reads_by_changes(connection):
        """Whether the connection is of a mailbox that is read by changes (a mail API), not an IMAP one: its class has `letters_after`. See `_retrieve_by_changes`.

        The class is asked, not the object: a double that answers every name (`MagicMock`) is an IMAP connection here.
        """
        return callable(getattr(type(connection), "letters_after", None))

    def button_attach_mail_manually(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "fetchmail.attach.mail.manually",
            "target": "new",
            "context": dict(self.env.context, folder_id=self.id),
            "view_type": "form",
            "view_mode": "form",
        }

    def set_draft(self):
        self.write({"state": "draft"})
        return True

    def fetch_mail(self):
        """Retrieve all mails for IMAP folders.

        See `_pull`, which says what comes of a folder that is refused.
        """
        self._pull()

    def _pull(self):
        """Retrieve all mails for IMAP folders in one pass, in one transaction; returns what the caller needs to know (`Pass`).

        We will use a separate connection for each folder.

        A folder that cannot be reached or read does not stop the others, and the
        pass does not raise. The refusal is written on the server, where a person
        looks for it (`_record_refusal`), and taken away again when every folder of
        a server that is read by its folders only has been read (`_clear_refusal`),
        which is also the moment the server counts as read (`_mark_read`). What goes
        wrong while a connection is closed is a refusal of that folder like any
        other and cannot lose one that was caught before it: the refusals are
        written when the walk ends, whatever ended it (`_settle`).

        There are two ways a pass runs.

        A caller that owns its transaction (the button of a folder, a test) gets the pass in
        one point of its transaction (`cr.savepoint()`) and fixes nothing: the caller does.
        An error of the database stops the pass: PostgreSQL aborts the transaction, and
        every later query of the pass would fail. The pass goes back to the point, which
        takes back what the pass wrote and nothing the caller wrote before it; the refusals
        are written and the transaction is fixed, so that the refusal outlives whatever the
        caller does next. The servers after the one that failed were not reached and are not
        refused: their mailbox did not answer wrongly.

        In the job of the cron (`ir_cron_progress_id` in the context) the transaction is the
        job's own, and the pass fixes it after every mail (`_progress`), as the core of Odoo
        does for the mails of a plain server, with the cursor of the folder, so a pass that
        is killed or that runs out of time loses the mail it was on and no more. An error of
        the database takes back the mail it happened on and stops the pass. The folders that
        have a cursor are read first: a folder without one reads from its start at every pass
        and must not take the time of the others. When the job has no time left the pass stops
        between two mails, or before the next folder: a folder left before its end is neither
        refused nor read to its end (`unfinished`), a folder not started is not reached.
        """
        cr = self.env.cr
        cron = self._in_the_job()
        folders = self.filtered(lambda folder: folder.active and folder.state == "done")
        folders = folders.sorted(key=lambda folder: not folder.fetch_new_uids_only)
        # What a refusal needs is taken before any work, while the transaction is whole:
        # after an error of the database nothing is read from the books until it is taken back.
        plan = [
            (f.id, f.server_id.id, f.server_id.server_type, f.server_id.name) for f in folders
        ]
        confirmed = {
            server.id: set(server.folder_ids.filtered(lambda f: f.active and f.state == "done").ids)
            for server in folders.server_id
        }
        refused = {}  # server id -> the first error of this pass
        read = set()  # ids of the folders read to their end and accepted
        left = set()  # ids of the folders read well and left before their end: the job had no time
        started = set()  # ids of the servers a folder of which was tried
        stopped = False
        last_server = None
        savepoint = None if cron else cr.savepoint()
        try:
            for folder_id, server_id, server_type, server_name in plan:
                if self._progress(0) < STOP_BEFORE:
                    break
                folder = self.browse(folder_id)
                started.add(server_id)
                last_server = server_id
                connection = None
                out_of_time = False
                try:
                    # New connection per folder
                    connection = folder.server_id._connect__()
                    folder.check_imap_archive_folder(connection)
                    failed_mails = folder.retrieve_imap_folder(connection)
                    connection.close()
                except psycopg2.Error:
                    self._log_refused(server_type, server_name)
                    refused.setdefault(server_id, UserError(DATABASE_WORDS))
                    stopped = True
                    break
                except Exception as error:
                    self._log_refused(server_type, server_name)
                    refused.setdefault(server_id, error)
                else:
                    out_of_time = bool(getattr(failed_mails, "unfinished", False))
                    if failed_mails:
                        refused.setdefault(server_id, UserError(MAILS_NOT_TAKEN_WORDS % failed_mails))
                    elif out_of_time:
                        left.add(folder_id)
                    else:
                        read.add(folder_id)
                finally:
                    closed = self._close_connection(connection, server_type, server_name)
                    if closed:
                        refused.setdefault(server_id, closed)
                        read.discard(folder_id)
                        left.discard(folder_id)
                if out_of_time:
                    break
        finally:
            if cron and stopped:
                cr.rollback()  # what was fixed stays; the mail the error happened on goes
            stopped = self._close_point(savepoint, stopped, refused, last_server)
            if stopped:
                held = set(confirmed)
                unfinished = set()
            else:
                held = set(refused) | {sid for sid, ids in confirmed.items() if ids - read - left}
                unfinished = {sid for sid, ids in confirmed.items() if sid not in held and ids & left}
            skipped = set(confirmed) - started
            self._settle(refused, confirmed, held, stopped, unfinished)
            if stopped:
                # the refusals outlive whatever the caller does next
                cr.commit()
        return Pass(frozenset(held), frozenset(skipped), frozenset(unfinished))

    def _progress(self, processed=1):
        """Seconds the job of the cron has left once what the pass did is fixed.

        In the job the transaction is fixed (`ir.cron._commit_progress`, which the core of Odoo calls after every mail of a plain server too) and the answer is what the job has left. Anywhere
        else nothing is fixed and there is no limit: the caller owns its transaction, and what it wrote before the pass is not the pass's to fix.
        """
        if not self._in_the_job():
            return float("inf")
        return self.env["ir.cron"]._commit_progress(processed)

    def _in_the_job(self):
        """Whether the pass runs in the job of the cron, which owns its transaction (the cron puts `ir_cron_progress_id` in the context), and not in the transaction of a caller."""
        return bool(self.env.context.get("ir_cron_progress_id"))

    @staticmethod
    def _close_point(savepoint, stopped, refused, last_server):
        """Let the point of the pass go; when the pass has to be taken back, take it back. Returns whether it was.

        A point whose transaction was aborted by an error of the database that
        something on the way caught cannot be released: it is taken back, as an
        error of the database that stopped the pass, for the server last tried.
        In the job of the cron there is no point (the pass fixes as it goes): an error of the
        database takes back what was not fixed, the mail it happened on.
        """
        if savepoint is None:
            return stopped
        if stopped:
            savepoint.close(rollback=True)
            return True
        try:
            savepoint.close(rollback=False)
        except psycopg2.Error:
            savepoint.close(rollback=True)
            if last_server is not None:
                refused.setdefault(last_server, UserError(DATABASE_WORDS))
            return True
        return False

    @staticmethod
    def _log_refused(server_type, server_name):
        _logger.error(
            "General failure when trying to connect to %(server_type)s server %(server)s.",
            {"server_type": server_type, "server": server_name},
            exc_info=True,
        )

    @staticmethod
    def _close_connection(connection, server_type, server_name):
        """Log out of a connection; the error it raised, or None. It never raises: a connection that broke is not logged out cleanly either."""
        if not connection:
            return None
        try:
            connection.logout()
        except Exception as error:
            _logger.error(
                "Failed to close the connection to %(server_type)s server %(server)s.",
                {"server_type": server_type, "server": server_name},
                exc_info=True,
            )
            return error
        return None

    def _settle(self, refused, confirmed, held, stopped, unfinished=()):
        """Write what the pass found on the servers: the refusals, and, for a server none of whose folders is held, the end of its error and either the moment it was read or, when a folder was left before its end for want of time, the moment of that (`unfinished`). A server whose write fails, in Python or in the database, does not stop the writes of the others."""
        servers = self.env["fetchmail.server"]
        for server_id, error in refused.items():
            server = servers.browse(server_id)
            try:
                with server.env.cr.savepoint():
                    server._record_refusal(error)
            except Exception:
                _logger.exception("Failed to write the refusal of server %s.", server_id)
        if stopped:
            return
        passing = servers.with_context(fetchmail_held_servers=frozenset(held))
        for server_id in confirmed:
            if server_id in held:
                continue
            server = passing.browse(server_id)
            try:
                with server.env.cr.savepoint():
                    server._clear_refusal()
                    if server_id in unfinished:
                        server._mark_unfinished()
                    else:
                        server._mark_read()
            except Exception:
                _logger.exception(
                    "Failed to take the error away from server %s.", server_id
                )

    def check_imap_archive_folder(self, connection):
        """If archive folder specified, check existance and create when needed."""
        self.ensure_one()
        server = self.server_id
        if not self.archive_path or self._reads_by_changes(connection):
            return
        if connection.select(self.archive_path)[0] != "OK":
            connection.create(self.archive_path)
            if connection.select(self.archive_path)[0] != "OK":
                raise UserError(
                    _("Could not create archive folder %(folder)s on server %(server)s")
                    % {"folder": self.archive_path, "server": server.name}
                )

    def get_criteria(self):
        criteria = "UNSEEN UNDELETED" if self.fetch_unseen_only else "UNDELETED"
        if self.fetch_last_day_only:
            yesterday = fields.Date.subtract(
                fields.Date.context_today(self), days=1
            ).strftime("%d-%b-%Y")
            criteria = f"SINCE {yesterday} {criteria}"
        return criteria

    def _uid_validity(self, connection):
        """The UIDVALIDITY of the folder as text, or False when none is given.

        It comes with the answer to SELECT (imaplib keeps it among the mandated
        responses). Text, because the number is 32 bits unsigned.
        """
        self.ensure_one()
        if self._select_folder(connection)[0] != "OK":
            raise UserError(
                _("Could not open folder %(folder)s on server %(server)s")
                % {"folder": self.path, "server": self.server_id.name}
            )
        if self._reads_by_changes(connection):
            return connection.validity() or False
        _typ, data = connection.response("UIDVALIDITY")
        return data[0].decode() if data and data[0] else False

    def _remember_uids(self, uid_validity, was_new, done_uids):
        """Keep the end of the unbroken run of mail this pull took, and UIDVALIDITY.

        `done_uids` are the UIDs, in order, up to the first mail that failed: the
        cursor never moves past a mail that was not taken, so the next pull reads it
        again (the mail after it that was taken is read again too and is not attached
        twice, `_check_message_already_present`).
        """
        self.ensure_one()
        if not uid_validity:
            return
        highest = max(
            [int(uid) for uid in done_uids] + [int(self.last_uid) if was_new else 0]
        )
        if (str(highest), uid_validity) != (self.last_uid, self.uid_validity):
            self.write({"last_uid": str(highest), "uid_validity": uid_validity})

    def _stop_for_changed_uid_validity(self, uid_validity):
        """Put the folder back to draft and refuse to read it.

        The UIDs the folder remembers belong to the UIDVALIDITY it remembers. When the
        server answers another value, or none, they mean other mail now, and reading
        the folder as usual would take every mail in it for new.
        """
        self.ensure_one()
        remembered = self.uid_validity
        self.write({"state": "draft", "uid_validity_stopped_at": fields.Datetime.now()})
        raise UserError(
            _(
                "The UIDVALIDITY of folder %(folder)s on server %(server)s is "
                "%(now)s, it was %(was)s when the last UID was taken: the UIDs "
                "this folder remembers mean other mail now, so the folder is not "
                "read and is back in draft. Its remembered position (Last UID and "
                "UIDVALIDITY) has to be set again before it is confirmed."
            )
            % {
                "folder": self.path,
                "server": self.server_id.name,
                "now": uid_validity or _("not given"),
                "was": remembered,
            }
        )

    def retrieve_imap_folder(self, connection):
        """Retrieve all mails for one IMAP folder.

        With "Fetch New Mail Only" the folder asks the server for the UIDs after the
        last one it looked at, while the UIDVALIDITY of the folder is the one it
        remembers. When it remembers one and the server answers another value, or
        none, the folder is not read (`_stop_for_changed_uid_validity`); with none
        remembered the folder is read as usual, for the first time.

        Returns the number of mails that raised: the folder was not read to its
        end when it is not zero, or when `unfinished` of the answer is true (the job of the
        cron had no time left: the folder is left between two mails). A mail that matches nothing, or that the books hold
        already, is an ordinary outcome and does not count. Nor does a mail that cannot be parsed: it is written down
        (`_keep_unparsed_mail`) and the cursor goes past it (`_pass_over_unparsed_mail`). An error of the
        database in the point of a mail is not caught: it stops the pass.
        """
        self.ensure_one()
        if self._reads_by_changes(connection):
            return self._retrieve_by_changes(connection)
        criteria = self.get_criteria()
        uid_validity = was_new = False
        if self.fetch_new_uids_only:
            uid_validity = self._uid_validity(connection)
            if self.uid_validity and uid_validity != self.uid_validity:
                self._stop_for_changed_uid_validity(uid_validity)
            was_new = bool(
                uid_validity and uid_validity == self.uid_validity and self.last_uid
            )
            if was_new:
                criteria = f"UID {int(self.last_uid) + 1}:* {criteria}"
        message_uids = self.get_message_uids(connection, criteria)
        uids = message_uids[0].split()
        if self.fetch_new_uids_only:
            uids = sorted(uids, key=int)
        if was_new:
            # the server answers "n:*" with the last mail when nothing is newer than n
            uids = [uid for uid in uids if int(uid) > int(self.last_uid)]
        done_uids = []  # the unbroken run of mail taken, up to the first that failed
        failed = False
        failed_mails = 0
        out_of_time = False
        for position, message_uid in enumerate(uids, 1):
            if self._take_mail(connection, message_uid):
                if not failed:
                    done_uids.append(message_uid)
            else:
                failed = True
                failed_mails += 1
            # What this mail did is fixed together with the cursor (in the job of the cron; see `_pull`), so
            # that a kill, or the end of the time of the job, takes back no mail that was taken before it.
            if self._in_the_job() and self.fetch_new_uids_only:
                self._remember_uids(uid_validity, was_new, done_uids)
            if self._progress(1) < STOP_BEFORE and position < len(uids):
                out_of_time = True
                break
        if self.fetch_new_uids_only:
            self._remember_uids(uid_validity, was_new, done_uids)
        taken = MailsNotTaken(failed_mails)
        taken.unfinished = out_of_time
        return taken

    def _take_mail(self, connection, message_uid):
        """Take one mail into the books in a point of its own: True when it was taken or passed as one that cannot be parsed, False when it failed (logged).

        An error of the database is not caught: the books could not take it and the pass stops (see `_pull`).
        """
        # We will accept exceptions for single messages
        try:
            self.env.cr.execute("savepoint apply_matching")
            self.apply_matching(connection, message_uid)
            self.env.cr.execute("release savepoint apply_matching")
            return True
        except Exception as error:
            self.env.cr.execute("rollback to savepoint apply_matching")
            if isinstance(error, psycopg2.Error):
                raise
            if self._pass_over_unparsed_mail(connection, message_uid, error):
                return True
            _logger.exception(
                "Failed to fetch mail %(message_uid)s from server %(server)s",
                {"message_uid": message_uid, "server": self.server_id.name},
            )
            return False

    def _retrieve_by_changes(self, connection):
        """Retrieve the mails of one folder of a mailbox that is read by changes (a mail API); what `retrieve_imap_folder` returns.

        The connection answers five calls and nothing else: `open(path, readonly)`, `validity()`, `letters_after(position)`, `raw(key)`, `close()` and `logout()`.
        A mail has a key (text) and the pair `(key, position)` says after which change of the folder it came; mails of one change share the position, and `letters_after(False)` reads
        the folder from its start. The cursor (`last_uid`, `uid_validity`) holds the position and the validity: it goes to the position of a change only when every mail of it, and
        of every change before it, was taken, so a mail that failed is read again by the next pass. A mailbox that cannot be marked, flagged, deleted from or archived refuses a
        folder that says it should (`_writes_to_mailbox`) before anything is read.
        """
        if self._writes_to_mailbox():
            raise UserError(
                _(
                    "Folder %(folder)s on server %(server)s is read through a connection that only reads, so it cannot mark the mail as seen, flag it, delete it or move it to an archive. Set "
                    "Mark email as seen to Never and turn off Flag Non-Matching Emails, Delete Matched Emails and the archive folder.",
                    folder=self.path,
                    server=self.server_id.name,
                )
            )
        connection.open(self.path, readonly=True)
        validity = connection.validity()
        was_new = False
        if self.fetch_new_uids_only:
            if self.uid_validity and validity != self.uid_validity:
                self._stop_for_changed_uid_validity(validity)
            was_new = bool(validity and validity == self.uid_validity and self.last_uid)
        start = self.last_uid if was_new else False
        letters = list(connection.letters_after(start))
        done = None  # the position of the last change whose mails were all taken, in the unbroken run
        failed_mails = 0
        out_of_time = False
        for index, (key, position) in enumerate(letters, 1):
            if not self._take_mail(connection, key):
                failed_mails += 1
            if not failed_mails and (index == len(letters) or letters[index][1] != position):
                done = position
            if self._in_the_job() and self.fetch_new_uids_only:
                self._remember_position(validity, done or start)
            if self._progress(1) < STOP_BEFORE and index < len(letters):
                out_of_time = True
                break
        if self.fetch_new_uids_only:
            self._remember_position(validity, done or start)
        taken = MailsNotTaken(failed_mails)
        taken.unfinished = out_of_time
        return taken

    def _remember_position(self, validity, position):
        """Keep the position the unbroken run of changes taken by this pass ends at, and the validity."""
        self.ensure_one()
        if not validity:
            return
        if (position, validity) != (self.last_uid, self.uid_validity):
            self.write({"last_uid": position, "uid_validity": validity})

    def _pass_over_unparsed_mail(self, connection, message_uid, error):
        """Whether the mail that raised is one that cannot be parsed and was written down (`_keep_unparsed_mail`), so that the pass goes past it.

        A mail that fails to parse fails at every pass, and the cursor that stays before it stops the folder for good. Anything later (the books, the mailbox) depends on something
        that can change, and the mail waits as before. The mail is passed only when `_raised_by_the_bytes` says its error is one the email package raises on the bytes of a part; then
        it is fetched once more, without marking it seen, for the hook. A mailbox that does not answer, or a hook that fails, mean "not passed". An error of the database is not
        caught (see `_pull`).
        """
        if not self._raised_by_the_bytes(error):
            return False
        try:
            message = self.fetch_msg(connection, message_uid, mark_seen=False)
        except Exception:
            return False
        try:
            with self.env.cr.savepoint():
                self._keep_unparsed_mail(message_uid, message, error)
        except psycopg2.Error:
            raise
        except Exception:
            _logger.exception(
                "Failed to write down the mail %(message_uid)s of folder %(folder)s on server %(server)s that cannot be parsed",
                {"message_uid": message_uid, "folder": self.path, "server": self.server_id.name},
            )
            return False
        return True

    @staticmethod
    def _raised_by_the_bytes(error):
        """Whether `error` is one the email package raises on the bytes of a part that nothing can read, whatever the state of the books or the mailbox.

        The decision takes two properties of the exception itself: its exact class and the function and file of the deepest frame of its trace, where it was raised. `KeyError`
        and `LookupError` alone do not tell the bytes from the environment (`self.env["no.such.model"]`, any foreign code), the pair of the class and the place where the email
        package decodes a part does. Not looked at: the chain of causes (`__cause__`, `__context__`), which only records what else was handled at that moment.
        """
        trace = error.__traceback__
        if trace is None:
            return False
        while trace.tb_next is not None:
            trace = trace.tb_next
        code = trace.tb_frame.f_code
        return (type(error), code.co_name) in UNREADABLE_MAIL and os.path.realpath(code.co_filename) == os.path.realpath(email.contentmanager.__file__)

    def _keep_unparsed_mail(self, message_uid, message, error):
        """Write down a mail that cannot be parsed and that the pass goes past: the cursor does not stay before it.

        `message` is the mail as the mailbox gave it (bytes), `error` what its parsing raised. The mail itself stays in the mailbox, unmarked. By default the log is all: inherit this
        to keep the refusal where the people of the books look. It is asked again for the same mail whenever the mail is read again (a folder without a cursor is read from its
        start at every pass), so what it writes must not be written twice. When it raises (not a database error) nothing was written down and the mail is not passed.
        """
        self.ensure_one()
        _logger.error(
            "Mail %(message_uid)s of folder %(folder)s on server %(server)s cannot be parsed and the pass goes past it",
            {"message_uid": message_uid, "folder": self.path, "server": self.server_id.name},
            exc_info=error,
        )

    def get_message_uids(self, connection, criteria):
        """Return imap ids of messages to process"""
        # Note that these message_uids are linked to the folder on
        # the imap server. They have nothing at all todo with the
        # message_id field that is part of the message itself, and the
        # two should not be confused.
        self.ensure_one()
        server = self.server_id
        if self._reads_by_changes(connection):
            raise UserError(
                _(
                    "Server %(server)s is read through a connection that only reads and has no IMAP search: it cannot list the mails of folder %(folder)s by criteria, as the wizard Attach Mail Manually asks.",
                    folder=self.path,
                    server=server.name,
                )
            )
        _logger.info(
            "start checking for emails in folder %(folder)s on server %(server)s",
            {"folder": self.path, "server": server.name},
        )
        if self._select_folder(connection)[0] != "OK":
            raise UserError(
                _("Could not open folder %(folder)s on server %(server)s")
                % {"folder": self.path, "server": server.name}
            )
        charset = None  # Generally we do not need to set a charset.
        result, message_uids = connection.uid("search", charset, criteria)
        if result != "OK":
            raise UserError(
                _("Could not search folder %(folder)s on server %(server)s")
                % {"folder": self.path, "server": server.name}
            )
        _logger.info(
            "finished checking for emails in folder %(folder)s on server %(server)s",
            {"folder": self.path, "server": server.name},
        )
        return message_uids

    def apply_matching(self, connection, message_uid):
        """Return id of object matched (which will be the thread_id)."""
        self.ensure_one()
        thread_id = None
        thread_model = self.env["mail.thread"]
        message_org = self.fetch_msg(connection, message_uid, mark_seen=False)
        if self.match_algorithm == "odoo_standard":
            thread_id = thread_model.message_process(
                self.model_id.model,
                message_org,
                custom_values=self._get_custom_values(),
                save_original=self.server_id.original,
                strip_attachments=(not self.server_id.attach),
            )
        else:
            message_dict = self._get_message_dict(message_org)
            if not self._check_message_already_present(message_dict):
                match = self._find_match(message_dict)
                if match:
                    thread_id = match.id
                    self.attach_mail(match, message_dict)
        matched = True if thread_id else False
        if matched:
            self.run_server_action(thread_id)
        self.update_msg(connection, message_uid, matched=matched)
        if self.archive_path and not self.delete_matching:
            self._archive_msg(connection, message_uid)
        return thread_id  # Can be None if no match found.

    def run_server_action(self, matched_object_ids):
        action = self.action_id
        if not action:
            return
        records = self.env[self.model_id.model].browse(matched_object_ids)
        for record in records:
            if not record.exists():
                continue
            action.with_context(
                **{
                    "active_id": record.id,
                    "active_ids": record.ids,
                    "active_model": self.model_id.model,
                }
            ).run()

    def fetch_msg(self, connection, message_uid, mark_seen=None):
        """Select a single message from a folder.

        `mark_seen` says whether the fetch itself marks the mail seen (`RFC822`); left out, it does when the folder marks mail "Immediately on fetch". A pass does not
        (`apply_matching`): what marks a mail seen is what happens to it afterwards (`update_msg`), so that a mail that failed, or that was refused, is still unseen.
        """
        self.ensure_one()
        if self._reads_by_changes(connection):
            return connection.raw(message_uid)
        if mark_seen is None:
            mark_seen = self.seen == "on_fetch"
        command = "(RFC822)" if mark_seen else "(BODY.PEEK[])"
        result, msgdata = connection.uid("fetch", message_uid, command)
        if result != "OK":
            raise UserError(
                _(
                    "Could not fetch %(message_uid)s in folder %(folder)s"
                    " on server %(server)s",
                    message_uid=message_uid,
                    folder=self.path,
                    server=self.server_id.name,
                )
            )
        message_org = msgdata[0][1]  # rfc822 message source
        return message_org

    def update_msg(self, connection, message_uid, matched=True, flagged=False):
        """Update msg in imap folder depending on match and settings; a connection that only reads (`_reads_by_changes`) has nothing to update."""
        if self._reads_by_changes(connection):
            return
        if self.seen in ("on_fetch", "all") or (matched and self.seen == "matching"):
            connection.uid("store", message_uid, "+FLAGS", "\\Seen")
        if matched:
            if self.delete_matching:
                connection.uid("store", message_uid, "+FLAGS", "\\DELETED")
            elif flagged and self.flag_nonmatching:
                connection.uid("store", message_uid, "-FLAGS", "\\FLAGGED")
        else:
            if self.flag_nonmatching:
                connection.uid("store", message_uid, "+FLAGS", "\\FLAGGED")

    def _archive_msg(self, connection, message_uid):
        """Archive message. Folder should already have been created."""
        if self._reads_by_changes(connection):
            return
        connection.uid("copy", message_uid, self.archive_path)
        connection.uid("store", message_uid, "+FLAGS", "\\Deleted")
        connection.expunge()

    @api.model
    def _get_message_dict(self, message):
        """Get message_dict from original message.

        This uses some code copied from mail.thread.message_process, that
        unfortunately is not in a separate method.
        """
        if isinstance(message, xmlrpclib.Binary):
            message = bytes(message.data)
        if isinstance(message, str):
            message = message.encode("utf-8")
        message = email.message_from_bytes(message, policy=email.policy.SMTP)
        thread_model = self.env["mail.thread"]
        message_dict = thread_model.message_parse(
            message, save_original=self.server_id.original
        )
        # Populate `reply_to`
        message_dict["reply_to"] = ",".join(
            {
                formatted_email
                for address in [
                    decode_message_header(message, "Reply-To", separator=","),
                ]
                if address
                for formatted_email in email_split_and_format(address)
            }
        )
        return message_dict

    def _check_message_already_present(self, message_dict):
        """If message already handled, it should be ignored."""
        message_id = message_dict["message_id"]
        if self.env["mail.message"].search([("message_id", "=", message_id)], limit=1):
            _logger.debug(
                "Message %(message_id)s already in database",
                {"message_id": message_id},
            )
            return True
        return False

    def _find_match(self, message_dict):
        """Try to find existing object to link mail to."""
        self.ensure_one()
        matcher = self._get_algorithm()
        if not matcher:
            return None
        matches = matcher.search_matches(self, message_dict)
        if not matches:
            _logger.info(
                "No match found for message %(subject)s"
                " with message_uid %(message_uid)s -"
                " To: %(to)s - From: %(from)s - Reply-To: %(reply_to)s",
                {
                    "subject": message_dict.get("subject", "no subject"),
                    "message_uid": message_dict.get("message_id", "no message_uid"),
                    "to": message_dict.get("to", ""),
                    "from": message_dict.get("from", ""),
                    "reply_to": message_dict.get("reply_to", ""),
                },
            )
            return None
        if len(matches) > 1:
            _logger.debug(
                "Multiple matches found: %(matches)s",
                {
                    "matches": ", ".join(
                        [str((match.id, match.display_name)) for match in matches]
                    ),
                },
            )
        matched = len(matches) == 1 or self.match_first
        return matched and matches[0] or None

    def _get_algorithm(self):
        """Translate algorithm code to implementation class.

        We used to load this dynamically, but having it more or less hardcoded
        allows to adapt the UI to the selected algorithm, withouth needing
        the (deprecated) fields_view_get trickery we used in the past.
        """
        self.ensure_one()
        if self.match_algorithm == "email_domain":
            return match_algorithm.email_domain.EmailDomain()
        if self.match_algorithm == "email_exact":
            return match_algorithm.email_exact.EmailExact()
        _logger.error(
            "Unknown algorithm %(algorithm)s", {"algorithm": self.match_algorithm}
        )
        return None

    def _check_attach_target(self, record):
        """Refuse a record that is not of the model this folder attaches mail to.

        The message is written with the model of the folder and the id of the record,
        so a record of another model would put the mail on whatever record of the
        folder's model has the same number.
        """
        self.ensure_one()
        if record._name != self.model_id.model:
            raise UserError(
                _(
                    "Folder %(folder)s attaches mail to %(model)s, but the chosen "
                    "record is of %(record_model)s. Nothing was attached.",
                    folder=self.path,
                    model=self.model_id.model,
                    record_model=record._name,
                )
            )

    def attach_mail(self, match_object, message_dict):
        """Attach mail to match_object."""
        self.ensure_one()
        self._check_attach_target(match_object)
        partner = False
        model_name = self.model_id.model
        if model_name == "res.partner":
            partner = match_object
        elif "partner_id" in self.env[model_name]._fields:
            partner = match_object.partner_id
        message_model = self.env["mail.message"]
        msg_values = {
            key: val
            for key, val in message_dict.items()
            if key in message_model._fields
        }
        msg_values.update(
            {
                "author_id": partner and partner.id or False,
                "model": model_name,
                "res_id": match_object.id,
                "message_type": "email",
            }
        )
        thread_model = self.env["mail.thread"]
        attachments = message_dict["attachments"] or []
        attachment_ids = []
        attachement_values = thread_model._process_attachments_for_post(
            attachments, attachment_ids, msg_values
        )
        msg_values.update(attachement_values)
        message = message_model.create(msg_values)
        _logger.debug(
            "Message with id %(message_id)s created"
            " for %(model_name)s with id %(thread_id)s",
            {
                "message_id": message.id,
                "model_name": model_name,
                "thread_id": match_object.id,
            },
        )
