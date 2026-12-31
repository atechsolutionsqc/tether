"""
db/cleanup.py — remove or detach the rows that refer to a record before it is deleted.

Most foreign keys have no cascade, so deleting a record that was ever used
would fail on every database. History is kept where it can be: the name stays
in the row and only the reference is emptied.
None of these functions commit; the caller does.
"""
import logging
import os

from sqlalchemy.orm import Session

from db.database import DATA_DIR

log = logging.getLogger(__name__)

UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")


def release_seats(db: Session, *, asset_ids=None, employee_ids=None) -> None:
    """Take these assets / people off licence seats. A seat that points to nothing any more is freed."""
    from models.models import LicenceAssignment as LA
    if asset_ids:
        db.query(LA).filter(LA.asset_id.in_(asset_ids), LA.employee_id.is_(None)).delete(synchronize_session=False)
        db.query(LA).filter(LA.asset_id.in_(asset_ids)).update({LA.asset_id: None}, synchronize_session=False)
    if employee_ids:
        db.query(LA).filter(LA.employee_id.in_(employee_ids), LA.asset_id.is_(None)).delete(synchronize_session=False)
        db.query(LA).filter(LA.employee_id.in_(employee_ids)).update({LA.employee_id: None}, synchronize_session=False)


def before_asset_delete(db: Session, asset_ids: list) -> list:
    """Returns the photo file names, to remove from disk after the commit."""
    from models.models import AssetCheckinToken, AssetPhoto, CustomFieldValue
    if not asset_ids:
        return []
    files = [f for (f,) in db.query(AssetPhoto.filename).filter(AssetPhoto.asset_id.in_(asset_ids))]
    db.query(CustomFieldValue).filter(CustomFieldValue.asset_id.in_(asset_ids)).delete(synchronize_session=False)
    db.query(AssetCheckinToken).filter(AssetCheckinToken.asset_id.in_(asset_ids)).delete(synchronize_session=False)
    release_seats(db, asset_ids=asset_ids)
    return files


def before_employee_delete(db: Session, employee_ids: list) -> None:
    from models.models import AssetMaintenance, CheckoutLog
    if not employee_ids:
        return
    db.query(CheckoutLog).filter(CheckoutLog.employee_id.in_(employee_ids)).update(
        {CheckoutLog.employee_id: None}, synchronize_session=False)
    db.query(AssetMaintenance).filter(AssetMaintenance.assigned_to_id.in_(employee_ids)).update(
        {AssetMaintenance.assigned_to_id: None}, synchronize_session=False)
    release_seats(db, employee_ids=employee_ids)


def before_user_delete(db: Session, user_ids: list) -> None:
    from models.models import AssetNote, AssetRequest, AuditLog, SavedFilter, UserTotp
    from routers.password_reset import PasswordResetToken
    if not user_ids:
        return
    for col in (AuditLog.actor_id, AssetNote.author_id, AssetRequest.requested_by_id):
        db.query(col.class_).filter(col.in_(user_ids)).update({col: None}, synchronize_session=False)
    for col in (UserTotp.user_id, SavedFilter.user_id, PasswordResetToken.user_id):
        db.query(col.class_).filter(col.in_(user_ids)).delete(synchronize_session=False)


def before_tenant_delete(db: Session, tenant_id: int) -> list:
    """Empty a client completely, except the parts Tenant's own relationships remove."""
    from models.models import (Asset, AssetCheckinToken, AssetRequest, AuditLog, CustomFieldDef,
                               CustomFieldValue, Employee, InviteToken, LicenceAssignment,
                               SavedFilter, SoftwareLicence, User)

    def ids(model):
        return [i for (i,) in db.query(model.id).filter(model.tenant_id == tenant_id)]

    before_user_delete(db, ids(User))
    files = before_asset_delete(db, ids(Asset))
    before_employee_delete(db, ids(Employee))
    defs, licences = ids(CustomFieldDef), ids(SoftwareLicence)
    if defs:
        db.query(CustomFieldValue).filter(CustomFieldValue.field_def_id.in_(defs)).delete(synchronize_session=False)
    if licences:
        db.query(LicenceAssignment).filter(LicenceAssignment.licence_id.in_(licences)).delete(synchronize_session=False)
    # Keep the audit history, without the reference to the client.
    db.query(AuditLog).filter(AuditLog.tenant_id == tenant_id).update({AuditLog.tenant_id: None}, synchronize_session=False)
    for model in (CustomFieldDef, SoftwareLicence, SavedFilter, InviteToken, AssetRequest, AssetCheckinToken):
        db.query(model).filter(model.tenant_id == tenant_id).delete(synchronize_session=False)
    return files


def remove_photo_files(files: list) -> None:
    for name in files:
        try:
            os.remove(os.path.join(UPLOADS_DIR, os.path.basename(name)))
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("Could not remove photo %s: %s", name, exc)
