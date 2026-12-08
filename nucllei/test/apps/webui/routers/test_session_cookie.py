"""ログインの `token` cookie の寿命(`ENABLE_SIGNOUT_ON_CLOSE`)。

共用端末でサインアウトせずにブラウザを閉じると、次の人が前の人のまま入れてしまう
(北大病院 薬剤部の報告、2026-12-07)。`ENABLE_SIGNOUT_ON_CLOSE`(既定 True)なら
`token` cookie はセッション cookie(`Expires` / `Max-Age` 無し)、False なら token の
`exp` を `Expires` にする。token(JWT)自体の `exp` と `SESSION_IDLE_TIMEOUT` による
無操作の失効は、どちらでもサーバ側でそのまま効く(cookie の寿命だけの話)。

CORE 領域(認証)なので、発行経路ごとに固定する:

- 既定(True)の signin / signup / 信頼ヘッダの signin / 延命の再発行: `Expires` / `Max-Age` が無い
- False の signin / 延命の再発行: `Expires` = token の `exp`
- `/api/config` の `features.enable_signout_on_close` は未認証でも読める。admin の設定 API で
  切り替えられ、項目を省いた保存では変わらない
- 属性(httponly / samesite / secure)はどの経路でも signout の delete_cookie と同じ
- `token` cookie を書くのは `utils/auth.py` の `set_session_cookie()` だけ
  (LDAP・OAuth の callback はテストから通せないので、書き場所の一元化で縛る)
- token の `exp` は今までどおり付く(SESSION_IDLE_TIMEOUT 設定時)
"""

import re
from datetime import timedelta
from pathlib import Path

import pytest

from test.util.abstract_integration_test import AbstractPostgresTest

ACTIVITY_HEADER = "X-Nucllei-Activity"
TRUSTED_HEADER = "X-Trusted-Email"


def _token_set_cookie(response) -> str:
    for raw in response.headers.get_list("set-cookie"):
        if raw.startswith("token="):
            return raw
    raise AssertionError(f"token の Set-Cookie が無い: {response.headers}")


def _attributes(set_cookie: str) -> dict:
    attrs = {}
    for part in set_cookie.split(";")[1:]:
        name, _, value = part.strip().partition("=")
        attrs[name.lower()] = value.lower()
    return attrs


def _expires_epoch(set_cookie: str) -> int:
    from email.utils import parsedate_to_datetime

    return int(parsedate_to_datetime(_attributes(set_cookie)["expires"]).timestamp())


def _assert_session_cookie(set_cookie: str):
    attrs = _attributes(set_cookie)
    assert "expires" not in attrs, set_cookie
    assert "max-age" not in attrs, set_cookie
    assert "httponly" in attrs
    assert attrs.get("samesite") == "lax"
    assert attrs.get("path") == "/"
    assert "secure" not in attrs  # 既定(HTTP 配備)


class TestSessionCookie(AbstractPostgresTest):
    BASE_PATH = "/api/v1/auths"

    def setup_method(self):
        super().setup_method()
        from nucllei.main import app

        config = app.state.config
        self._saved = (
            config.SESSION_IDLE_TIMEOUT,
            config.ENABLE_SIGNUP,
            config.ENABLE_SIGNOUT_ON_CLOSE,
        )
        config.SESSION_IDLE_TIMEOUT = "20m"
        self.fast_api_client.cookies.clear()

    def teardown_method(self):
        from nucllei.main import app

        config = app.state.config
        (
            config.SESSION_IDLE_TIMEOUT,
            config.ENABLE_SIGNUP,
            config.ENABLE_SIGNOUT_ON_CLOSE,
        ) = self._saved
        self.fast_api_client.cookies.clear()
        super().teardown_method()

    def _create_user(self, email="nurse@hospital.example"):
        from nucllei.models.auths import Auths
        from nucllei.utils.auth import get_password_hash

        return Auths.insert_new_auth(
            email=email,
            password=get_password_hash("password"),
            name="看護師",
            profile_image_url="/user.png",
            role="user",
        )

    def test_signout_on_close_defaults_on_and_is_public(self):
        from nucllei.main import app

        assert app.state.config.ENABLE_SIGNOUT_ON_CLOSE is True
        response = self.fast_api_client.get("/api/config")  # 未認証
        assert response.status_code == 200, response.text
        assert response.json()["features"]["enable_signout_on_close"] is True

        app.state.config.ENABLE_SIGNOUT_ON_CLOSE = False
        response = self.fast_api_client.get("/api/config")
        assert response.json()["features"]["enable_signout_on_close"] is False

    def test_signin_with_flag_off_sets_expires_to_the_token_exp(self):
        from nucllei.main import app
        from nucllei.utils.auth import decode_token

        app.state.config.ENABLE_SIGNOUT_ON_CLOSE = False
        self._create_user()
        response = self.fast_api_client.post(
            self.create_url("/signin"),
            json={"email": "nurse@hospital.example", "password": "password"},
        )
        assert response.status_code == 200, response.text
        set_cookie = _token_set_cookie(response)
        token = set_cookie.split(";")[0][len("token=") :]
        assert _expires_epoch(set_cookie) == decode_token(token)["exp"]
        # 属性は ON と同じ(signout で消える)
        attrs = _attributes(set_cookie)
        assert "httponly" in attrs and attrs.get("samesite") == "lax"

    def test_renewal_with_flag_off_sets_expires_to_the_new_exp(self):
        from nucllei.main import app
        from nucllei.utils.auth import create_token, decode_token

        app.state.config.ENABLE_SIGNOUT_ON_CLOSE = False
        user = self._create_user()
        token = create_token(data={"id": user.id}, expires_delta=timedelta(minutes=5))
        self.fast_api_client.cookies.set("token", token)
        response = self.fast_api_client.get(
            self.create_url(""), headers={ACTIVITY_HEADER: "1"}
        )
        assert response.status_code == 200, response.text
        set_cookie = _token_set_cookie(response)
        new_token = set_cookie.split(";")[0][len("token=") :]
        assert _expires_epoch(set_cookie) == decode_token(new_token)["exp"]

    def test_flag_off_with_unlimited_sessions_has_no_expires(self):
        """`SESSION_IDLE_TIMEOUT=-1` で exp の無い token なら、OFF でも Expires は付かない。"""
        from nucllei.main import app

        app.state.config.ENABLE_SIGNOUT_ON_CLOSE = False
        app.state.config.SESSION_IDLE_TIMEOUT = "-1"
        self._create_user()
        response = self.fast_api_client.post(
            self.create_url("/signin"),
            json={"email": "nurse@hospital.example", "password": "password"},
        )
        assert response.status_code == 200, response.text
        assert "expires" not in _attributes(_token_set_cookie(response))

    def test_admin_config_toggles_the_flag(self):
        from nucllei.main import app
        from test.util.mock_user import mock_webui_user

        with mock_webui_user(id="admin-1", role="admin"):
            current = self.fast_api_client.get(self.create_url("/admin/config"))
            assert current.status_code == 200, current.text
            body = current.json()
            assert body["ENABLE_SIGNOUT_ON_CLOSE"] is True

            off = self.fast_api_client.post(
                self.create_url("/admin/config"),
                json={**body, "ENABLE_SIGNOUT_ON_CLOSE": False},
            )
            assert off.status_code == 200, off.text
            assert off.json()["ENABLE_SIGNOUT_ON_CLOSE"] is False
            assert app.state.config.ENABLE_SIGNOUT_ON_CLOSE is False

            # 項目を知らないクライアントの保存では変わらない
            legacy = {k: v for k, v in body.items() if k != "ENABLE_SIGNOUT_ON_CLOSE"}
            kept = self.fast_api_client.post(
                self.create_url("/admin/config"), json=legacy
            )
            assert kept.status_code == 200, kept.text
            assert app.state.config.ENABLE_SIGNOUT_ON_CLOSE is False

    def test_signin_issues_a_session_cookie(self):
        from nucllei.utils.auth import decode_token

        self._create_user()
        response = self.fast_api_client.post(
            self.create_url("/signin"),
            json={"email": "nurse@hospital.example", "password": "password"},
        )
        assert response.status_code == 200, response.text
        set_cookie = _token_set_cookie(response)
        _assert_session_cookie(set_cookie)

        # token 自体の期限(無操作の失効)は残る
        token = set_cookie.split(";")[0][len("token=") :]
        assert decode_token(token)["exp"] is not None
        assert response.json()["expires_at"] is not None

    def test_signup_issues_a_session_cookie(self):
        from nucllei.main import app

        app.state.config.ENABLE_SIGNUP = True
        response = self.fast_api_client.post(
            self.create_url("/signup"),
            json={
                "name": "事務",
                "email": "clerk@hospital.example",
                "password": "password",
            },
        )
        assert response.status_code == 200, response.text
        _assert_session_cookie(_token_set_cookie(response))

    def test_renewal_issues_a_session_cookie(self):
        from nucllei.utils.auth import create_token

        user = self._create_user()
        # 刻み(60 秒)より古い token → 操作ヘッダ付きで再発行される
        token = create_token(data={"id": user.id}, expires_delta=timedelta(minutes=5))
        self.fast_api_client.cookies.set("token", token)
        response = self.fast_api_client.get(
            self.create_url(""), headers={ACTIVITY_HEADER: "1"}
        )
        assert response.status_code == 200, response.text
        _assert_session_cookie(_token_set_cookie(response))

    def test_signout_deletes_with_the_same_attributes(self):
        self._create_user()
        signin = self.fast_api_client.post(
            self.create_url("/signin"),
            json={"email": "nurse@hospital.example", "password": "password"},
        )
        signout = self.fast_api_client.get(self.create_url("/signout"))
        assert signout.status_code == 200, signout.text

        issued = _attributes(_token_set_cookie(signin))
        deleted = _attributes(_token_set_cookie(signout))
        assert deleted.get("max-age") == "0"
        for name in ("httponly", "samesite", "secure", "path"):
            assert issued.get(name) == deleted.get(name), name


class TestTrustedHeaderSessionCookie(AbstractPostgresTest):
    BASE_PATH = "/api/v1/auths"

    @pytest.fixture(autouse=True)
    def _trusted_header(self, monkeypatch):
        import nucllei.routers.auths as auths_router
        import nucllei.utils.auth as auth_utils

        monkeypatch.setattr(
            auths_router, "WEBUI_AUTH_TRUSTED_EMAIL_HEADER", TRUSTED_HEADER
        )
        monkeypatch.setattr(
            auth_utils, "WEBUI_AUTH_TRUSTED_EMAIL_HEADER", TRUSTED_HEADER
        )
        config = self.fast_api_client.app.state.config
        saved = config.ENABLE_SIGNUP
        config.ENABLE_SIGNUP = True
        self.fast_api_client.cookies.clear()
        yield
        config.ENABLE_SIGNUP = saved
        self.fast_api_client.cookies.clear()

    def test_trusted_header_signin_issues_a_session_cookie(self):
        response = self.fast_api_client.post(
            self.create_url("/signin"),
            json={"email": "", "password": ""},
            headers={TRUSTED_HEADER: "doctor@hospital.example"},
        )
        assert response.status_code == 200, response.text
        _assert_session_cookie(_token_set_cookie(response))


def test_token_cookie_is_written_only_by_set_session_cookie():
    """`token` cookie の書き場所は `set_session_cookie()` の 1 箇所だけ。

    発行経路が増えたときに `Expires` 付きや属性違いの cookie を書く穴を作らないため。
    """
    root = Path(__file__).resolve().parents[4]  # nucllei/
    assert (root / "utils" / "auth.py").exists(), root
    offenders = []
    pattern = re.compile(r"""set_cookie\(\s*(key\s*=\s*)?["']token["']""")
    for path in root.rglob("*.py"):
        if "test" in path.relative_to(root).parts:
            continue
        text = path.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            offenders.append(f"{path.relative_to(root)}:{line}")
    assert len(offenders) == 1 and offenders[0].startswith("utils/auth.py:"), offenders
