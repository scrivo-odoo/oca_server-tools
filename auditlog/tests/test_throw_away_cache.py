# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo.tests.common import TransactionCase

from ..models.auditlog_rule import ThrowAwayCache


class TestThrowAwayCache(TransactionCase):
    """Reading values for the log leaves the state of the transaction as it was."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env["res.partner"].create(
            {"name": "Partner", "ref": "Before"}
        )
        cls.env.flush_all()

    def test_protected_fields_stay_protected(self):
        """A field that Odoo protects against recomputation while it writes a
        record is still protected after the log has read the record."""
        fields = [self.partner._fields[name] for name in ("name", "email", "ref")]
        with self.env.protecting(fields, self.partner):
            with ThrowAwayCache(self.env):
                inside = [self.env.is_protected(f, self.partner) for f in fields]
            after = [self.env.is_protected(f, self.partner) for f in fields]
        self.assertEqual(inside, [False] * 3)
        self.assertEqual(after, [True] * 3)

    def test_unsaved_value_is_kept(self):
        """A value that is not written yet is not seen by the log and is still
        there, still to be written, after it (`field_data`, `field_dirty`)."""
        self.partner.ref = "Changed"
        with ThrowAwayCache(self.env):
            self.assertEqual(self.partner.ref, "Before")
        self.assertEqual(self.partner.ref, "Changed")
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(self.partner.ref, "Changed")

    def test_pending_computation_is_kept(self):
        """A computation that is pending is still pending after the log
        (`tocompute`)."""
        field = self.partner._fields["complete_name"]
        self.env.add_to_compute(field, self.partner)
        with ThrowAwayCache(self.env):
            self.assertFalse(self.env.records_to_compute(field))
        self.assertEqual(self.env.records_to_compute(field), self.partner)

    def test_pending_x2many_patch_is_kept(self):
        """A record to be added to an x2many value that is not in cache yet is
        still to be added after the log (`field_data_patches`)."""
        patches = self.env.transaction.field_data_patches
        field = self.partner._fields["child_ids"]
        patches[field][self.partner.id].append(1)
        self.addCleanup(patches.pop, field, None)
        with ThrowAwayCache(self.env):
            self.assertFalse(self.env.transaction.field_data_patches)
        self.assertIs(self.env.transaction.field_data_patches, patches)
        self.assertEqual(patches[field][self.partner.id], [1])
