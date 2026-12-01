from pathlib import Path

from kb.paths import extract_paths, file_state, majority_repo, normalize, to_mount

MAP = [(r"C:\Users\me\Documents\Workspace", "/host/root")]
MAC_MAP = [("/Users/me/Workspace", "/host/root")]


def test_to_mount_maps_case_insensitively():
    assert to_mount(r"c:\users\ME\Documents\Workspace\repo\a.py", MAP) == Path("/host/root", "repo", "a.py")
    assert to_mount(r"C:\Users\me\Documents\Workspace", MAP) == Path("/host/root")


def test_to_mount_maps_posix_host_paths():
    assert to_mount("/Users/me/Workspace/repo/src/a.py", MAC_MAP) == Path("/host/root", "repo", "src", "a.py")
    assert to_mount("/Users/me/Workspace/", MAC_MAP) == Path("/host/root")
    assert to_mount("/Users/me/Workspace2/a.py", MAC_MAP) is None
    assert to_mount("/Users/me/Workspace/a.py", MAP) is None
    assert to_mount(r"C:\Users\me\Documents\Workspace\a.py", MAC_MAP) is None


def test_to_mount_rejects_unmapped_and_prefix_lookalikes():
    assert to_mount(r"C:\Users\me\Documents\Workspace2\x.py", MAP) is None
    assert to_mount(r"D:\other\x.py", MAP) is None
    assert to_mount("relative/path.py", MAP) is None


def test_normalize_keeps_each_path_style():
    assert normalize("C:/a/b.py") == r"C:\a\b.py"
    assert normalize("/Users/me//repo/./a.py") == "/Users/me/repo/a.py"


def test_extract_paths_handles_strings_lists_and_dedup():
    args = {"path": r"C:\a\b.py", "paths": [r"C:\a\b.py", r"C:/a/c"], "pattern": r"C:\not\a\path?"}
    assert extract_paths(args) == [r"C:\a\b.py", r"C:\a\c"]
    assert extract_paths({"path": "/Users/me/repo/a.py", "paths": ["/", "rel/x"]}) == ["/Users/me/repo/a.py"]
    assert extract_paths({"command": r"Get-Content C:\a\b.py"}) == []
    assert extract_paths(None) == []


def test_majority_repo_and_file_state(tmp_path):
    for repo in ("alpha", "beta"):
        (tmp_path / repo / ".git").mkdir(parents=True)
        (tmp_path / repo / "x.py").write_text("x")
    alpha, beta = tmp_path / "alpha", tmp_path / "beta"
    assert majority_repo([str(alpha / "x.py"), str(alpha / "gone.py"), str(beta / "x.py")]) == "alpha"
    assert majority_repo([str(tmp_path / "x.py")]) is None
    assert file_state(str(alpha / "x.py"))[0] == "file"
    assert file_state(str(alpha / "gone.py")) == ("missing", None)
    assert file_state(str(alpha)) == ("dir", None)
    assert file_state("relative/x.py") == ("unmapped", None)


def test_dotdot_cannot_escape_the_mount():
    m = [("C:\\Users\\me\\Workspace", "/host/ws")]
    assert to_mount(r"C:\Users\me\Workspace\..\..\other", m) is None
    assert to_mount(r"C:\Users\me\Workspace\a\..\b", m).as_posix().endswith("/host/ws/b")


def test_unc_and_drive_root_mappings():
    m = [("C:\\", "/host/c"), (r"\\srv\share", "/host/u")]
    assert to_mount(r"C:\Users\x", m).as_posix().endswith("/host/c/Users/x")
    assert to_mount(r"\\srv\share\f.txt", m).as_posix().endswith("/host/u/f.txt")
