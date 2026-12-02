# Copyright - 2013-2024 Therp BV <https://therp.nl>.
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).
import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import exception_to_unicode

from odoo.addons.mail.models.fetchmail import MAIL_SERVER_DEACTIVATE_TIME

_logger = logging.getLogger(__name__)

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

    def _words(self, text, limit=300):
        """The words of an error as one short line, without a secret of the server.

        The password and every token of the server (a field named `*_token`) are
        replaced: a mailbox may repeat what it was given in its refusal.
        """
        self.ensure_one()
        server = self.sudo()
        secrets = [
            server[name]
            for name, field in server._fields.items()
            if field.type == "char" and (name == "password" or name.endswith("_token"))
        ]
        words = " ".join((text or "").split())
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            words = words.replace(secret, "***")
        return words[:limit]

    def write(self, vals):
        """The one door of the words of an error: whoever writes `error_message`, the pull of Odoo for the INBOX as well as the pull of the folders, gets them cleaned (`_words`)."""
        if vals.get("error_message"):
            for server in self:
                super(FetchmailServer, server).write(
                    {**vals, "error_message": server._words(vals["error_message"])}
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
            self.error_date = self.env.context.get(
                "fetchmail_first_error"
            ) or fields.Datetime.now()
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
        # Odoo takes the error away when the INBOX is read. A folder that is refused
        # writes it again, and its first moment is the one it had before.
        first_errors = {server.id: server.error_date for server in plain}
        if plain:
            result_exception = super(FetchmailServer, plain)._fetch_mail(
                batch_limit=batch_limit
            )
        for server in self:
            server.folder_ids.with_context(
                fetchmail_first_error=first_errors.get(server.id)
            ).fetch_mail()
        folders_only.with_context(fetchmail_cron_running=True).write(
            {"date": fields.Datetime.now()}
        )
        return result_exception
