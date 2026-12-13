from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.features.users.model import User


def serialize_effective_access(db: Session, user: User) -> dict[str, object]:
    """Return the active role assignments from the user's own company."""
    rows = db.execute(
        text("""
            SELECT a.id AS assignment_id, r.id AS role_id, r.name AS role_name,
                   a.scope_type, a.scope_id, p.code AS permission
            FROM user_role_assignments AS a
            JOIN roles AS r ON r.id = a.role_id AND r.company_id = a.company_id
            LEFT JOIN role_permissions AS rp ON rp.role_id = r.id
            LEFT JOIN permissions AS p ON p.id = rp.permission_id
            WHERE a.user_id = :user_id AND a.company_id = :company_id
              AND r.status = 'Active'
            ORDER BY r.name, a.id, p.code
        """).bindparams(
            bindparam("user_id", type_=User.id.type),
            bindparam("company_id", type_=User.company_id.type),
        ),
        {"user_id": user.id, "company_id": user.company_id},
    ).mappings()

    roles = set()
    permissions = set()
    scopes = {}
    for row in rows:
        roles.add(row["role_name"])
        # This backend has no area- or route-level enforcement in its resource routes.
        if row["scope_type"] == "COMPANY" and row["permission"] is not None:
            permissions.add(row["permission"])
        scopes.setdefault(row["assignment_id"], {
            "assignment_id": row["assignment_id"],
            "role_id": row["role_id"],
            "role_name": row["role_name"],
            "type": row["scope_type"],
            "id": row["scope_id"],
        })

    if user.is_superuser:
        roles.add("Administrator")
        permissions = set(db.execute(text("SELECT code FROM permissions")).scalars())

    return {
        "roles": sorted(roles),
        "permissions": sorted(permissions),
        "scopes": list(scopes.values()),
    }
