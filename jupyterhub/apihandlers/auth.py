"""Authorization handlers"""

# Copyright (c) Jupyter Development Team.
# Distributed under the terms of the Modified BSD License.
import json
import time
from unittest import mock
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

from oauthlib import oauth2
from oauthlib.common import Request
from tornado import web

from .. import orm, roles, scopes
from ..oauth.provider import GrantType, TokenType
from ..scopes import Scope
from ..utils import get_browser_protocol, token_authenticated, utcnow
from .base import APIHandler, BaseHandler


class TokenAPIHandler(APIHandler):
    def check_xsrf_cookie(self):
        # no xsrf check needed here
        # post is just a 404
        return

    @token_authenticated
    def get(self, token):
        # FIXME: deprecate this API for oauth token resolution, in favor of using /api/user
        # TODO: require specific scope for this deprecated API, applied to service tokens only?
        self.log.warning(
            "/authorizations/token/:token endpoint is deprecated in JupyterHub 2.0. Use /api/user"
        )
        orm_token = orm.APIToken.find(self.db, token)
        if orm_token is None:
            raise web.HTTPError(404)

        owner = orm_token.user or orm_token.service
        if owner:
            # having a token means we should be able to read the owner's model
            # (this is the only thing this handler is for)
            self.expanded_scopes |= scopes.identify_scopes(owner)
            self.parsed_scopes = scopes.parse_scopes(self.expanded_scopes)

        # record activity whenever we see a token
        now = orm_token.last_activity = utcnow(with_tz=False)
        if orm_token.user:
            orm_token.user.last_activity = now
            model = self.user_model(self.users[orm_token.user])
        elif orm_token.service:
            model = self.service_model(orm_token.service)
        else:
            self.log.warning(f"{orm_token} has no user or service. Deleting...")
            self.db.delete(orm_token)
            self.db.commit()
            raise web.HTTPError(404)
        self.db.commit()
        self.write(json.dumps(model))

    async def post(self):
        raise web.HTTPError(
            404,
            "Deprecated endpoint /hub/api/authorizations/token is removed in JupyterHub 2.0."
            " Use /hub/api/users/:user/tokens instead.",
        )


class CookieAPIHandler(APIHandler):
    @token_authenticated
    def get(self, cookie_name, cookie_value=None):
        self.log.warning(
            "/authorizations/cookie endpoint is deprecated in JupyterHub 2.0. Use /api/user with OAuth tokens."
        )

        cookie_name = quote(cookie_name, safe='')
        if cookie_value is None:
            self.log.warning(
                "Cookie values in request body is deprecated, use `/cookie_name/cookie_value`"
            )
            cookie_value = self.request.body
        else:
            cookie_value = cookie_value.encode('utf8')
        user = self._user_for_cookie(cookie_name, cookie_value)
        if user is None:
            raise web.HTTPError(404)
        self.write(json.dumps(self.user_model(user)))


class OAuthHandler:
    def extract_oauth_params(self):
        """extract oauthlib params from a request

        Returns:

        (uri, http_method, body, headers)
        """
        return (
            self.request.full_url(),
            self.request.method,
            self.request.body,
            self.request.headers,
        )

    def make_absolute_redirect_uri(self, uri):
        """Make absolute redirect URIs

        internal redirect uris, e.g. `/user/foo/oauth_handler`
        are allowed in jupyterhub, but oauthlib prohibits them.
        Add `$HOST` header to redirect_uri to make them acceptable.

        Currently unused in favor of monkeypatching
        oauthlib.is_absolute_uri to skip the check
        """
        redirect_uri = self.get_argument('redirect_uri')
        if not redirect_uri or not redirect_uri.startswith('/'):
            return uri

        # make absolute local redirects full URLs
        # to satisfy oauthlib's absolute URI requirement

        public_url = self.settings.get("public_url")
        if public_url:
            proto = public_url.scheme
            host = public_url.netloc
        else:
            # guess from request
            proto = get_browser_protocol(self.request)
            host = self.request.host
        redirect_uri = f"{proto}://{host}{redirect_uri}"

        parsed_url = urlparse(uri)
        query_list = parse_qsl(parsed_url.query, keep_blank_values=True)
        for idx, item in enumerate(query_list):
            if item[0] == 'redirect_uri':
                query_list[idx] = ('redirect_uri', redirect_uri)
                break

        return urlunparse(urlparse(uri)._replace(query=urlencode(query_list)))

    def add_credentials(self, credentials=None):
        """Add oauth credentials

        Adds user, session_id, client to oauth credentials
        """
        if credentials is None:
            credentials = {}
        else:
            credentials = credentials.copy()

        session_id = self.get_session_cookie()
        if session_id is None:
            session_id = self.set_session_cookie()

        user = self.current_user

        # Extra credentials we need in the validator
        credentials.update({'user': user, 'handler': self, 'session_id': session_id})
        return credentials

    def send_oauth_response(self, headers, body, status):
        """Send oauth response from provider return values

        Provider methods return headers, body, and status
        to be set on the response.

        This method applies these values to the Handler
        and sends the response.
        """
        self.set_status(status)
        for key, value in headers.items():
            self.set_header(key, value)
        if body:
            self.write(body)


class OAuthAuthorizeHandler(OAuthHandler, BaseHandler):
    """Implement OAuth authorization endpoint(s)"""

    def _complete_login(self, uri, headers, scopes, credentials):
        try:
            headers, body, status = self.oauth_provider.create_authorization_response(
                uri, 'POST', '', headers, scopes, credentials
            )

        except oauth2.FatalClientError as e:
            # TODO: human error page
            raise
        self.send_oauth_response(headers, body, status)

    def needs_oauth_confirm(self, user, oauth_client, requested_scopes):
        """Return whether the given oauth client needs to prompt for access for the given user

        Checks list for oauth clients that don't need confirmation

        Sources:

        - the user's own servers
        - Clients which already have authorization for the same roles
        - Explicit oauth_no_confirm_list configuration (e.g. admin-operated services)

        .. versionadded: 1.1
        """
        # get the oauth client ids for the user's own server(s)
        own_oauth_client_ids = {
            spawner.oauth_client_id for spawner in user.spawners.values()
        }
        if (
            # it's the user's own server
            oauth_client.identifier in own_oauth_client_ids
            # or it's in the global no-confirm list
            or oauth_client.identifier
            in self.settings.get('oauth_no_confirm_list', set())
        ):
            return False

        # Check existing authorization
        existing_tokens = self.db.query(orm.APIToken).filter_by(
            user_id=user.id,
            client_id=oauth_client.identifier,
        )
        authorized_scopes = set()
        for token in existing_tokens:
            authorized_scopes.update(token.scopes)
            authorized_scopes.add(Scope.openid)

        if authorized_scopes:
            if set(requested_scopes).issubset(authorized_scopes):
                self.log.debug(
                    f"User {user.name} has already authorized {oauth_client.identifier} for scopes {requested_scopes}"
                )
                return False
            else:
                additional_scopes = set(requested_scopes).difference(authorized_scopes)
                self.log.debug(
                    f"User {user.name} has authorized {oauth_client.identifier}"
                    f" for scopes {authorized_scopes}, confirming additional scopes {additional_scopes}"
                )
        # default: require confirmation
        return True

    def get_login_url(self):
        """
        Support automatically logging in when JupyterHub is used as auth provider
        """
        if self.authenticator.auto_login_oauth2_authorize:
            return self.authenticator.login_url(self.hub.base_url)
        return super().get_login_url()

    @web.authenticated
    async def get(self):
        """GET /oauth/authorization

        Render oauth confirmation page:
        "Server at ... would like permission to ...".

        Users accessing their own server or a blessed service
        will skip confirmation.
        """

        uri, http_method, body, headers = self.extract_oauth_params()
        try:
            with mock.patch.object(
                self.oauth_provider.request_validator,
                "_current_user",
                self.current_user,
                create=True,
            ):
                (
                    requested_scopes,
                    credentials,
                ) = self.oauth_provider.validate_authorization_request(
                    uri, http_method, body, headers
                )
            credentials = self.add_credentials(credentials)
            client = self.oauth_provider.fetch_by_client_id(credentials['client_id'])
            allowed = False

            # check for access to target resource
            if client.spawner:
                scope_filter = self.get_scope_filter("access:servers")
                allowed = scope_filter(client.spawner, kind='server')
            elif client.service:
                scope_filter = self.get_scope_filter("access:services")
                allowed = scope_filter(client.service, kind='service')
            else:
                # client is not associated with a service or spawner.
                # This shouldn't happen, but it might if this is a stale or forged request
                # from a service or spawner that's since been deleted
                self.log.error(
                    f"OAuth client {client} has no service or spawner, cannot resolve scopes."
                )
                raise web.HTTPError(500, "OAuth configuration error")

            if not allowed:
                self.log.error(
                    f"User {self.current_user} not allowed to access {client.description}"
                )
                raise web.HTTPError(
                    403, f"You do not have permission to access {client.description}"
                )

            # subset 'raw scopes' to those held by authenticating user
            requested_scopes = set(requested_scopes)
            user = self.current_user
            # raw, _not_ expanded scopes
            user_scopes = roles.roles_to_scopes(roles.get_roles_for(user.orm_user))
            # these are some scopes the user may not have
            # in 'raw' form, but definitely have at this point
            # make sure they are here, because we are computing the
            # 'raw' scope intersection,
            # rather than the expanded_scope intersection

            required_scopes = {
                *Scope.ALWAYS_SCOPES,
                *scopes.identify_scopes(),
                *scopes.access_scopes(client),
            }
            user_scopes |= required_scopes

            allowed_scopes, disallowed_scopes = scopes._resolve_requested_scopes(
                requested_scopes,
                user_scopes,
                user=user.orm_user,
                client=client,
                db=self.db,
            )

            if disallowed_scopes:
                self.log.warning(
                    f"Service {client.description} requested scopes {','.join(requested_scopes)}"
                    f" for user {self.current_user.name},"
                    f" granting only {','.join(allowed_scopes) or '[]'}."
                )

            if not self.needs_oauth_confirm(self.current_user, client, allowed_scopes):
                self.log.debug(
                    "Skipping oauth confirmation for %s accessing %s",
                    self.current_user,
                    client.description,
                )
                # this is the pre-1.0 behavior for all oauth
                self._complete_login(uri, headers, allowed_scopes, credentials)
                return

            # discard 'required' scopes from description
            # no need to describe the ability to access itself
            scopes_to_describe = allowed_scopes.difference(required_scopes)

            if not scopes_to_describe:
                # TODO: describe all scopes?
                # Not right now, because the no-scope default 'identify' text
                # is clearer than what we produce for those scopes individually
                scope_descriptions = [
                    {
                        "scope": None,
                        "description": scopes.scope_definitions['(no_scope)'][
                            'description'
                        ],
                        "filter": "",
                    }
                ]
            elif Scope.inherit in scopes_to_describe:
                allowed_scopes = scopes_to_describe = [Scope.inherit]
                scope_descriptions = [
                    {
                        "scope": Scope.inherit,
                        "description": scopes.scope_definitions[Scope.inherit][
                            'description'
                        ],
                        "filter": "",
                    }
                ]
            else:
                scope_descriptions = scopes.describe_raw_scopes(
                    scopes_to_describe,
                    username=self.current_user.name,
                )
            # Render oauth 'Authorize application...' page
            auth_state = await self.current_user.get_auth_state()
            self.write(
                await self.render_template(
                    "oauth.html",
                    auth_state=auth_state,
                    allowed_scopes=allowed_scopes,
                    scope_descriptions=scope_descriptions,
                    oauth_client=client,
                )
            )

        # Errors that should be shown to the user on the provider website
        except oauth2.FatalClientError as e:
            raise web.HTTPError(e.status_code, e.description)

        # Errors embedded in the redirect URI back to the client
        except oauth2.OAuth2Error as e:
            self.log.error("OAuth error: %s", e.description)
            self.redirect(e.in_uri(e.redirect_uri))

    @web.authenticated
    def post(self):
        uri, http_method, body, headers = self.extract_oauth_params()
        # The scopes the user actually authorized, i.e. checkboxes
        # that were selected.
        scopes = self.get_arguments('scopes')
        if scopes == []:
            # avoid triggering default scopes (provider selects default scopes when scopes is falsy)
            # when an explicit empty list is authorized
            scopes = ["identify"]
        # credentials we need in the validator
        credentials = self.add_credentials()

        try:
            headers, body, status = self.oauth_provider.create_authorization_response(
                uri, http_method, body, headers, scopes, credentials
            )
        except oauth2.FatalClientError as e:
            raise web.HTTPError(e.status_code, e.description)
        else:
            self.send_oauth_response(headers, body, status)


def _lookup_resource(resource_url, db, *, base_url, public_url, log):
    """
    lookup a resource by OAuth Resource URL

    e.g. https://hub.example.org/services/service-name

    Note: this is always the format, even if the service
    or subdomains are in use.

    Keep private because inputs may change

    raises 400: invalid resource if it couldn't possibly be valid,
    otherwise returns None for no match.

    Returns OAuthClient on match.
    """
    resource_parsed = urlparse(resource_url)
    # check host only if public_url is specified
    # alternative: don't support resource lookup if public_url not specified
    # (not much point in rejecting it, not a security issue)
    if public_url and (
        resource_parsed.netloc != public_url.netloc
        or resource_parsed.scheme != public_url.scheme
    ):
        raise web.HTTPError(400, "invalid resource (host)")

    full_path = resource_parsed.path.strip("/").split("/")
    if base_url == "/":
        # splitting an empty string gives [""]
        prefix = []
    else:
        prefix = base_url.strip("/").split("/")
    if base_url and full_path[: len(prefix)] != prefix:
        raise web.HTTPError(400, "invalid resource (path prefix)")
    path_parts = full_path[len(prefix) :]
    # path parts, may be one of:
    # /hub
    # /users/name[/server_name]
    # /services/name
    if len(path_parts) == 1 and path_parts[0] == "hub":
        return db.query(orm.OAuthClient).filter_by(identifier="jupyterhub").first()
    if not 2 <= len(path_parts) <= 3:
        raise web.HTTPError(400, "invalid resource (path length)")
    kind, escaped_name = path_parts[:2]
    try:
        name = unquote(escaped_name)
    except Exception:
        return None

    match kind:
        case "users":
            # lookup user by name, optionally with server name
            if len(path_parts) == 3:
                server_name = path_parts[2]
            else:
                server_name = ""
            audience_client = (
                db.query(orm.OAuthClient)
                .join(orm.Spawner)
                .join(orm.User)
                .where(orm.User.name == name, orm.Spawner.name == server_name)
                .first()
            )
            return audience_client
        case "services":
            if len(path_parts) == 3:
                raise web.HTTPError(400, "invalid resource (path length)")
            # lookup service by name
            return (
                db.query(orm.OAuthClient)
                .join(orm.Service)
                .where(orm.Service.name == name)
                .first()
            )
        case _:
            raise web.HTTPError(400, "invalid resource")


class OAuthTokenHandler(OAuthHandler, APIHandler):
    _accept_cookie_auth = False

    def get_auth_token(self):
        grant_type = self.get_argument("grant_type", None)
        # token exchange identifies the client by subject_token argument
        if grant_type == GrantType.TOKEN_EXCHANGE:
            return self.get_argument("subject_token", None)
        else:
            return super().get_auth_token()

    def _token_exchange(self):
        """Perform RFC 8693 token-exchange

        https://oauth.net/2/token-exchange/
        https://www.rfc-editor.org/info/rfc8693/

        Given a Bearer token, return a JWT Bearer token.

        Resulting JWT is always bound to exactly one audience,
        stripping other access scopes.
        """
        # validate arguments
        # REQUIRED. Value MUST be set to urn:...token-exchange
        grant_type = self.get_argument("grant_type")
        if grant_type != GrantType.TOKEN_EXCHANGE:
            raise web.HTTPError(400, f"grant_type must be {GrantType.TOKEN_EXCHANGE}")
        token_type = self.get_argument("requested_token_type", TokenType.JWT)
        if token_type != TokenType.JWT:
            raise web.HTTPError(400, f"requested_token_type must be {TokenType.JWT}")
        expires_in = self.get_argument("expires_in", 3600)
        try:
            expires_in = int(expires_in)
            if expires_in <= 0:
                raise ValueError("expires_in must be a positive integer")
        except (ValueError, TypeError):
            raise web.HTTPError(400, "expires_in must be a positive integer")
        # Future: do we require singular audience?
        # spec doesn't force us to, but it certainly simplifies things
        audience = self.get_argument("audience", None)
        resource = self.get_argument("resource", None)
        if not bool(resource) ^ bool(audience):
            raise web.HTTPError(400, "Specify exactly one audience or resource")
        audience_client = None
        if resource:
            # lookup audience by resource URL
            audience_client = _lookup_resource(
                resource,
                self.db,
                base_url=self.base_url,
                public_url=self.public_url,
                log=self.log,
            )
            if audience_client is None:
                self.log.warning("No such resource: %s", resource[-32:])
        elif audience:
            audience_client = (
                self.db.query(orm.OAuthClient).filter_by(identifier=audience).first()
            )
            if audience_client is None:
                # no such audience
                self.log.warning("No such audience: %s", audience[:32])

        # check subject_token
        subject_token_type = self.get_argument("subject_token_type")
        match subject_token_type:
            case TokenType.JWT:
                token_claims = self.get_jwt_claims()
                if not token_claims:
                    raise web.HTTPError(400, "subject_token is not an access_token")
                token_expires_in = token_claims["exp"] - time.time()
                raise NotImplementedError("JWT access token not implemented yet")
            case TokenType.ACCESS_TOKEN:
                orm_token = self.get_token()
                if orm_token is None:
                    raise web.HTTPError(400, "subject_token is not an access_token")
                token_expires_in = orm_token.expires_in
            case _:
                msg = f"subject_token_type must be {TokenType.JWT} or {TokenType.ACCESS_TOKEN}"
                raise web.HTTPError(400, msg)

        token = self.get_token()

        have_scopes = self.expanded_scopes

        # validate access to target audience
        if audience_client is not None:
            access_scopes = scopes.access_scopes(audience_client)
        # same error for both no access and no such resource
        # to avoid existence check of resources you don't have access to
        if audience_client is None or (
            access_scopes
            and not all(
                scopes.has_scope(scope, have_scopes, db=self.db)
                for scope in access_scopes
            )
        ):
            if resource:
                which = f"resource: {resource}"
            else:
                which = f"audience: {audience}"
            raise web.HTTPError(403, f"No permission to access {which}")

        # reduce allowed access scopes to target-only
        allowed_scopes = {
            s for s in have_scopes if not s.startswith("access:")
        } | access_scopes

        raw_requested_scopes = self.get_argument("scope", "").strip().split()
        if raw_requested_scopes == ["inherit"]:
            # 'inherit' - grant all parent token scopes
            assigned_scopes = allowed_scopes
        elif not raw_requested_scopes:
            # none requested, grant only audience access scopes
            assigned_scopes = access_scopes
        else:
            # validate requested scopes
            requested_scopes = scopes.expand_scopes(
                raw_requested_scopes,
                owner=self.current_user,
                oauth_client=audience_client,
            )
            excess_scopes = requested_scopes.difference(allowed_scopes)
            if excess_scopes:
                raise web.HTTPError(
                    403,
                    "Not allowing scopes not held by request: %s",
                    ', '.join(excess_scopes),
                )
            assigned_scopes = requested_scopes

        # TODO: configurable expires_in limit
        # for now: limit to 1 day because JWT bearer tokens cannot be revoked
        max_expires_in = 86_400
        if token_expires_in and token_expires_in < max_expires_in:
            # make sure it's positive
            max_expires_in = token_expires_in
        expires_in = max(min(expires_in, max_expires_in), 1)

        # issue JWT Bearer token
        # JWT Bearer tokens have a `scopes` field,
        # unlike id_tokens.
        req = Request(self.request.full_url())
        req.user = self.current_user
        issued_at = int(time.time())
        token_claims = {
            "aud": audience_client.identifier,
            "iat": issued_at,
            "scopes": sorted(assigned_scopes),
        }
        access_token = self.oauth_provider.request_validator.finalize_id_token(
            id_token=token_claims,
            token={"expires_in": expires_in},
            token_handler=self.oauth_provider.tokens["JWT"],
            request=req,
        )
        self.write(
            json.dumps(
                {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "issued_token_type": TokenType.JWT,
                    "expires_in": expires_in,
                }
            )
        )

    def post(self):
        grant_type = self.get_argument("grant_type", None)
        if grant_type == GrantType.TOKEN_EXCHANGE:
            return self._token_exchange()

        uri, http_method, body, headers = self.extract_oauth_params()
        credentials = {}

        try:
            headers, body, status = self.oauth_provider.create_token_response(
                uri, http_method, body, headers, credentials
            )
        except oauth2.FatalClientError as e:
            raise web.HTTPError(e.status_code, e.description)
        else:
            self.send_oauth_response(headers, body, status)


default_handlers = [
    (r"/api/authorizations/cookie/([^/]+)(?:/([^/]+))?", CookieAPIHandler),
    (r"/api/authorizations/token/([^/]+)", TokenAPIHandler),
    (r"/api/authorizations/token", TokenAPIHandler),
    (r"/api/oauth2/authorize", OAuthAuthorizeHandler),
    (r"/api/oauth2/token", OAuthTokenHandler),
]
