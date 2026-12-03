# Copyright - 2013-2024 Therp BV <https://therp.nl>.
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import exception_to_unicode

from odoo.addons.mail.models.fetchmail import MAIL_SERVER_DEACTIVATE_TIME

_logger = logging.getLogger(__name__)

ERROR_FIELDS = ("error_date", "error_message")
# The fields that only the door of `write` lets a value into, so that a record that is made and
# one that is changed take them by one rule.
# The moments a pass puts on a server: the last time it was read to its end, and the last time a pass left a folder of it before its end for want of time.
STAMP_FIELDS = ("read_date", "unfinished_date")
GUARDED_FIELDS = ERROR_FIELDS + STAMP_FIELDS

list_response_pattern = re.compile(
    r'\((?P<flags>.*?)\) "(?P<delimiter>.*)" (?P<name>.*)'
)


class FetchmailServer(models.Model):
    _inherit = "fetchmail.server"

    def _compute_folders_available(self):
        """Retrieve available folders from IMAP server."""

        def parse_list_response(line):
            string_line = line.decode("utf-8")
            flags, delimiter, mailbox_name = list_response_pattern.match(
                string_line
            ).groups()
            mailbox_name = mailbox_name.strip('"')
            return (flags, delimiter, mailbox_name)

        for this in self:
            if this.state != "done":
                this.folders_available = _("Confirm connection first.")
                continue
            try:
                connection = this._connect__()
            except UserError:
                this.folders_available = _("Confirm connection first.")
                continue
            list_result = connection.list()
            if list_result[0] != "OK":
                this.folders_available = _("Unable to retrieve folders.")
                continue
            folders_available = []
            for folder_entry in list_result[1]:
                folders_available.append(parse_list_response(folder_entry)[2])
            this.folders_available = "\n".join(folders_available)
            connection.logout()

    folders_available = fields.Text(
        string="Available folders",
        compute="_compute_folders_available",
    )
    folder_ids = fields.One2many(
        comodel_name="fetchmail.server.folder",
        inverse_name="server_id",
        string="Folders",
        context={"active_test": False},
    )
    folders_only = fields.Boolean(
        string="Process Only Specified Folders",
        help="Enable this option to ignore the default IMAP inbox processing and "
        "retrieve emails only from the specified folders.",
    )
    read_date = fields.Datetime(
        string="Last read",
        readonly=True,
        copy=False,
        help="When every confirmed folder of the server was last read to its end and "
        "accepted, in one pass. Written only for a server that is read by its folders "
        "only: for any other server nothing says its INBOX was read to its end. "
        "The last fetch date of Odoo is the last attempt, not this.",
    )
    unfinished_date = fields.Datetime(
        string="Not read to its end",
        readonly=True,
        copy=False,
        help="When a pass last left a folder of the server before its end, because the job "
        "of the cron had no time left. What was taken is kept and the next pass goes on from "
        "the cursor of the folder. Empty when the last pass read the folders to their end. "
        "Written only inside a pass, for a server that is read by its folders only.",
    )
    # Below existing fields, that are modified by this module.
    object_id = fields.Many2one(required=False)  # comodel_name='ir.model'
    server_type = fields.Selection(default="imap")

    @api.onchange("server_type", "is_ssl", "object_id")
    def onchange_server_type(self):
        result = super().onchange_server_type()
        self.state = "draft"
        return result

    @api.model
    def _secret_fields(self):
        """The names of the fields that hold a secret of a server: the password and every token."""
        return [
            name
            for name, field in self._fields.items()
            if field.type == "char" and (name == "password" or name.endswith("_token"))
        ]

    def _words(self, text, limit=300, incoming=None):
        """The words of an error as one short line, without a secret of the server.

        The password and every token of the server (a field named `*_token`) are
        replaced: a mailbox may repeat what it was given in its refusal. A secret
        counts whether the server holds it already or it comes in the same write as
        the words (`incoming`, the values of that write).
        """
        self.ensure_one()
        server = self.sudo()
        names = self._secret_fields()
        secrets = [server[name] for name in names]
        secrets += [(incoming or {}).get(name) for name in names]
        words = " ".join((text or "").split())
        for secret in sorted(
            {s for s in secrets if s and isinstance(s, str)}, key=len, reverse=True
        ):
            words = words.replace(secret, "***")
        return words[:limit]

    def write(self, vals):
        """The one door of the error of a server and of the moment it was read: whoever writes `error_date`, `error_message` or `read_date`, the pull of Odoo for the INBOX as well as the pull of the folders, passes here.

        The words are cleaned (`_words`) by the secrets the server holds and the
        ones written with them. A pass puts `fetchmail_held_servers` (ids, possibly
        none) in the context: the servers named there had a folder that was not read to
        its end and accepted, so what Odoo clears after reading their INBOX stays, and
        so do their moments of reading. `read_date` and `unfinished_date` are written only inside a pass.
        """
        held = self.env.context.get("fetchmail_held_servers")
        clears = any(key in vals and not vals[key] for key in ERROR_FIELDS)
        stamps = any(vals.get(key) for key in STAMP_FIELDS)
        if (held is not None and clears) or stamps:
            kept = self.filtered(lambda server: held is None or server.id in held)
            if kept:
                rest = {
                    key: value
                    for key, value in vals.items()
                    if key not in STAMP_FIELDS and (key not in ERROR_FIELDS or value)
                }
                for part, values in ((kept, rest), (self - kept, vals)):
                    if part and values:
                        part._write_words_cleaned(values)
                return True
        return self._write_words_cleaned(vals)

    def _write_words_cleaned(self, vals):
        if vals.get("error_message"):
            for server in self:
                super(FetchmailServer, server).write(
                    {
                        **vals,
                        "error_message": server._words(
                            vals["error_message"], incoming=vals
                        ),
                    }
                )
            return True
        return super().write(vals)

    def _create(self, data_list):
        """The one place through which every value of a record that is made passes: the door of the guarded fields.

        `create` completes the values it is given with the defaults of the context
        (`default_<field>`), of `ir.default` and of the field, and hands the result to
        `_create`, which inserts it as it is. The guarded fields are taken out here, so
        none of them is inserted, and are written once the record is there, through
        `write`: the words never hold a secret, and the moment of reading comes with a
        pass and with nothing else, whether the value was given or came as a default,
        for one record or for many. Nothing is committed between the insert and the
        write, and the insert never carries the value.
        """
        given = [
            {
                name: data["stored"].pop(name)
                for name in GUARDED_FIELDS
                if name in data["stored"]
            }
            for data in data_list
        ]
        servers = super()._create(data_list)
        for server, values in zip(servers, given):
            if values:
                server.write(values)
        return servers

    def _record_refusal(self, error):
        """Write a refusal of the pull of the folders on the server, as Odoo does for the INBOX.

        The first moment of the error is written once. An error that has lasted
        longer than MAIL_SERVER_DEACTIVATE_TIME stops the server and tells the
        administrator.
        """
        self.ensure_one()
        if not self.error_date:
            self.error_date = fields.Datetime.now()
            self.error_message = exception_to_unicode(error)
        if self.error_date < fields.Datetime.now() - MAIL_SERVER_DEACTIVATE_TIME:
            self.set_draft()
            self.env["ir.cron"]._notify_admin(
                "Deactivating fetchmail %s server %s (too many failures)"
                % (self.server_type, self.name)
            )

    def _clear_refusal(self):
        """Take the error away from a server that is read by its folders only.

        A server that Odoo pulls too keeps what it holds: Odoo takes away the error
        of its INBOX, and an error written by a folder is taken away with it.
        """
        self.ensure_one()
        if self.folders_only and (self.error_date or self.error_message):
            self.error_date = False
            self.error_message = False

    def _mark_read(self):
        """Say that every confirmed folder of a server that is read by its folders only was read to its end.

        Called by a pass for a server none of whose folders is held (see `write`).
        A server that Odoo reads the INBOX of is not told read: nothing says its
        INBOX was read to its end (a mail may fail, a batch limit may cut it), and
        `date` of Odoo is written whatever came of it.
        """
        self.ensure_one()
        if self.folders_only:
            self.write({"read_date": fields.Datetime.now(), "unfinished_date": False})

    def _mark_unfinished(self):
        """Say that a pass left a folder of a server that is read by its folders only before its end, for want of time.

        Called by a pass for a server none of whose folders is held (see `write`): the folders were reached and read well, a folder was left between two mails, and the cursor of the folder says where
        the next pass goes on. It is no refusal and no moment of reading.
        """
        self.ensure_one()
        if self.folders_only:
            self.write({"unfinished_date": fields.Datetime.now()})

    def _fetch_mail(self, batch_limit=50):
        """Pull the INBOX of the servers Odoo pulls and the folders of every server.

        A server marked "folders only" is not handed to Odoo at all: its INBOX is
        neither read nor marked as seen and none of its mail is routed. The scheduled
        pull and the button of the server both come through here.

        The folders of all the servers are one pass (`fetchmail.server.folder._pull`).
        It goes before Odoo reads the INBOX: a refusal is then in the database when
        Odoo clears the error of the INBOX, and the first call of Odoo commits it
        (`_commit_progress`) before any server is read. The servers the pass says are
        held (a folder not read to its end and accepted) keep their error whatever
        Odoo clears. The last attempt (`date`) is written for the servers the pass
        reached.
        """
        folders_only = self.filtered("folders_only")
        plain = self - folders_only
        result_exception = None
        folders = self.env["fetchmail.server.folder"].union(
            *[server.folder_ids for server in self]
        )
        passed = folders._pull()
        if plain:
            result_exception = super(
                FetchmailServer,
                plain.with_context(fetchmail_held_servers=passed.held),
            )._fetch_mail(batch_limit=batch_limit)
        reached = folders_only.filtered(lambda server: server.id not in passed.skipped)
        reached.with_context(fetchmail_cron_running=True).write(
            {"date": fields.Datetime.now()}
        )
        return result_exception
