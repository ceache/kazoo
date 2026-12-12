from __future__ import annotations

import pytest

from kazoo.protocol import paths


class TestNormPath:
    def test_normpath(self) -> None:
        assert paths.normpath("/a/b") == "/a/b"

    def test_normpath_empty(self) -> None:
        assert paths.normpath("") == ""

    def test_normpath_unicode(self) -> None:
        assert paths.normpath("/\xe4/b") == "/\xe4/b"

    def test_normpath_dots(self) -> None:
        assert paths.normpath("/a./b../c") == "/a./b../c"

    def test_normpath_slash(self) -> None:
        assert paths.normpath("/") == "/"

    def test_normpath_multiple_slashes(self) -> None:
        assert paths.normpath("//") == "/"
        assert paths.normpath("//a/b") == "/a/b"
        assert paths.normpath("/a//b//") == "/a/b"
        assert paths.normpath("//a////b///c/") == "/a/b/c"

    def test_normpath_relative(self) -> None:
        with pytest.raises(ValueError):
            paths.normpath("./a/b")
        with pytest.raises(ValueError):
            paths.normpath("/a/../b")

    def test_normpath_trailing(self) -> None:
        assert paths.normpath("/", trailing=True) == "/"


class TestJoin:
    def test_join(self) -> None:
        assert paths.join("/a") == "/a"
        assert paths.join("/a", "b/") == "/a/b/"
        assert paths.join("/a", "b", "c") == "/a/b/c"

    def test_join_empty(self) -> None:
        assert paths.join("") == ""
        assert paths.join("", "a", "b") == "a/b"
        assert paths.join("/a", "", "b/", "c") == "/a/b/c"

    def test_join_absolute(self) -> None:
        assert paths.join("/a/b", "/c") == "/c"


class TestIsAbs:
    def test_isabs(self) -> None:
        assert paths.isabs("/") is True
        assert paths.isabs("/a") is True
        assert paths.isabs("/a//b/c") is True
        assert paths.isabs("//a/b") is True

    def test_isabs_false(self) -> None:
        assert paths.isabs("") is False
        assert paths.isabs("a/") is False
        assert paths.isabs("a/../") is False


class TestBaseName:
    def test_basename(self) -> None:
        assert paths.basename("") == ""
        assert paths.basename("/") == ""
        assert paths.basename("//a") == "a"
        assert paths.basename("//a/") == ""
        assert paths.basename("/a/b.//c..") == "c.."


class TestPrefixRoot:
    def test_prefix_root(self) -> None:
        assert paths._prefix_root("/a/", "b/c") == "/a/b/c"
        assert paths._prefix_root("/a/b", "c/d") == "/a/b/c/d"
        assert paths._prefix_root("/a", "/b/c") == "/a/b/c"
        assert paths._prefix_root("/a", "//b/c.") == "/a/b/c."

    def test_prefix_root_hidden_and_relative_dots(self) -> None:
        assert paths._prefix_root("", "/.hidden") == "/.hidden"
        assert paths._prefix_root("/app", "/.hidden") == "/app/.hidden"
        assert paths._prefix_root("/app", "/a/.hidden/b") == "/app/a/.hidden/b"
        assert paths._prefix_root("/.hidden", "/node") == "/.hidden/node"
        assert paths._prefix_root("", "/a./b../c") == "/a./b../c"
        assert paths._prefix_root("/app", "/a./b../c") == "/app/a./b../c"

        for bad_root, bad_path in (
            ("", "/."),
            ("", "/.."),
            ("", "/a/./b"),
            ("", "/a/../b"),
            ("/app", "/."),
            ("/app", "/.."),
            ("/app", "/a/../b"),
            ("/.", "/node"),
            ("/app/..", "/node"),
        ):
            with pytest.raises(ValueError, match="relative paths not allowed"):
                paths._prefix_root(bad_root, bad_path)

    def test_prefix_root_trailing_and_chroot_combinations(self) -> None:
        assert paths._prefix_root("", "/", trailing=False) == "/"
        assert paths._prefix_root("", "/", trailing=True) == "/"
        assert paths._prefix_root("", "/a/b/", trailing=False) == "/a/b"
        assert paths._prefix_root("", "/a/b/", trailing=True) == "/a/b/"
        assert paths._prefix_root("/app", "/", trailing=False) == "/app"
        assert paths._prefix_root("/app", "/", trailing=True) == "/app/"
        assert (
            paths._prefix_root("/app", "/a/b/", trailing=False) == "/app/a/b"
        )
        assert (
            paths._prefix_root("/app", "/a/b/", trailing=True) == "/app/a/b/"
        )
        assert paths._prefix_root("/app", "/a/b", trailing=False) == "/app/a/b"
        assert paths._prefix_root("/app", "/a/b", trailing=True) == "/app/a/b"

    @pytest.mark.parametrize(
        "root",
        ["", "/", "/app", "/app/", "//app", "/app/sub", "app", "/.hidden"],
    )
    @pytest.mark.parametrize(
        "path",
        [
            "",
            "/",
            "//",
            "/a",
            "/a/",
            "/a/b",
            "/a/b/",
            "/a//b/",
            "a/b",
            "a/b/",
            "/.hidden",
            "/.hidden/",
            "/a./b../c",
            "/.",
            "/..",
            "/a/../b",
        ],
    )
    @pytest.mark.parametrize("trailing", [False, True])
    def test_prefix_root_matches_reference_implementation(
        self, root: str, path: str, trailing: bool
    ) -> None:
        def reference() -> str:
            return paths.normpath(
                paths.join(paths._norm_root(root), path.lstrip("/")),
                trailing=trailing,
            )

        try:
            expected = reference()
        except ValueError:
            with pytest.raises(ValueError):
                paths._prefix_root(root, path, trailing=trailing)
        else:
            assert (
                paths._prefix_root(root, path, trailing=trailing) == expected
            )


class TestNormRoot:
    def test_norm_root(self) -> None:
        assert paths._norm_root("") == "/"
        assert paths._norm_root("/") == "/"
        assert paths._norm_root("//a") == "/a"
        assert paths._norm_root("//a./b") == "/a./b"


class TestUnchroot:
    def test_unchroot(self) -> None:
        assert paths.unchroot("", "/a/b") == "/a/b"
        assert paths.unchroot("/", "/a/b") == "/a/b"
        assert paths.unchroot("/", "/") == "/"
        assert paths.unchroot("///", "/a/b") == "/a/b"
        assert paths.unchroot("/app", "/app") == "/"
        assert paths.unchroot("/app", "/app/node") == "/node"
        assert paths.unchroot("/app/", "/app") == "/"
        assert paths.unchroot("/app/", "/app/node") == "/node"
        assert paths.unchroot("/app", "/app2/node") == "/app2/node"
        assert paths.unchroot("/app", "/app2") == "/app2"
        assert paths.unchroot("/app/", "/app2/node") == "/app2/node"
        assert paths.unchroot("/app", "/other/node") == "/other/node"
