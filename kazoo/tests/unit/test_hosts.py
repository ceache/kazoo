from __future__ import annotations

import pytest

from kazoo.hosts import collect_hosts


class TestHosts:
    def test_ipv4(self) -> None:
        hosts, chroot = collect_hosts(
            "127.0.0.1:2181, 192.168.1.2:2181, \
                                       132.254.111.10:2181"
        )
        assert hosts == [
            ("127.0.0.1", 2181),
            ("192.168.1.2", 2181),
            ("132.254.111.10", 2181),
        ]
        assert chroot is None

        hosts, chroot = collect_hosts(
            ["127.0.0.1:2181", "192.168.1.2:2181", "132.254.111.10:2181"]
        )
        assert hosts == [
            ("127.0.0.1", 2181),
            ("192.168.1.2", 2181),
            ("132.254.111.10", 2181),
        ]
        assert chroot is None

    def test_ipv6(self) -> None:
        hosts, chroot = collect_hosts("[fe80::200:5aee:feaa:20a2]:2181")
        assert hosts == [("fe80::200:5aee:feaa:20a2", 2181)]
        assert chroot is None

        hosts, chroot = collect_hosts(["[fe80::200:5aee:feaa:20a2]:2181"])
        assert hosts == [("fe80::200:5aee:feaa:20a2", 2181)]
        assert chroot is None

        hosts, chroot = collect_hosts(
            ("127.0.0.1:2181", "192.168.1.2:2181", "/sub")
        )
        assert hosts == [("127.0.0.1", 2181), ("192.168.1.2", 2181)]
        assert chroot == "/sub"

        with pytest.raises(TypeError, match="hosts must be a str"):
            collect_hosts(b"127.0.0.1:2181")  # type: ignore[arg-type]

        with pytest.raises(TypeError, match="hosts must be a str"):
            collect_hosts(memoryview(b"127.0.0.1:2181"))  # type: ignore[arg-type]

    def test_hosts_list(self) -> None:
        hosts, chroot = collect_hosts("zk01:2181, zk02:2181, zk03:2181")
        expected1 = [("zk01", 2181), ("zk02", 2181), ("zk03", 2181)]
        assert hosts == expected1
        assert chroot is None

        hosts, chroot = collect_hosts(["zk01:2181", "zk02:2181", "zk03:2181"])
        assert hosts == expected1
        assert chroot is None

        expected2 = "/test"
        hosts, chroot = collect_hosts("zk01:2181, zk02:2181, zk03:2181/test")
        assert hosts == expected1
        assert chroot == expected2

        hosts, chroot = collect_hosts(
            ["zk01:2181", "zk02:2181", "zk03:2181", "/test"]
        )
        assert hosts == expected1
        assert chroot == expected2

    def test_strips_leading_whitespace_on_list_chroot(self) -> None:
        hosts, chroot = collect_hosts(["zk01:2181", " /chroot"])
        assert hosts == [("zk01", 2181)]
        assert chroot == "/chroot"

    def test_strips_whitespace_on_string_chroot(self) -> None:
        hosts, chroot = collect_hosts("zk01:2181/chroot ")
        assert hosts == [("zk01", 2181)]
        assert chroot == "/chroot"

        hosts2, chroot2 = collect_hosts("zk01:2181/ ")
        assert hosts2 == [("zk01", 2181)]
        assert chroot2 is None

        hosts3, chroot3 = collect_hosts(["zk01:2181", "/"])
        assert hosts3 == [("zk01", 2181)]
        assert chroot3 is None

        hosts4, chroot4 = collect_hosts(["zk01:2181", " / "])
        assert hosts4 == [("zk01", 2181)]
        assert chroot4 is None

    def test_default_port(self) -> None:
        hosts, chroot = collect_hosts("zk01, [::1]")
        assert hosts == [("zk01", 2181), ("::1", 2181)]
        assert chroot is None

    @pytest.mark.parametrize(
        "bad_hosts",
        [
            [],
            ["/chroot"],
            "",
            " ",
            "a:2181, ",
            "a:2181,",
            ",a:2181",
            [" "],
            ["a:2181", " "],
            ":2181",
            "a:",
            ["a:"],
            "[::1]:",
            "a:0",
            ["a:0"],
            "[::1]:0",
            "a:-1",
            "user@a:2181",
            "user:pass@a:2181",
            "@a:2181",
            "a:2181?foo=bar",
            "a:2181?",
            "a:2181#frag",
            "a:2181#",
            ["a:2181?foo=bar"],
            ["a:2181#frag"],
            ["user:pass@a:2181"],
            ["a:2181/chroot"],
            ["a:2181/foo", "b:2181"],
            ["/foo", "b:2181"],
            ["a:2181", "/foo", "/bar"],
            " /chroot",
            "[::1]extra:2181",
            "[::1]extra",
            "[::1]:+2181",
            "[::1]:21_81",
            "[::1",
            "local\nhost:2181",
            "local\rhost:2181",
            "local\thost:2181",
            "foo bar:2181",
            "127.0.0.1:+2181",
            "127.0.0.1:21_81",
            "127.0.0.1:\u0662\u0661\u0668\u0661",
            "a:b:2181",
        ],
    )
    def test_invalid_hosts_raise_value_error(
        self, bad_hosts: str | list[str]
    ) -> None:
        with pytest.raises(ValueError):
            collect_hosts(bad_hosts)
