"""HTTP sign-in helper used by the progressive Firebase Auth migration."""

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from firebase_admin.exceptions import FirebaseError


class FirebaseAuthUnavailable(Exception):
    """Firebase Authentication could not be reached or its token verified."""


def sign_in_with_firebase(email, password, api_key, verify_id_token, opener=urlopen):
    endpoint = (
        "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
        f"?key={api_key}"
    )
    payload = json.dumps({
        "email": email,
        "password": password,
        "returnSecureToken": True,
    }).encode("utf-8")
    auth_request = Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(auth_request, timeout=10) as response:
            identity = json.load(response)
    except HTTPError as error_response:
        error_body = error_response.read().decode("utf-8", errors="replace")
        error_response.close()
        try:
            error_status = json.loads(error_body).get("error", {}).get("message", "")
        except json.JSONDecodeError:
            error_status = ""
        if error_status in {
            "EMAIL_NOT_FOUND",
            "INVALID_PASSWORD",
            "INVALID_LOGIN_CREDENTIALS",
            "USER_DISABLED",
        }:
            return None
        raise FirebaseAuthUnavailable(
            "Firebase Authentication rechazó la solicitud."
        ) from None
    except URLError:
        raise FirebaseAuthUnavailable(
            "No fue posible conectar con Firebase Authentication."
        ) from None

    try:
        return verify_id_token(identity["idToken"])
    except (KeyError, ValueError, FirebaseError):
        raise FirebaseAuthUnavailable(
            "No se pudo verificar el token de Firebase Authentication."
        ) from None
