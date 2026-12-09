"""Tests for jupyterhub internal_ssl connections"""

import os
import pwd
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import pytest
from requests.exceptions import ConnectionError, SSLError

from jupyterhub.spawner import LocalProcessSpawner

from ..utils import AnyTimeoutError
from .test_api import add_user
from .utils import async_requests

ssl_enabled = True

# possible errors raised by ssl failures
SSL_ERROR = (SSLError, ConnectionError)

pytestmark = pytest.mark.ssl


async def wait_for_spawner(spawner, timeout=10):
    """Wait for an http server to show up

    polling at shorter intervals for early termination
    """
    deadline = time.monotonic() + timeout

    def wait():
        return spawner.server.wait_up(timeout=1, http=True)

    while time.monotonic() < deadline:
        status = await spawner.poll()
        assert status is None
        try:
            await wait()
        except AnyTimeoutError:
            continue
        else:
            break
    await wait()


async def test_connection_hub_wrong_certs(app):
    """Connecting to the internal hub url fails without correct certs"""
    with pytest.raises(SSL_ERROR):
        kwargs = {'verify': False}
        r = await async_requests.get(app.hub.url, **kwargs)
        r.raise_for_status()


async def test_connection_proxy_api_wrong_certs(app):
    """Connecting to the proxy api fails without correct certs"""
    with pytest.raises(SSL_ERROR):
        kwargs = {'verify': False}
        r = await async_requests.get(app.proxy.api_url, **kwargs)
        r.raise_for_status()


async def test_connection_notebook_wrong_certs(app):
    """Connecting to a notebook fails without correct certs"""
    with mock.patch.dict(
        app.config.LocalProcessSpawner,
        {'cmd': [sys.executable, '-m', 'jupyterhub.tests.mocksu']},
    ):
        user = add_user(app.db, app, name='foo')
        await user.spawn()
        await wait_for_spawner(user.spawner)
        spawner = user.spawner
        status = await spawner.poll()
        assert status is None

        with pytest.raises(SSL_ERROR):
            kwargs = {'verify': False}
            r = await async_requests.get(spawner.server.url, **kwargs)
            r.raise_for_status()


@pytest.mark.parametrize(
    "case, ok",
    [
        ("missing", True),
        ("exists", True),
        ("outside_home", False),
    ],
)
async def test_move_certs(tmp_path, case, ok):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    hub_dir = home / ".jupyterhub"
    certs_dir = home / ".jupyterhub" / "jupyterhub-certs"

    paths = {}
    expected = {}
    cert_src = tmp_path / "certs"
    cert_src.mkdir()
    for name in ("keyfile", "certfile", "cafile"):
        path = cert_src / name
        path.write_text(name)
        paths[name] = str(path)
        expected[name] = str(certs_dir / name)

    def mock_lstat(path):
        # assumes tests aren't run as root
        st_result = os.lstat(path)
        mock_lstat = mock.Mock()
        mock_lstat.st_uid = pw_user.pw_uid + 1
        mock.seal(mock_lstat)
        return mock_lstat

    contexts = []
    match case:
        case "missing":
            pass
        case "exists":
            certs_dir.mkdir(parents=True)
        case "outside_home":
            hub_dir.symlink_to(outside)
            contexts = [
                mock.patch("pathlib.Path.lstat", mock_lstat),
                pytest.raises(ValueError),
            ]
        case _:
            raise ValueError(f"Unexpected case: {case}")
    user = mock.Mock()
    pw_user = pwd.getpwuid(os.getuid())
    username = pw_user.pw_name
    user.name = username
    spawner = LocalProcessSpawner(user=user)
    # mock pwd
    mock_pw = mock.create_autospec(pw_user, instance=True)
    for attr in ("pw_uid", "pw_gid"):
        setattr(mock_pw, attr, getattr(pw_user, attr))
    mock_pw.pw_dir = str(home)
    mock.seal(mock_pw)
    with (
        mock.patch("pwd.getpwnam", return_value=mock_pw),
        mock.patch("os.chown", autospec=True) as mock_chown,
    ):
        with ExitStack() as stack:
            for context in contexts:
                stack.enter_context(context)
            moved = await spawner.move_certs(paths)
    if not ok:
        return

    for path in (
        hub_dir,
        certs_dir,
        certs_dir / "keyfile",
        certs_dir / "certfile",
        certs_dir / "cafile",
    ):
        mock_chown.assert_any_call(
            str(path), uid=pw_user.pw_uid, gid=pw_user.pw_gid, follow_symlinks=False
        )

    assert moved == expected
    for name, path in expected.items():
        path = Path(path)
        assert path.is_file()
        assert path.read_text() == path.name
