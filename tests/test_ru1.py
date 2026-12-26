from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from scripts import runner_lifecycle as lifecycle

ROOT = Path(__file__).parents[1]
IDENTITY = lifecycle.ResourceIdentity("owner/test", "123", "4", "manual-123-4")


def test_ru1_bootstrap_contains_only_guest_shutdown() -> None:
    script = lifecycle.render_bootstrap(
        IDENTITY,
        None,
        IDENTITY.instance_key,
        datetime.now(UTC),
        ("url", "digest", "version"),
        dict.fromkeys(lifecycle.ROLES, "fixture"),
        product=None,
    )
    files = json.loads(base64.b64decode(script.split("b64decode('")[1].split("'")[0]))
    assert set(files) == {
        "/usr/local/sbin/bootstrap-actions-runner",
        "/etc/systemd/system/gup-emergency-self-destruct.timer",
        "/etc/systemd/system/gup-emergency-self-destruct.service",
    }
    assert (
        "systemctl --no-block poweroff"
        in files["/etc/systemd/system/gup-emergency-self-destruct.service"]
    )
    assert "api_key" not in str(files)


def test_ru1_does_not_repeat_unknown_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GITHUB_PUBLIC_TOKEN", "GITHUB_APP_TOKEN"):
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setenv("COMPUTE_PROVIDER", "ru1")
    args = lifecycle.build_parser().parse_args(
        ["provision", "--instance-key", IDENTITY.instance_key]
    )
    with (
        patch.object(lifecycle, "build_identity", return_value=IDENTITY),
        patch.object(lifecycle.AezaConfig, "from_environment") as aeza,
        patch.object(lifecycle, "resolve_runner_package", return_value=("url", "sha", "1")),
        patch.object(lifecycle, "create_jit_runner", return_value=("1", "fixture")) as jit,
        patch.object(
            lifecycle, "ru1_request", side_effect=lifecycle.TransientLifecycleError("timeout")
        ) as control,
        patch.object(lifecycle, "wait_for_runner_online") as wait,
    ):
        lifecycle.provision(args)
    aeza.assert_not_called()
    control.assert_called_once()
    assert control.call_args.args == (IDENTITY, "create")
    assert wait.call_count == jit.call_count == 4


def test_ru1_cleanup_is_independent_of_runner_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMPUTE_PROVIDER", "ru1")
    monkeypatch.delenv("GITHUB_APP_TOKEN", raising=False)
    args = lifecycle.build_parser().parse_args(["cleanup", "--instance-key", IDENTITY.instance_key])
    with (
        patch.object(lifecycle, "build_identity", return_value=IDENTITY),
        patch.object(lifecycle.AezaConfig, "from_environment") as aeza,
        patch.object(lifecycle, "ru1_request", return_value="deleted") as control,
        pytest.raises(lifecycle.LifecycleError, match="GitHub App token unavailable"),
    ):
        lifecycle.cleanup(args)
    control.assert_called_once_with(IDENTITY, "delete")
    aeza.assert_not_called()


def test_benchmark_never_advances_production() -> None:
    flow = yaml.safe_load((ROOT / ".github/workflows/process-game-release.yml").read_text())
    assert flow["concurrency"] == {"group": "process-game-release", "queue": "max"}
    jobs = flow["jobs"]
    for name in ("publish-wot-src", "publish-wot-gui-assets", "publish-wotstat-assets"):
        assert "inputs.benchmark != true" in jobs[name]["if"]
    for name in ("record-status", "notify"):
        assert "!inputs.benchmark" in jobs[name]["if"]
    assert "benchmark" not in jobs["cleanup"]["if"]
    assert "needs.record-status.result == 'success'" in jobs["deploy-status-page"]["if"]


def test_status_distinguishes_jwks_outage_from_bad_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("RU1_CONTROL_KEY", "RU1_KNOWN_HOSTS", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setenv("RU1_CONTROL_HOST", "192.0.2.1")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid/")
    with (
        patch("scripts.runner_lifecycle.urllib.request.urlopen") as urlopen,
        patch("scripts.runner_lifecycle.subprocess.run") as ssh,
    ):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"value":"fixture"}'
        ssh.return_value.returncode = 1
        ssh.return_value.stdout = "error:PyJWKClientConnectionError"
        with pytest.raises(lifecycle.TransientLifecycleError):
            lifecycle.ru1_request(IDENTITY, "status")
        ssh.return_value.stdout = "error:InvalidSignatureError"
        with pytest.raises(lifecycle.LifecycleError, match="InvalidSignatureError") as error:
            lifecycle.ru1_request(IDENTITY, "status")
        assert not isinstance(error.value, lifecycle.TransientLifecycleError)
