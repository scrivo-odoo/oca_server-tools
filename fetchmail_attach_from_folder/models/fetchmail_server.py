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
        """The one door of the error of a server: whoever writes `error_date` or `error_message`, the pull of Odoo for the INBOX as well as the pull of the folders, passes here.

        The words are cleaned (`_words`) by the secrets the server holds and the
        ones written with them. While Odoo reads the INBOX of servers whose folders
        were refused in the same pass (`fetchmail_refused_servers`, ids), it cannot
        take their error away: what it clears is the error of a pass in which every
        folder was read.
        """
        held = self.env.context.get("fetchmail_refused_servers")
        if held and any(key in vals and not vals[key] for key in ERROR_FIELDS):
            kept = self.filtered(lambda server: server.id in held)
            if kept:
                rest = {
                    key: value
                    for key, value in vals.items()
                    if key not in ERROR_FIELDS or value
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

    @api.model_create_multi
    def create(self, vals_list):
        """The words of a new server are written after it is made, through the door above, so that the text never reaches the database as it was given."""
        texts = [vals.get("error_message") for vals in vals_list]
        servers = super().create(
            [
                {key: value for key, value in vals.items() if key != "error_message"}
                for vals in vals_list
            ]
        )
        for server, text in zip(servers, texts):
            if text:
                server.write({"error_message": text})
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

    def _fetch_mail(self, batch_limit=50):
        """Pull the INBOX of the servers Odoo pulls and the folders of every server.

        A server marked "folders only" is not handed to Odoo at all: its INBOX is
        neither read nor marked as seen and none of its mail is routed. The scheduled
        pull and the button of the server both come through here.
        """
        folders_only = self.filtered("folders_only")
        plain = self - folders_only
        result_exception = None
        # The folders are read before Odoo reads the INBOX. A refusal is then in the
        # database when Odoo clears the error of the INBOX, and the first call of
        # Odoo commits it (`_commit_progress`) before any server is read; the clearing
        # of a server whose folders were refused is not let through (`write`).
        refused = self.env["fetchmail.server"]
        for server in self:
            refused |= server.folder_ids._pull()
        if plain:
            result_exception = super(
                FetchmailServer,
                plain.with_context(fetchmail_refused_servers=frozenset(refused.ids)),
            )._fetch_mail(batch_limit=batch_limit)
        folders_only.with_context(fetchmail_cron_running=True).write(
            {"date": fields.Datetime.now()}
        )
        return result_exception
