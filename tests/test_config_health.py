"""A damaged config.yaml is named to the person and replaced only on reinstall."""
import pytest

from src import config_health


@pytest.mark.parametrize("content", [
    b"", b"# only a comment\n", b"cloud:\n  url: 'http", b"- one\n",
    b"\x00\xff\xfe" * 20,
])
def test_damaged_file_is_named_then_replaced_with_a_copy_kept(tmp_path, content):
    config, template = tmp_path / "config.yaml", tmp_path / "template.yaml"
    config.write_bytes(content)
    template.write_text("cloud:\n  enabled: true\n")

    assert str(config) in config_health.message(config)
    saved = config_health.repair(template, config)

    assert saved.read_bytes() == content
    assert config.read_text() == template.read_text()
    assert config_health.message(config) == ""


def test_good_or_missing_file_is_left_alone(tmp_path):
    config, template = tmp_path / "config.yaml", tmp_path / "template.yaml"
    template.write_text("cloud: {}\n")
    assert config_health.repair(template, config) is None
    assert not config.exists()

    config.write_text("observatory:\n  name: mine\n")
    assert config_health.repair(template, config) is None
    assert config.read_text() == "observatory:\n  name: mine\n"


def test_without_a_template_the_damaged_file_stays(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("")
    with pytest.raises(OSError):
        config_health.repair(tmp_path / "missing.yaml", config)
    assert config.exists()
