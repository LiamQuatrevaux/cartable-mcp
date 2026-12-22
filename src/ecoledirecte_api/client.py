# SPDX-FileCopyrightText: 2025 Giga77
# SPDX-FileCopyrightText: 2026 LiamQuatrevaux
# SPDX-License-Identifier: LGPL-3.0-or-later
#

"""Python wrapper for the Ecole Directe API."""

from __future__ import annotations

import base64
import json
import logging
import posixpath
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from json import JSONDecodeError
from types import TracebackType
from typing import Any, Self, cast
from urllib.parse import parse_qs, quote, unquote

import aiohttp.abc as _aiohttp_abc
import backoff
from aiohttp import (
    ClientConnectorError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    ServerDisconnectedError,
    StreamReader,
    TCPConnector,
)

from .const import APIURL, APIVERSION, ED_MFA_REQUIRED, ED_NODATA, ED_OK
from .exceptions import (
    EcoleDirecteException,
    GTKException,
    LoginException,
    MFARequiredException,
    NotAuthenticatedException,
    QCMException,
    ReadOnlyViolation,
    ServiceUnavailableException,
    SessionLimitException,
)

LOGGER = logging.getLogger(__name__)

JsonResponse = dict[str, Any]
QuestionCallback = Callable[[dict[str, list[str]]], Awaitable[None]]

_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_READ_ONLY_VERBES = frozenset({"get", "list"})
_READ_ONLY_DENIED_PATH_PREFIXES = (
    "/login.awp",
    "/renewtoken.awp",
    "/connexion/",
    "/telechargement.awp",
    "/televersement.awp",
)


async def relogin(invocation: Mapping[str, Any]) -> None:
    LOGGER.debug("Re-authenticating...")
    await invocation["args"][0].freshlogin()


class EDClient:
    """Interface class for the Ecole Directe API"""

    username: str
    password: str
    _session: ClientSession | None
    callbacks: dict[str, list[QuestionCallback]] | None = None
    token: str | None = None
    cn: str | None = None
    cv: str | None = None
    token_2fa: str | None = None
    cookie_jar: _aiohttp_abc.AbstractCookieJar | None = None

    def __init__(
        self,
        username: str,
        password: str,
        qcm_json: dict[str, list[str]],
        server_endpoint: str = APIURL,
        api_version: str = APIVERSION,
        *,
        read_only: bool = False,
        timeout: float = 45.0,
    ) -> None:
        """
        Constructor

        :param username: the username
        :param password: the password
        :param qcm_json: the QCM json
        :param server_endpoint: the server endpoint (default: APIURL)
        :param api_version: the API version (default: APIVERSION)
        :param read_only: reject every non-GET verb at the HTTP boundary
        :param timeout: total request timeout in seconds
        """

        self.username = username
        self.password = password
        self.qcm_json = qcm_json
        self.server_endpoint = server_endpoint
        self.api_version = api_version
        self.read_only = read_only
        self.timeout = timeout
        self._session = None
        LOGGER.debug("EDClient initialized.")

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the session."""
        session = self._session
        if session is not None:
            await session.close()
            self._session = None
        LOGGER.debug("_session closed (or none).")

    def _require_session(self) -> ClientSession:
        if self._session is None:
            raise NotAuthenticatedException(message="No active API session.")
        return self._session

    def __get_new_client__(self) -> None:
        """Create a new aiohttp client session."""

        LOGGER.debug(
            "Creating new ClientSession; cookies configured: %s",
            self.cookie_jar is not None,
        )

        session = ClientSession(
            headers={
                "accept": "application/json, text/plain, */*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "accept-language": "fr-FR,fr;q=0.9",
                "connection": "keep-alive",
                "content-type": "application/x-www-form-urlencoded",
                "dnt": "1",
                "origin": "https://www.ecoledirecte.com",
                "priority": "1",
                "referer": "https://www.ecoledirecte.com/",
                "sec-ch-ua": '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-site",
                "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/58.0.3029.110 Safari/537.3",
            },
            cookie_jar=self.cookie_jar,
            # Pas de proxy implicite : évite toute fuite via .netrc / HTTP_PROXY.
            trust_env=False,
            connector=TCPConnector(
                limit=4,
                limit_per_host=4,
                keepalive_timeout=60.0,
                ttl_dns_cache=300,
            ),
            timeout=ClientTimeout(
                total=self.timeout,
                connect=10.0,
                sock_read=self.timeout,
            ),
        )
        self._session = session

        if self.token is not None:
            session.headers.update({"x-token": self.token})

    async def __get_gtk__(self) -> None:
        """Get the gtk value from the server."""
        LOGGER.debug("getting gtk for cookies...")
        session = self._require_session()
        # first call to get a cookie
        if "x-gtk" in session.headers:
            session.headers.pop("x-gtk")
        resp = await session.get(
            f"{self.server_endpoint}/login.awp",
            params={"v": self.api_version, "gtk": 1},
            data=None,
            timeout=ClientTimeout(total=120),
            allow_redirects=False,
        )
        if "GTK" in resp.cookies:
            session.headers.update({"x-gtk": resp.cookies["GTK"].value})
            return
        raise GTKException(message="Unable to get GTK value from server.")

    async def __get_token__(self, payload: str) -> Any:
        """Get the token value from the server."""
        LOGGER.debug("get_token request: credentials submitted")
        session = self._require_session()
        response = await session.post(
            f"{self.server_endpoint}/login.awp",
            params={"v": self.api_version},
            data=payload,
            timeout=ClientTimeout(total=120),
            allow_redirects=False,
        )
        json_resp: Any = await self.check_response(
            response=response,
            path=f"{self.server_endpoint}/login.awp",
            payload="[redacted]",
            bypassMFA=True,
        )
        LOGGER.debug("get_token response: code=%s", json_resp.get("code"))

        new_token = response.headers.get("x-token")
        if not new_token:
            raise LoginException(message="Jeton absent de la réponse de connexion.")
        self.token = new_token
        session.headers.update({"x-token": self.token})

        if "2FA-Token" in response.headers:
            self.token_2fa = response.headers["2FA-Token"]
            session.headers.update({"2FA-Token": self.token_2fa})
        else:
            LOGGER.debug(
                "get_token: no 2FA-Token header in response, skipping.")

        if "x-gtk" in session.headers:
            session.headers.pop("x-gtk")

        self.cookie_jar = session.cookie_jar
        return json_resp

    async def __get_qcm_connexion__(self) -> JsonResponse:
        """Obtenir le QCM donné lors d'une connexion à partir d'un nouvel appareil."""
        session = self._require_session()
        response = await session.post(
            url=f"{self.server_endpoint}/connexion/doubleauth.awp",
            params={"verbe": "get", "v": self.api_version},
            data="data={}",
            timeout=ClientTimeout(total=120),
            allow_redirects=False,
        )
        try:
            json_resp = await response.json(content_type=None)
            LOGGER.debug(
                "get_qcm_connexion response: code=%s",
                json_resp.get("code"),
            )
        except Exception as ex:
            msg = (
                "Error with URL:["
                f"{self.server_endpoint}/connexion/doubleauth.awp"
                f"]: {response.content}"
            )
            raise QCMException(message=msg) from ex

        if json_resp["code"] != ED_OK:
            raise QCMException(message=json_resp)

        if "data" in json_resp:
            new_token = response.headers.get("x-token")
            if not new_token:
                raise QCMException(message="Jeton absent de la réponse QCM.")
            self.token = new_token
            session.headers.update({"x-token": self.token})
            return cast(JsonResponse, json_resp["data"])

        raise QCMException(message=json_resp)

    async def __post_qcm_connexion__(self, proposition: str) -> JsonResponse:
        """Renvoyer la réponse du QCM donné."""
        LOGGER.debug("Submitting QCM response")
        session = self._require_session()
        response = await session.post(
            url=f"{self.server_endpoint}/connexion/doubleauth.awp",
            params={"verbe": "post", "v": self.api_version},
            data="data=" + json.dumps({"choix": proposition}),
            timeout=ClientTimeout(total=120),
            allow_redirects=False,
        )
        json_resp = await response.json(content_type=None)

        if "data" in json_resp:
            new_token = response.headers.get("x-token")
            if not new_token:
                raise QCMException(message="Jeton absent de la réponse QCM.")
            self.token = new_token
            session.headers.update({"x-token": self.token})
            return cast(JsonResponse, json_resp["data"])
        raise QCMException(message=json_resp)

    def on_new_question(self, callback: QuestionCallback) -> None:
        if self.callbacks is None:
            self.callbacks = {}
            self.callbacks["new_question"] = [callback]
        else:
            self.callbacks["new_question"].append(callback)

    def restore_session(
        self,
        token: str,
        *,
        token_2fa: str | None = None,
        cn: str | None = None,
        cv: str | None = None,
    ) -> None:
        """Reattach a token issued earlier instead of opening a new session.

        The API answers code 520 to an unknown or expired token, and the
        retry decorators then fall back to a full login, so a stale token
        costs one failed call rather than a leaked open session.
        """
        self.token = token
        self.token_2fa = token_2fa
        self.cn = cn
        self.cv = cv
        self.__get_new_client__()
        if self.token_2fa is not None:
            self._require_session().headers.update({"2FA-Token": self.token_2fa})

    async def freshlogin(self) -> Any:
        """Re-authenticate without reusing the current token or cookies."""
        self.token = None
        self.cookie_jar = None
        return await self.login()

    async def login(
        self,
    ) -> Any:
        """Authenticate and create an API session allowing access to the other operations."""
        LOGGER.debug("Enter login...")

        session = self._session
        if session is not None:
            await session.close()
        if self.cn is None or self.cv is None:
            self.cn = None
            self.cv = None
            self.token = None
            self.cookie_jar = None

        LOGGER.debug("getting new client...")
        self.__get_new_client__()

        if self.cookie_jar is None:
            LOGGER.debug("cookie_jar is None, get gtk...")
            await self.__get_gtk__()
            payload = (
                'data={"identifiant":"'
                + self.encodeString(self.username)
                + '", "motdepasse":"'
                + self.encodeString(self.password)
                + '", "isReLogin": false}'
            )
            first_token = await self.__get_token__(payload)

            if first_token["code"] == ED_OK:
                LOGGER.debug("first_token[code] == ED_OK !!!!!!!!")
                return first_token

            # Si connexion initiale
            if first_token["code"] == ED_MFA_REQUIRED:
                LOGGER.debug(
                    "first_token[code] == ED_MFA_REQUIRED, Trying MFA...")
                try_login = 2

                while try_login > 0:
                    # Obtenir le qcm de vérification et les propositions de réponse
                    qcm = await self.__get_qcm_connexion__()
                    question = base64.b64decode(
                        qcm["question"]).decode("utf-8")

                    if question in self.qcm_json:
                        if len(self.qcm_json[question]) > 1:
                            try_login -= 1
                            continue
                        response = base64.b64encode(
                            bytes(self.qcm_json[question][0], "utf-8")
                        ).decode("ascii")
                        cn_et_cv = await self.__post_qcm_connexion__(
                            str(response),
                        )
                        # Si le quiz a été raté
                        if not isinstance(cn_et_cv, Mapping) or not (
                            cn_et_cv.get("cn") and cn_et_cv.get("cv")
                        ):
                            try_login -= 1
                            continue
                        self.cn = str(cn_et_cv["cn"])
                        self.cv = str(cn_et_cv["cv"])
                        break
                    rep = []
                    propositions = qcm["propositions"]
                    for proposition in propositions:
                        rep.append(base64.b64decode(
                            proposition).decode("utf-8"))

                    self.qcm_json[question] = rep
                    if self.callbacks is not None and "new_question" in self.callbacks:
                        LOGGER.info("callback new_question")
                        for callback in self.callbacks["new_question"]:
                            # wait for event to be handled
                            await callback(self.qcm_json)

                    try_login -= 1

                if try_login == 0:
                    msg = "Vérifiez le qcm de connexion, le nombre d'essais est épuisé."
                    raise QCMException(message=msg)

        if self.cn is not None and self.cv is not None:
            await self.__get_gtk__()
            # Renvoyer une requête de connexion avec la double-authentification réussie
            payload = (
                'data={"identifiant":"'
                + self.encodeString(self.username)
                + '", "motdepasse":"'
                + self.encodeString(self.password)
                + '", "isReLogin": false, "cn":"'
                + self.encodeString(self.cn)
                + '", "cv":"'
                + self.encodeString(self.cv)
                + '", "uuid": "", "fa": [{"cn": "'
                + self.encodeString(self.cn)
                + '", "cv": "'
                + self.encodeString(self.cv)
                + '"}]}'
            )
            LOGGER.debug("before __get_token__")
            return await self.__get_token__(payload)
        LOGGER.debug("Login failed...")

    async def __post(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        payload: Any | None = None,
    ) -> JsonResponse:
        """Make a POST request to the Ecole Directe API"""
        self._enforce_read_only(params, path, payload)
        if self._session is None:
            await self.login()

        response = await self._require_session().post(
            url=f"{self.server_endpoint}{path}",
            params=params,
            data=payload,
            timeout=ClientTimeout(total=self.timeout),
            allow_redirects=False,
        )
        result = await self.check_response(response, path, params, payload)
        self._capture_tokens(response)
        return cast(JsonResponse, result)

    @staticmethod
    async def _read_body(response: ClientResponse, path: str) -> bytes:
        """Read a response body with a strict memory cap."""
        length = response.headers.get("Content-Length")
        if (
            isinstance(length, str)
            and length.isdigit()
            and int(length) > _MAX_RESPONSE_BYTES
        ):
            response.release()
            raise EcoleDirecteException(
                path=path,
                message=f"Réponse trop volumineuse (> {_MAX_RESPONSE_BYTES} octets).",
            )
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            total += len(chunk)
            if total > _MAX_RESPONSE_BYTES:
                response.release()
                raise EcoleDirecteException(
                    path=path,
                    message=f"Réponse trop volumineuse (> {_MAX_RESPONSE_BYTES} octets).",
                )
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    async def check_response(
        response: ClientResponse,
        path: str,
        params: dict[str, Any] | None = None,
        payload: Any | None = None,
        bypassMFA: bool = False,
    ) -> Any:
        """Check the response and return its parsed payload once."""
        raw = await EDClient._read_body(response, path)
        try:
            result: Any = json.loads(raw)
        except (JSONDecodeError, UnicodeDecodeError) as error:
            result = raw.decode("utf-8", "replace")

            if response.status >= 500 and response.status < 600:
                raise ServiceUnavailableException(
                    path=path,
                    status=response.status,
                    message=result,
                ) from error

            raise EcoleDirecteException(
                path=path,
                params=params,
                payload=payload,
                status=response.status,
                message=result,
            ) from error

        if isinstance(result, dict):
            message = result.get("message")
            if isinstance(message, str) and (
                "too many open sessions" in message.lower()
                or "trop de sessions" in message.lower()
            ):
                raise SessionLimitException(
                    path=path,
                    params=params,
                    payload=payload,
                    status=response.status,
                    message=message,
                )

        if not isinstance(result, dict):
            raise EcoleDirecteException(
                path=path, params=params, payload=payload, message=result
            )

        if code := result.get("code"):
            if code == ED_OK:
                return result

            if code == ED_NODATA:
                return result

            if code == ED_MFA_REQUIRED and bypassMFA is True:
                return result

            if code == ED_MFA_REQUIRED:
                raise MFARequiredException(
                    path=path,
                    params=params,
                    payload=payload,
                    message="MFARequiredException",
                )

            if code == 505:
                raise LoginException(
                    path=path,
                    params=params,
                    payload=payload,
                    message="LoginException",
                )

            if code == 517:
                raise EcoleDirecteException(
                    path=path,
                    params=params,
                    payload=payload,
                    message="La version de l'API utilisée est invalide",
                )

            if code == 520:
                raise LoginException(
                    path=path,
                    params=params,
                    payload=payload,
                    message="Le token est invalide",
                )

            if code == 525:
                raise LoginException(
                    path=path,
                    params=params,
                    payload=payload,
                    message="Le token est expiré",
                )

        # Undefined Ecole Directe exception
        raise EcoleDirecteException(
            path=path, params=params, payload=payload, message=result
        )

    def encodeString(self, string: str) -> str:
        return quote(string, safe="~()*!.'\\").replace("\\", "\\\\")

    def encodeBody(
        self, dictionnary: Mapping[str, Any], isRecursive: bool = False
    ) -> str:
        body = ""
        for key in dictionnary:
            if isRecursive:
                body += '"' + key + '":'
            else:
                body += key + "="

            if type(dictionnary[key]) is dict:
                body += "{" + self.encodeBody(dictionnary[key], True) + "}"
            else:
                body += '"' + str(dictionnary[key]) + '"'
            body += ","

        return body[:-1]

    @backoff.on_exception(
        backoff.expo,
        (NotAuthenticatedException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_messages(
        self, family_id: str | None, eleve_id: str | None, annee_scolaire: str
    ) -> JsonResponse:
        """Get messages from Ecole Directe."""
        LOGGER.debug(
            "get_messages: family_id=%s, eleve_id=%s, annee_scolaire=%s",
            family_id,
            eleve_id,
            annee_scolaire,
        )
        payload = 'data={"anneeMessages":"' + annee_scolaire + '"}'
        if eleve_id is None:
            path = f"/familles/{family_id}/messages.awp"
        else:
            path = f"/eleves/{eleve_id}/messages.awp"

        return await self.__post(
            path=path,
            params={
                "force": "false",
                "typeRecuperation": "received",
                "idClasseur": "0",
                "orderBy": "date",
                "order": "desc",
                "query": "",
                "onlyRead": "",
                "page": "0",
                "itemsPerPage": "100",
                "getAll": "0",
                "verbe": "get",
                "v": self.api_version,
            },
            payload=payload,
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_homeworks_by_date(
        self, eleve_id: str, date: str
    ) -> JsonResponse:
        """Get homeworks by date."""
        LOGGER.debug(
            "get_homeworks_by_date: eleve_id=%s, date=%s",
            eleve_id,
            date,
        )
        return await self.__post(
            path=f"/Eleves/{eleve_id}/cahierdetexte/{date}.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_homeworks(self, eleve_id: str) -> JsonResponse:
        """Get homeworks."""
        LOGGER.debug("get_homeworks: eleve_id=%s", eleve_id)
        return await self.__post(
            path=f"/Eleves/{eleve_id}/cahierdetexte.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def post_homework(
        self, eleve_id: str, devoir_id: int, effectue: bool
    ) -> JsonResponse:
        """Post homework."""
        LOGGER.debug(
            "post_homework: eleve_id=%s, devoir_id=%s, effectue=%s",
            eleve_id,
            devoir_id,
            effectue,
        )
        if effectue:
            payload = (
                'data={"idDevoirsEffectues": ['
                + str(devoir_id)
                + '],"idDevoirsNonEffectues": []}'
            )
        else:
            payload = (
                'data={"idDevoirsEffectues": [],"idDevoirsNonEffectues": ['
                + str(devoir_id)
                + "]}"
            )
        return await self.__post(
            path=f"/Eleves/{eleve_id}/cahierdetexte.awp",
            params={"verbe": "put", "v": self.api_version},
            payload=payload,
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_grades_evaluations(
        self,
        eleve_id: str,
        annee_scolaire: str,
    ) -> JsonResponse:
        """Get grades."""
        LOGGER.debug(
            "get_grades_evaluations: eleve_id=%s, annee_scolaire=%s",
            eleve_id,
            annee_scolaire,
        )
        return await self.__post(
            path=f"/eleves/{eleve_id}/notes.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data=" + json.dumps({"anneeScolaire": annee_scolaire}),
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_vie_scolaire(self, eleve_id: str) -> JsonResponse:
        """Get vie scolaire (absences, retards, etc.)."""
        LOGGER.debug("get_vie_scolaire: eleve_id=%s", eleve_id)
        return await self.__post(
            path=f"/eleves/{eleve_id}/viescolaire.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_lessons(
        self, eleve_id: str, date_debut: str, date_fin: str
    ) -> JsonResponse:
        """Get lessons."""
        LOGGER.debug(
            "get_lessons: eleve_id=%s, date_debut=%s, date_fin=%s",
            eleve_id,
            date_debut,
            date_fin,
        )
        return await self.__post(
            path=f"/E/{eleve_id}/emploidutemps.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data="
            + json.dumps(
                {
                    "dateDebut": date_debut,
                    "dateFin": date_fin,
                    "avecTrous": False,
                }
            ),
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_all_wallet_balances(self) -> JsonResponse:
        """Get all wallet balances for the account."""
        LOGGER.debug("get_all_wallet_balances")
        return await self.__post(
            path="/comptes/sansdetails.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_sondages(self) -> JsonResponse:
        """Get sondages."""
        LOGGER.debug("get_sondages")
        return await self.__post(
            path="/rdt/sondages.awp",
            params={"v": self.api_version},
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_formulaires(
        self, annee_forms: str, account_type: str, id_entity: str
    ) -> JsonResponse:
        """Get formulaires."""
        LOGGER.debug(
            "get_formulaires: annee_forms=%s, account_type=%s, id_entity=%s",
            annee_forms,
            account_type,
            id_entity,
        )
        payload = (
            'data={"anneeForms": "'
            + str(annee_forms)
            + '","typeEntity": "'
            + str(account_type)
            + '","idEntity":'
            + str(id_entity)
            + "}"
        )
        return await self.__post(
            path="/edforms.awp",
            params={"verbe": "list", "v": self.api_version},
            payload=payload,
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_classe(self, classe_id: str) -> None:
        """Get classe."""
        LOGGER.debug("get_classe: classe_id=%s", classe_id)
        json_resp = await self.__post(
            path=f"/Classes/{classe_id}/viedelaclasse.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data={}",
        )
        LOGGER.debug("get_classeV1: [%s]", json_resp)

        json_resp = await self.__post(
            path=f"/R/{classe_id}/viedelaclasse.awp",
            params={"verbe": "get", "v": self.api_version},
            payload="data={}",
        )
        LOGGER.debug("get_classeV2: [%s]", json_resp)

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def switch_account(self, target_id_login: int) -> JsonResponse:
        """Switch the API session context to a different account.

        When a parent account is linked to multiple establishments,
        the API token is scoped to the main account after login.
        This method calls renewtoken.awp to switch the session context
        to a different account (identified by its idLogin), allowing
        subsequent API calls to fetch data for children belonging
        to that account.

        :param target_id_login: the idLogin of the target account
        :return: the JSON response from the API
        """
        LOGGER.debug("switch_account: target_id_login=%s", target_id_login)
        if self._session is None:
            await self.login()

        session = self._require_session()
        response = await session.post(
            url=f"{self.server_endpoint}/renewtoken.awp",
            params={"verbe": "post", "v": self.api_version},
            data=f'data={{"idUser": {target_id_login}, "uuid": ""}}',
            timeout=ClientTimeout(total=120),
            allow_redirects=False,
        )
        json_resp = await response.json(content_type=None)
        new_token = response.headers.get("x-token")
        if not new_token:
            # Refus (403 / 550) : ne jamais écraser un token encore valide
            # par l'en-tête vide que renvoie l'API dans ce cas.
            message = ""
            if isinstance(json_resp, dict):
                message = str(json_resp.get("message") or "")
            raise EcoleDirecteException(
                path="/renewtoken.awp",
                params={"verbe": "post"},
                message=message.strip()
                or "Changement de compte refusé par l'API.",
            )

        self.token = new_token
        session.headers.update({"x-token": self.token})

        return cast(JsonResponse, json_resp)

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_all_espaces_travail(
        self,
        user_id: str | int,
        account_type: str | int = 1,
    ) -> JsonResponse:
        """Get workspaces (Mes espaces de travail).

        :param user_id: the user / eleve ID
        :param account_type: the account type (default: 1)
        :return: the JSON response from the API containing the list of workspaces
        """
        if str(account_type) not in ("1", "E", "P"):
            raise ValueError(
                f"Invalid account_type: {account_type}. Must be one of '1', 'E', or 'P'."
            )

        LOGGER.debug(
            "get_all_espaces_travail: account_type=%s, user_id=%s",
            account_type,
            user_id,
        )
        return await self.__post(
            path=f"/{account_type}/{user_id}/espacestravail.awp",
            params={
                "verbe": "get",
                "typeModule": "espaceTravail",
                "v": self.api_version,
            },
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_espace_travail(self, espace_id: str | int,
                                 user_id: str | int,
                                 account_type: str
                                 ) -> JsonResponse:
        """Get workspace (Mes espaces de travail).

        :param espace_id: the workspace ID
        :param user_id: the user / eleve ID
        :param account_type: the account type
        :return: the JSON response from the API containing the workspace
        """
        if str(account_type) not in ("1", "E", "P"):
            raise ValueError(
                f"Invalid account_type: {account_type}. Must be one of '1', 'E', or 'P'."
            )
        LOGGER.debug(
            "get_espaces_travail: espace_id=%s, user_id=%s, account_type=%s",
            espace_id,
            user_id,
            account_type,
        )
        return await self.__post(
            path=f"/{account_type}/{user_id}/espacestravail/{espace_id}.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
            },
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_activites_espace_travail(self, espace_id: str | int,
                                           user_id: str | int,
                                           account_type: str,
                                           ) -> JsonResponse:
        """Get activites for a workspace (Mes espaces de travail).

        :param espace_id: the workspace ID
        :param user_id: the user / eleve ID
        :param account_type: the account type
        :return: the JSON response from the API containing the workspace activities
        """
        if str(account_type) not in ("1", "E", "P"):
            raise ValueError(
                f"Invalid account_type: {account_type}. Must be one of '1', 'E', or 'P'."
            )
        LOGGER.debug(
            "get_activites_espace_travail: espace_id=%s, user_id=%s, account_type=%s",
            espace_id,
            user_id,
            account_type,
        )
        return await self.__post(
            path=f"/{account_type}/{user_id}/espacestravail/{espace_id}/activites.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
            },
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_details_cloudactivites_espace_travail(self, espace_id: str | int,
                                                        user_id: str | int,
                                                        account_type: str,
                                                        activityId: str,
                                                        ) -> JsonResponse:
        """Get details for a specific cloud activity in a workspace (Mes espaces de travail).

        :param espace_id: the workspace ID
        :param user_id: the user / eleve ID
        :param account_type: the account type
        :param activityId: the activity ID
        :return: the JSON response from the API containing the details of the specific cloud activity
        """
        if str(account_type) not in ("1", "E", "P"):
            raise ValueError(
                f"Invalid account_type: {account_type}. Must be one of '1', 'E', or 'P'."
            )
        LOGGER.debug(
            "get_details_cloudactivites_espace_travail: espace_id=%s, user_id=%s, account_type=%s, activityId=%s",
            espace_id,
            user_id,
            account_type,
            activityId
        )
        return await self.__post(
            path=f"/{account_type}/{user_id}/espacestravail/{espace_id}/{activityId}/cloudactivites.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
            },
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_postits(self, espace_id: str | int) -> JsonResponse:
        """Get post-its.

        :param espace_id: the workspace ID
        :return: the JSON response from the API containing the post-its
        """
        LOGGER.debug(
            "get_postits: espace_id=%s",
            espace_id,
        )
        return await self.__post(
            path=f"/W/{espace_id}/postits.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
            },
            payload="data={}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def get_menus(self, eleve_id: str | int) -> JsonResponse:
        """Get menus.

        :param eleve_id: the student ID
        :return: the JSON response from the API containing the menus
        """
        LOGGER.debug(
            "get_menus: eleve_id=%s",
            eleve_id,
        )
        return await self.__post(
            path="/menusRestaurationScolaire.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
            },
            payload="data={\"idEleve\": " + str(eleve_id) + "}",
        )

    @backoff.on_exception(
        backoff.expo,
        (LoginException, ServerDisconnectedError, ClientConnectorError),
        max_tries=2,
        on_backoff=relogin,
    )
    async def download_file(self, file_id: str | int, file_type: str) -> StreamReader:
        """Download a file.

        :param file_id: the file ID
        :param file_type: the type of the file
        :return: encoded file
        """
        LOGGER.debug(
            "download_file: file_id=%s file_type=%s",
            file_id,
            file_type
        )
        if self._session is None:
            await self.login()

        response = await self._require_session().post(
            url=f"{self.server_endpoint}/telechargement.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
                "fichierId": file_id,
                "leTypeDeFichier": file_type
            },
            data="data={ \"forceDownload\": 0, \"idEtab\": 0}",
            allow_redirects=False,
        )

        return response.content

    @staticmethod
    def _find_verbes(value: Any) -> list[str]:
        """Return every value stored under a ``verbe`` key, ignoring case."""
        found: list[str] = []
        if isinstance(value, Mapping):
            for key, item in value.items():
                if str(key).lower() == "verbe":
                    found.append(str(item))
                else:
                    found.extend(EDClient._find_verbes(item))
        elif isinstance(value, list):
            for item in value:
                found.extend(EDClient._find_verbes(item))
        return found

    @staticmethod
    def _payload_verbes(payload: Any | None) -> list[str]:
        """Return every ``verbe`` found in a payload, form fields included."""
        if payload is None:
            return []
        if isinstance(payload, Mapping):
            return EDClient._find_verbes(payload)
        if isinstance(payload, bytes | bytearray):
            candidate = bytes(payload).decode("utf-8", "replace")
        elif isinstance(payload, str):
            candidate = payload
        else:
            return ["<objet attendu>"]
        candidate = candidate.strip()

        verbes: list[str] = []
        form = parse_qs(candidate, keep_blank_values=True)
        for key, values in form.items():
            if key.lower() == "verbe":
                verbes.extend(values)
        raw_json = form.get("data", [candidate])[0]
        if raw_json.startswith("data="):
            raw_json = raw_json[len("data="):].strip()
        try:
            parsed: Any = json.loads(raw_json)
        except JSONDecodeError:
            if '"verbe"' in candidate.lower():
                verbes.append("<illisible>")
            return verbes
        if not isinstance(parsed, Mapping):
            return ["<objet attendu>"]
        verbes.extend(EDClient._find_verbes(parsed))
        return verbes

    def _enforce_read_only(
        self,
        params: Mapping[str, Any] | None,
        path: str,
        payload: Any | None = None,
    ) -> None:
        """Refuse toute requête non-GET quand le client est en lecture seule."""
        if not self.read_only:
            return
        normalized = posixpath.normpath("/" + unquote(path).lstrip("/")).lower()
        if normalized.startswith(_READ_ONLY_DENIED_PATH_PREFIXES):
            raise ReadOnlyViolation(
                path=path,
                message="Mode lecture seule : route d'authentification ou de "
                "transfert refusée.",
            )
        verbes = [
            str(value)
            for key, value in (params or {}).items()
            if str(key).lower() == "verbe"
        ]
        verbes.extend(self._payload_verbes(payload))
        for verbe in verbes:
            if verbe.lower() not in _READ_ONLY_VERBES:
                raise ReadOnlyViolation(
                    path=path,
                    message=f"Mode lecture seule : verbe '{verbe}' refusé.",
                )

    def _capture_tokens(self, response: ClientResponse) -> None:
        """Keep rotated X-Token / 2FA-Token headers in sync."""
        token = response.headers.get("x-token")
        if token:
            self.token = token
            if self._session is not None:
                self._session.headers["x-token"] = token
        token_2fa = response.headers.get("2FA-Token")
        if token_2fa:
            self.token_2fa = token_2fa
            if self._session is not None:
                self._session.headers["2FA-Token"] = token_2fa

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        payload: Any | None = None,
        base_url: str | None = None,
    ) -> Any:
        """Send an authenticated request and return the parsed JSON body."""
        if self.read_only and method.upper() != "POST":
            raise ReadOnlyViolation(
                path=path,
                message=f"Mode lecture seule : méthode '{method}' refusée.",
            )
        self._enforce_read_only(params, path, payload)
        if self._session is None:
            await self.login()

        response = await self._require_session().request(
            method,
            f"{base_url or self.server_endpoint}{path}",
            params=params,
            data=payload,
            timeout=ClientTimeout(total=self.timeout),
            allow_redirects=False,
        )
        result = await self.check_response(
            response=response,
            path=path,
            params=dict(params) if params is not None else None,
            payload=payload,
        )
        self._capture_tokens(response)
        return result

    async def download_bytes(
        self,
        file_id: str | int,
        file_type: str | None = None,
        *,
        extra_params: Mapping[str, Any] | None = None,
        max_bytes: int | None = None,
    ) -> DownloadedFile:
        """Download a file and return its content with metadata."""
        if self._session is None:
            await self.login()

        params: dict[str, Any] = {
            "verbe": "get",
            "v": self.api_version,
            "fichierId": str(file_id),
        }
        if file_type is not None:
            params["leTypeDeFichier"] = file_type
        if extra_params is not None:
            params.update(
                {
                    key: value
                    for key, value in extra_params.items()
                    if str(key).lower() not in {"verbe", "v"}
                }
            )
        # Toujours un GET, même si un appelant tente de surcharger le verbe.
        params["verbe"] = "get"
        params["v"] = self.api_version

        response = await self._require_session().post(
            url=f"{self.server_endpoint}/telechargement.awp",
            params=params,
            data='data={ "forceDownload": 0, "idEtab": 0}',
            timeout=ClientTimeout(total=self.timeout),
            allow_redirects=False,
        )
        self._capture_tokens(response)
        if response.status >= 400:
            await self.check_response(
                response=response, path="/telechargement.awp", params=params
            )
        if "application/json" in response.headers.get("Content-Type", ""):
            await self.check_response(
                response=response, path="/telechargement.awp", params=params
            )
            raise EcoleDirecteException(
                path="/telechargement.awp",
                message="Réponse JSON inattendue au lieu d'un fichier.",
            )

        length = response.headers.get("Content-Length")
        if (
            max_bytes is not None
            and isinstance(length, str)
            and length.isdigit()
            and int(length) > max_bytes
        ):
            response.release()
            raise EcoleDirecteException(
                path="/telechargement.awp",
                message=f"Fichier trop volumineux (> {max_bytes} octets).",
            )

        chunks: list[bytes] = []
        total = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                response.release()
                raise EcoleDirecteException(
                    path="/telechargement.awp",
                    message=f"Fichier trop volumineux (> {max_bytes} octets).",
                )
            chunks.append(chunk)

        disposition = response.headers.get("Content-Disposition", "")
        return DownloadedFile(
            content=b"".join(chunks),
            filename=_filename_from_disposition(disposition),
            content_type=response.headers.get("Content-Type"),
        )


@dataclass(slots=True)
class DownloadedFile:
    """A downloaded attachment."""

    content: bytes
    filename: str | None
    content_type: str | None


def _filename_from_disposition(value: str) -> str | None:
    """Extract a filename from a Content-Disposition header."""
    if not value:
        return None
    marker = "filename*="
    if marker in value:
        raw = value.split(marker, 1)[1].split(";", 1)[0].strip().strip('"')
        if "''" in raw:
            raw = raw.split("''", 1)[1]
        return unquote(raw)
    if "filename=" in value:
        return value.split("filename=", 1)[1].split(";", 1)[0].strip().strip('"')
    return None
