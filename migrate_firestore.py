"""Run the one-time migration from legacy Firestore fields to normalized references."""

import os

import firebase_admin
from firebase_admin import credentials, firestore

from firestore_schema import migrate_firestore_data


def main():
    if not firebase_admin._apps:
        credential_path = os.path.join(os.path.dirname(__file__), "serviceAccountKey.json")
        if os.path.exists(credential_path):
            firebase_admin.initialize_app(credentials.Certificate(credential_path))
        else:
            firebase_admin.initialize_app()

    counts = migrate_firestore_data(firestore.client(), firestore)
    print(
        "Firestore migration complete: "
        f"{counts['clubs']} clubs, {counts['users']} users, "
        f"{counts['memberships']} memberships processed."
    )


if __name__ == "__main__":
    main()
