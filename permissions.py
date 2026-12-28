"""Role-based access control (RBAC) and Argon2 PIN authentication."""

from __future__ import annotations

from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from database import DatabaseError, DatabaseManager

_PIN_HASHER = PasswordHasher()

ROLE_PERMISSIONS: dict[str, dict[str, bool]] = {
    "supervisor": {
        "can_sell": True,
        "can_hold_order": True,
        "can_edit_invoice_item_once": True,
        "can_refund_invoice": True,
        "can_override_credit_limit": True,
        "can_manage_credit_customers": True,
        "can_receive_credit_payment": True,
        "can_view_reports": True,
        "can_export_reports": True,
        "can_edit_master_prices": True,
        "can_manage_users": True,
        "can_view_audit_logs": True,
        "can_edit_settings": True,
    },
    "cashier": {
        "can_sell": True,
        "can_hold_order": True,
        "can_edit_invoice_item_once": False,
        "can_refund_invoice": False,
        "can_override_credit_limit": False,
        "can_manage_credit_customers": False,
        "can_receive_credit_payment": True,
        "can_view_reports": False,
        "can_export_reports": False,
        "can_edit_master_prices": False,
        "can_manage_users": False,
        "can_view_audit_logs": False,
        "can_edit_settings": False,
    },
    "accountant": {
        "can_sell": False,
        "can_hold_order": False,
        "can_edit_invoice_item_once": False,
        "can_refund_invoice": False,
        "can_override_credit_limit": False,
        "can_manage_credit_customers": False,
        "can_receive_credit_payment": True,
        "can_view_reports": True,
        "can_export_reports": True,
        "can_edit_master_prices": False,
        "can_manage_users": False,
        "can_view_audit_logs": True,
        "can_edit_settings": False,
    },
}


class PermissionDeniedError(DatabaseError):
    """Raised when a user lacks permission for a restricted operation."""


def hash_pin(pin: str) -> str:
    """Hash a user PIN using Argon2id."""
    cleaned = pin.strip()
    if len(cleaned) < 4:
        raise ValueError("PIN must be at least 4 characters long.")
    return _PIN_HASHER.hash(cleaned)


def verify_pin(pin: str, pin_hash: str) -> bool:
    """Verify a plaintext PIN against an Argon2 hash."""
    if not pin or not pin_hash:
        return False
    try:
        return bool(_PIN_HASHER.verify(pin_hash, pin.strip()))
    except (VerifyMismatchError, InvalidHashError):
        return False


def get_effective_permissions(
    role: str, custom_permissions: dict[str, Any] | None = None
) -> dict[str, bool]:
    """Merge default role permissions with per-user custom overrides."""
    if role not in ROLE_PERMISSIONS:
        raise ValueError(f"Unknown role: {role}")
    merged = dict(ROLE_PERMISSIONS[role])
    if custom_permissions:
        for key, val in custom_permissions.items():
            if key in merged:
                merged[key] = bool(val)
    return merged


def has_permission(user: dict[str, Any] | None, permission_key: str) -> bool:
    """Return True if the authenticated user dict grants permission_key."""
    if not user or not user.get("is_active", True):
        return False
    perms = user.get("permissions")
    if isinstance(perms, dict) and permission_key in perms:
        return bool(perms[permission_key])
    role = user.get("role")
    if role in ROLE_PERMISSIONS:
        effective = get_effective_permissions(role, user.get("custom_permissions"))
        return bool(effective.get(permission_key, False))
    return False


def require_permission(user: dict[str, Any] | None, permission_key: str) -> None:
    """Raise PermissionDeniedError if user lacks permission_key."""
    if not has_permission(user, permission_key):
        username = user.get("username", "unknown") if user else "anonymous"
        raise PermissionDeniedError(
            f"User '{username}' lacks required permission '{permission_key}'."
        )


class AuthService:
    """Handles user authentication and staff management backed by PostgreSQL."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def authenticate(self, username: str, pin: str) -> dict[str, Any] | None:
        """Verify username and PIN, returning user dict with effective permissions or None."""
        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT user_id, username, full_name, role, pin_hash, custom_permissions, is_active
                FROM users
                WHERE username = %s
                """,
                (username.strip(),),
            )
            row = cur.fetchone()
            if row is None:
                return None

            user_id, uname, full_name, role, pin_hash, custom_perms, is_active = row
            if not is_active or not verify_pin(pin, pin_hash):
                self.db.log_audit(
                    cur,
                    user_id=user_id if is_active else None,
                    action_type="LOGIN_FAILED",
                    target_table="users",
                    target_id=user_id,
                    details={"username": uname, "inactive": not is_active},
                )
                return None

            effective = get_effective_permissions(role, custom_perms or {})
            self.db.log_audit(
                cur,
                user_id=user_id,
                action_type="LOGIN_SUCCESS",
                target_table="users",
                target_id=user_id,
                details={"username": uname, "role": role},
            )
            return {
                "user_id": int(user_id),
                "username": uname,
                "full_name": full_name,
                "role": role,
                "custom_permissions": custom_perms or {},
                "permissions": effective,
                "is_active": bool(is_active),
            }

    def create_user(
        self,
        actor: dict[str, Any],
        username: str,
        full_name: str,
        role: str,
        pin: str,
        custom_permissions: dict[str, bool] | None = None,
    ) -> int:
        """Create a new staff account (requires can_manage_users)."""
        require_permission(actor, "can_manage_users")
        if role not in ROLE_PERMISSIONS:
            raise ValueError(f"Invalid role: {role}")

        import json

        pin_hashed = hash_pin(pin)
        with self.db.transaction() as cur:
            cur.execute(
                """
                INSERT INTO users (username, full_name, role, pin_hash, custom_permissions)
                VALUES (%s, %s, %s, %s, %s::jsonb)
                RETURNING user_id
                """,
                (
                    username.strip(),
                    full_name.strip(),
                    role,
                    pin_hashed,
                    json.dumps(custom_permissions or {}, ensure_ascii=False),
                ),
            )
            new_user_id = int(cur.fetchone()[0])
            self.db.log_audit(
                cur,
                user_id=actor["user_id"],
                action_type="USER_CREATE",
                target_table="users",
                target_id=new_user_id,
                details={"username": username.strip(), "role": role},
            )
            return new_user_id

    def reset_pin(self, actor: dict[str, Any], target_user_id: int, new_pin: str) -> None:
        """Reset a staff member's PIN (requires can_manage_users)."""
        require_permission(actor, "can_manage_users")
        pin_hashed = hash_pin(new_pin)
        with self.db.transaction() as cur:
            cur.execute(
                "UPDATE users SET pin_hash = %s WHERE user_id = %s",
                (pin_hashed, target_user_id),
            )
            self.db.log_audit(
                cur,
                user_id=actor["user_id"],
                action_type="USER_PIN_RESET",
                target_table="users",
                target_id=target_user_id,
            )

    def list_active_users(self) -> list[dict[str, Any]]:
        """List active staff members for login selection (no PIN hashes exposed)."""
        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT user_id, username, full_name, role
                FROM users
                WHERE is_active = TRUE
                ORDER BY full_name
                """
            )
            return [
                {
                    "user_id": int(r[0]),
                    "username": r[1],
                    "full_name": r[2],
                    "role": r[3],
                }
                for r in cur.fetchall()
            ]

    def list_all_users(self, actor: dict[str, Any]) -> list[dict[str, Any]]:
        """List all staff accounts for supervisor/admin management."""
        require_permission(actor, "can_manage_users")
        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT user_id, username, full_name, role, is_active, created_at, custom_permissions
                FROM users
                ORDER BY user_id
                """
            )
            return [
                {
                    "user_id": int(r[0]),
                    "username": r[1],
                    "full_name": r[2],
                    "role": r[3],
                    "is_active": bool(r[4]),
                    "created_at": r[5],
                    "custom_permissions": r[6] if len(r) > 6 and isinstance(r[6], dict) else {},
                }
                for r in cur.fetchall()
            ]

    def update_user_custom_permissions(
        self,
        actor: dict[str, Any],
        target_user_id: int,
        custom_permissions: dict[str, bool],
    ) -> None:
        """Update per-user custom permissions override (requires can_manage_users)."""
        require_permission(actor, "can_manage_users")
        import json

        cleaned = {str(k): bool(v) for k, v in custom_permissions.items()}
        with self.db.transaction() as cur:
            cur.execute(
                "UPDATE users SET custom_permissions = %s::jsonb WHERE user_id = %s",
                (json.dumps(cleaned, ensure_ascii=False), target_user_id),
            )
            self.db.log_audit(
                cur,
                user_id=actor["user_id"],
                action_type="USER_PERMISSIONS_UPDATE",
                target_table="users",
                target_id=target_user_id,
                details=cleaned,
            )

    def set_user_active(
        self, actor: dict[str, Any], target_user_id: int, is_active: bool
    ) -> None:
        """Enable or disable a staff account (requires can_manage_users)."""
        require_permission(actor, "can_manage_users")
        with self.db.transaction() as cur:
            cur.execute(
                "UPDATE users SET is_active = %s WHERE user_id = %s",
                (bool(is_active), target_user_id),
            )
            self.db.log_audit(
                cur,
                user_id=actor["user_id"],
                action_type="USER_STATUS_CHANGE",
                target_table="users",
                target_id=target_user_id,
                details={"is_active": bool(is_active)},
            )
