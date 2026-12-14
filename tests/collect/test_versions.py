from retina_telemetry.collect.versions import read_os_release


def write(tmp_path, contents):
    path = tmp_path / "artifact_info"
    path.write_text(contents, encoding="utf-8")
    return path


def test_reads_the_release_as_menders_inventory_reports_it(tmp_path):
    assert read_os_release(write(tmp_path, "artifact_name=owl-os-pi5-v0.20.0\n")) == "v0.20.0"


def test_a_dev_build_keeps_its_suffix(tmp_path):
    assert (
        read_os_release(write(tmp_path, "artifact_name=owl-os-pi5-v0.20.0-dev\n")) == "v0.20.0-dev"
    )


def test_spaces_and_other_lines_are_tolerated(tmp_path):
    contents = "# written by the image build\nartifact_name = owl-os-pi5-v0.19.0 \nother=1\n"
    assert read_os_release(write(tmp_path, contents)) == "v0.19.0"


def test_an_artifact_that_is_not_owl_os_is_reported_whole(tmp_path):
    assert read_os_release(write(tmp_path, "artifact_name=release-1\n")) == "release-1"


def test_a_missing_file_is_none(tmp_path):
    assert read_os_release(tmp_path / "absent") is None


def test_a_directory_in_its_place_is_none(tmp_path):
    """What Docker leaves behind when the host has no such file to mount."""
    assert read_os_release(tmp_path) is None


def test_a_file_without_the_key_is_none(tmp_path):
    assert read_os_release(write(tmp_path, "device_type=pi5-v3-arm64\n")) is None
    assert read_os_release(write(tmp_path, "")) is None


def test_bytes_that_are_not_text_are_none(tmp_path):
    path = tmp_path / "artifact_info"
    path.write_bytes(b"\xff\xfe\x00artifact_name")
    assert read_os_release(path) is None


def test_an_over_long_name_is_cut_to_the_specs_bound(tmp_path):
    assert len(read_os_release(write(tmp_path, f"artifact_name={'x' * 200}\n"))) == 64
