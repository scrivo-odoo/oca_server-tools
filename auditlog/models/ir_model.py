# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import models


class IrModel(models.Model):
    _inherit = "ir.model"

    def unlink(self):
        # Release rules' action_id before the cascade deletes the bound windows.
        rules = (
            self.env["auditlog.rule"]
            .sudo()
            .search([("action_id.binding_model_id", "in", self.ids)])
        )
        if rules:
            rules.write({"action_id": False})
        return super().unlink()
