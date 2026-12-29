import check_e2e_pins as pins


def test_baseline_selector_is_loaded_by_logical_pin_name():
    base_registry = {
        "suites": {
            "api": {
                "pins": [
                    {
                        "name": "platform-api-image-tag",
                        "source": {
                            "file": "argocd/config/regional-cluster/platform-api/values.yaml",
                            "key": "seaplane-api.app.image.tag",
                        },
                    }
                ]
            }
        }
    }
    current_pin = {
        "name": "platform-api-image-tag",
        "source": {
            "file": "argocd/config/regional-cluster/seaplane-api/values.yaml",
            "key": "seaplane-api.app.image.tag",
        },
    }

    assert pins.find_pin(base_registry, "api", current_pin["name"]) == base_registry[
        "suites"
    ]["api"]["pins"][0]


def test_registry_selector_change_triggers_baseline_comparison():
    pin = {
        "name": "platform-api-image-tag",
        "source": {"file": "argocd/config/regional-cluster/seaplane-api/values.yaml"},
    }

    assert pins.pin_changed(pin, {pins.REGISTRY_FILE_REL})


def test_custom_registry_path_is_used_for_base_lookup(monkeypatch):
    calls = []

    def fake_run(command, cwd=None, check=True):
        calls.append(command)
        return "suites: {}"

    monkeypatch.setattr(pins, "run", fake_run)
    pins.load_registry_at("base-sha", "ci/e2e-hooks/custom-registry.yaml")

    assert calls == [[
        "git",
        "show",
        "base-sha:ci/e2e-hooks/custom-registry.yaml",
    ]]


def test_default_registry_path_is_used_for_base_lookup(monkeypatch):
    calls = []

    def fake_run(command, cwd=None, check=True):
        calls.append(command)
        return "suites: {}"

    monkeypatch.setattr(pins, "run", fake_run)
    pins.load_registry_at("base-sha")

    assert calls == [["git", "show", f"base-sha:{pins.REGISTRY_FILE_REL}"]]


def test_custom_registry_selector_changes_are_detected():
    pin = {"name": "example", "source": {"file": "argocd/custom/values.yaml"}}

    assert pins.pin_changed(
        pin,
        {"ci/e2e-hooks/custom-registry.yaml"},
        "ci/e2e-hooks/custom-registry.yaml",
    )


def test_config_layers_trigger_pin_checks():
    for path in ("config/defaults.yaml", "argocd/config/rc/demo/values.yaml"):
        assert pins.pin_changed({"source": {"file": path}}, {"config/production/s2/us-east-1.yaml"})


def test_source_only_base_and_new_region(tmp_path, monkeypatch):
    """The base tree needs no tracked deploy files to compare a changed pin."""
    import shutil
    import subprocess

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    for rel in ("config", "argocd/config"):
        shutil.copytree(pins.REPO_ROOT / rel, tmp_path / rel)
    monkeypatch.setattr(pins, "REPO_ROOT", tmp_path)
    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("add", "config")
    git("commit", "-qm", "base")
    (tmp_path / "config/production/s2/eu-central-1.yaml").write_text("provision_mcs: {}\n")
    defaults = tmp_path / "config/defaults.yaml"
    data = pins.load_yaml(defaults)
    data["regional_cluster"]["zoa_lambda_image_tag"] = "new"
    defaults.write_text(pins.yaml.safe_dump(data))
    old = pins.rendered_inputs(tmp_path / "base", "HEAD") / "production"
    current = pins.rendered_inputs(tmp_path / "now") / "production"
    pin = {"source": {"file": "config/defaults.yaml", "key": "regional_cluster.zoa_lambda_image_tag"}}
    assert pins.previous_pin_value(pin, "HEAD", old / "us-east-1") not in (None, "new")
    assert pins.resolve_config_pin(pin, current / "us-east-1") == "new"
    assert (current / "eu-central-1").is_dir() and not (old / "eu-central-1").exists()
    assert not (tmp_path / "deploy").exists()
