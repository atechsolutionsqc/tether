"""
asset_rules.py — the one place where the status and the assigned person of an asset change.

  available, retired   → nobody has it
  deployed             → normally with a person (a server can be deployed without one)
  maintenance          → keeps its person, if it has one

Every change of person is written to the check-out history.
"""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models.models import Asset, AssetCheckinToken, Category, CheckoutLog, Employee, Location


def check_refs(db: Session, tenant_id: int, *, category_id=None, location_id=None, employee_id=None) -> None:
    """These IDs come from the browser: they must belong to the same client as the asset."""
    for model, value, label in ((Category, category_id, "Category"),
                                (Location, location_id, "Location"),
                                (Employee, employee_id, "Person")):
        if value is not None:
            row = db.query(model).get(value)
            if row is None or row.tenant_id != tenant_id:
                raise HTTPException(400, f"{label} not found for this client")


def set_state(db: Session, asset: Asset, status: str, employee_id: Optional[int], note: str = "") -> None:
    """Change status and person together. The asset must already have an id. Does not commit."""
    old_id = asset.assigned_to_id
    new_id = employee_id
    if new_id and status == "available" and (new_id != old_id or asset.status == "available"):
        status = "deployed"             # giving it to somebody means it is no longer available
    if status in ("available", "retired"):
        new_id = None
    elif status == "deployed" and old_id and not new_id:
        status = "available"            # the person was removed
    asset.status = status
    if new_id == old_id:
        return

    asset.assigned_to_id = new_id
    if old_id:
        old = db.query(Employee).get(old_id)
        db.add(CheckoutLog(asset_id=asset.id, employee_id=old_id, employee_name=old.name if old else "",
                           action="checkin", note=note))
    if new_id:
        new = db.query(Employee).get(new_id)
        db.add(CheckoutLog(asset_id=asset.id, employee_id=new_id, employee_name=new.name if new else "",
                           action="checkout", note=note))
    # A return link was made for the previous person; it must not work for the next one.
    cancel_return_links(db, asset.id)


def cancel_return_links(db: Session, asset_id: int) -> None:
    db.query(AssetCheckinToken).filter(
        AssetCheckinToken.asset_id == asset_id, AssetCheckinToken.used_at.is_(None),
    ).delete(synchronize_session=False)
