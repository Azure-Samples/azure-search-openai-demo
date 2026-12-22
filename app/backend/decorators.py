import logging
from collections.abc import Callable
from functools import wraps
from typing import Any, TypeVar, cast

from quart import abort, current_app, request

from config import (
    CONFIG_AUTH_CLIENT,
    CONFIG_SEARCH_CLIENT,
    CONFIG_USER_BLOB_MANAGER,
    CONFIG_USER_UPLOAD_ENABLED,
)
from core.authentication import AuthError, PathAccess
from error import error_response


def authenticated_path(route_fn: Callable[[str, dict[str, Any], PathAccess], Any]):
    """
    Decorator for routes that request a specific file that might require access control enforcement.
    Passes the route which storage the file may be read from.
    """

    @wraps(route_fn)
    async def auth_handler(path=""):
        # Remove page number from path, filename.pdf#page=1 -> filename.pdf
        if path.find("#page=") > 0:
            path = path.rsplit("#page=", 1)[0]

        # If authentication is enabled, validate the user can access the file
        auth_helper = current_app.config[CONFIG_AUTH_CLIENT]
        search_client = current_app.config[CONFIG_SEARCH_CLIENT]
        user_storage_endpoint = None
        if current_app.config[CONFIG_USER_UPLOAD_ENABLED]:
            user_storage_endpoint = current_app.config[CONFIG_USER_BLOB_MANAGER].endpoint
        path_access = PathAccess.DENIED
        try:
            auth_claims = await auth_helper.get_auth_claims_if_enabled(request.headers)
            path_access = await auth_helper.check_path_auth(path, auth_claims, search_client, user_storage_endpoint)
        except AuthError:
            abort(403)
        except Exception as error:
            logging.exception("Problem checking path auth %s", error)
            return error_response(error, route="/content")

        if path_access == PathAccess.DENIED:
            abort(403)

        return await route_fn(path, auth_claims, path_access)

    return auth_handler


_C = TypeVar("_C", bound=Callable[..., Any])


def authenticated(route_fn: _C) -> _C:
    """
    Decorator for routes that might require access control. Unpacks Authorization header information into an auth_claims dictionary
    """

    @wraps(route_fn)
    async def auth_handler(*args, **kwargs):
        auth_helper = current_app.config[CONFIG_AUTH_CLIENT]
        try:
            auth_claims = await auth_helper.get_auth_claims_if_enabled(request.headers)
        except AuthError:
            abort(403)

        return await route_fn(auth_claims, *args, **kwargs)

    return cast(_C, auth_handler)
