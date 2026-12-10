import argparse
import getpass
import os
from pathlib import Path

from sqlalchemy import text

from app import auth, services

PROJECT_ROOT = Path(__file__).resolve().parent


def migrate_legacy_tasks(email: str, name: str | None = None) -> int:
    database_url = (
        os.getenv("DATABASE_URL")
        or os.getenv("DATABASE_PATH", str(PROJECT_ROOT / "data" / "tasks.db"))
    )
    engine = services.create_database_engine(database_url)
    try:
        services.initialize_database(engine, allow_unowned_tasks=True)
        with services.get_connection(engine) as connection:
            unowned_count = connection.execute(
                text("SELECT COUNT(*) FROM tasks WHERE user_id IS NULL")
            ).scalar_one()
            if not unowned_count:
                return 0
            owner = connection.execute(
                text("SELECT id FROM users WHERE email = :email"),
                {"email": email.strip().lower()},
            ).first()

        if owner is None:
            account_name = (name or input("Account name: ")).strip()
            password = getpass.getpass("Account password: ")
            if password != getpass.getpass("Confirm password: "):
                raise ValueError("Passwords do not match.")
            payload = auth.RegisterRequest(
                name=account_name,
                email=email,
                password=password,
            )
            with services.get_connection(engine) as connection:
                owner_data = auth.register_user(connection, payload)
            owner_id = owner_data["id"]
        else:
            owner_id = owner[0]

        with services.get_connection(engine) as connection:
            migrated_count = services.assign_legacy_tasks(connection, owner_id)
        return migrated_count
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Assign pre-authentication tasks to an explicit account."
    )
    parser.add_argument(
        "--email",
        required=True,
        help="Email of the account that will own all unassigned tasks.",
    )
    parser.add_argument(
        "--name",
        help="Name for a new account if the email is not registered yet.",
    )
    arguments = parser.parse_args()
    migrated_count = migrate_legacy_tasks(arguments.email, arguments.name)
    print(f"Assigned {migrated_count} legacy task(s) to {arguments.email.strip().lower()}.")


if __name__ == "__main__":
    main()
