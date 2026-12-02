"""HOSTNET: the host's uplink, which every capture unit shares (2026-11-20).

`enp7s0: Link is Down` at 01:59:35Z took the box off the internet for 11.7
minutes, until a WiFi network was joined by hand. The digest printed the
dead air and two cleared breadth failures with no cause, and nothing said
the default route had moved to WiFi. The fixtures are the journal's own
lines from that night and from the 11-18 reboot.
"""

from __future__ import annotations

from datetime import UTC, datetime

from collector import health

NM_LINES = """\
2026-11-18T03:53:03+00:00 hyz NetworkManager[699]: <info>  [1794973983.1] manager: NetworkManager state is now CONNECTED_SITE
-- Boot 5f0c1d2e3a4b4c5d8e9f0a1b2c3d4e5f --
2026-11-18T03:54:38+00:00 hyz NetworkManager[699]: <info>  [1794974078.1] manager: NetworkManager state is now CONNECTING
2026-11-18T03:54:45+00:00 hyz NetworkManager[699]: <info>  [1794974085.1] manager: NetworkManager state is now CONNECTED_SITE
2026-11-18T03:54:45+00:00 hyz NetworkManager[699]: <info>  [1794974085.2] manager: NetworkManager state is now CONNECTED_GLOBAL
2026-11-20T01:58:12+00:00 hyz NetworkManager[699]: <info>  [1795139892.6930] device (wlp6s0): set-hw-addr: set MAC address to 3A:1B:DC:80:30:31 (scanning)
2026-11-20T01:59:41+00:00 hyz NetworkManager[699]: <info>  [1795139981.4763] manager: NetworkManager state is now CONNECTED_LOCAL
2026-11-20T02:10:47+00:00 hyz NetworkManager[699]: <info>  [1795140647.1774] manager: NetworkManager state is now CONNECTING
2026-11-20T02:11:22+00:00 hyz NetworkManager[699]: <info>  [1795140682.8] manager: NetworkManager state is now CONNECTED_SITE
2026-11-20T02:11:23+00:00 hyz NetworkManager[699]: <info>  [1795140683.1] manager: NetworkManager state is now CONNECTED_GLOBAL
"""

KERNEL_LINES = """\
2026-11-18T03:54:36+00:00 hyz kernel: r8169 0000:07:00.0 enp7s0: Link is Down
2026-11-18T03:54:38+00:00 hyz kernel: r8169 0000:07:00.0 enp7s0: Link is Up - 1Gbps/Full - flow control rx/tx
2026-11-20T01:59:35+00:00 hyz kernel: r8169 0000:07:00.0 enp7s0: Link is Down
2026-11-20T02:00:01+00:00 hyz kernel: audit: type=1100 something else entirely
"""

ROUTE = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "wlp6s0\t00000000\tFE01A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
    "enp7s0\t00000000\tFE01A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
    "cilium_host\t0000000A\t2B00000A\t0003\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
)


def _ts(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


NOW = _ts("2026-11-20T02:15:00")


def _hn(**kw) -> health.HostNet:
    base = dict(
        states=health.parse_nm_states(NM_LINES),
        links=health.parse_link_events(KERNEL_LINES),
        route_iface="wlp6s0",
        route_read=True,
        route_wifi=True,
    )
    base.update(kw)
    return health.HostNet(**base)


def test_only_state_transitions_are_parsed_and_a_boot_marks_the_next_one() -> None:
    states = health.parse_nm_states(NM_LINES)
    assert [s for _, s, _ in states] == [
        "CONNECTED_SITE",
        "CONNECTING",
        "CONNECTED_SITE",
        "CONNECTED_GLOBAL",
        "CONNECTED_LOCAL",
        "CONNECTING",
        "CONNECTED_SITE",
        "CONNECTED_GLOBAL",
    ]
    assert [b for _, _, b in states] == [False, True] + [False] * 6


def test_an_empty_journal_read_is_no_transition() -> None:
    # What journalctl prints to STDOUT when it found nothing (mistakes #99).
    assert health.parse_nm_states("-- No entries --\n") == []
    assert health.net_episodes([]) == []


def test_the_link_loss_is_one_episode_from_the_first_non_online_state_to_global() -> None:
    eps = health.net_episodes(health.parse_nm_states(NM_LINES))
    assert eps[1] == health.NetEpisode(
        _ts("2026-11-20T01:59:41"), _ts("2026-11-20T02:11:23"), "CONNECTED_LOCAL", False
    )


def test_a_span_holding_a_boot_boundary_is_marked_a_reboot() -> None:
    eps = health.net_episodes(health.parse_nm_states(NM_LINES))
    assert len(eps) == 2 and eps[0].reboot and eps[0].state == "CONNECTED_SITE"


def test_a_window_opening_on_global_is_the_end_of_an_episode_it_does_not_hold() -> None:
    eps = health.net_episodes([(100.0, "CONNECTED_GLOBAL", False)])
    assert eps == [health.NetEpisode(None, 100.0, "state before the window unread", False)]


def test_an_episode_with_no_global_after_it_is_still_open() -> None:
    eps = health.net_episodes([(100.0, "CONNECTED_LOCAL", False), (200.0, "CONNECTING", False)])
    assert eps == [health.NetEpisode(100.0, None, "CONNECTED_LOCAL", False)]


def test_kernel_link_lines_are_parsed_with_interface_and_direction() -> None:
    evs = health.parse_link_events(KERNEL_LINES)
    assert [(e.iface, e.up) for e in evs] == [
        ("enp7s0", False),
        ("enp7s0", True),
        ("enp7s0", False),
    ]


def test_the_default_route_is_the_lowest_metric_one_and_none_when_absent() -> None:
    assert health.parse_default_route(ROUTE) == "enp7s0"
    assert health.parse_default_route(ROUTE.replace("\t100\t", "\t700\t")) == "wlp6s0"
    assert health.parse_default_route(ROUTE.splitlines()[0] + "\n") is None


def test_the_line_names_the_episode_the_dead_link_and_the_wifi_route() -> None:
    line = health.host_net_line(_hn(), NOW, window_h=72)
    assert line == (
        "72h: 2 offline episode(s), 13.4 min: "
        "11-18 03:53:03Z..11-18 03:54:45Z (1.7 min, across a REBOOT, CONNECTED_SITE); "
        "11-20 01:59:41Z..11-20 02:11:23Z (11.7 min, CONNECTED_LOCAL)"
        " | link: enp7s0 2 link-down(s), DOWN since 11-20 01:59:35Z"
        " | default route via wlp6s0 (WIFI)"
    )


def test_every_term_of_the_reading_moves_the_line() -> None:
    base = health.host_net_line(_hn(), NOW)
    variants = [
        _hn(states=None),
        _hn(states=[]),
        _hn(states=health.parse_nm_states(NM_LINES)[:-1]),
        _hn(links=None),
        _hn(links=[]),
        _hn(links=health.parse_link_events(KERNEL_LINES)[:2]),
        _hn(route_iface="enp7s0"),
        _hn(route_iface=None),
        _hn(route_read=False),
        _hn(route_wifi=False),
        _hn(route_wifi=None),
    ]
    lines = [health.host_net_line(v, NOW) for v in variants]
    assert base not in lines and len(set(lines)) == len(lines)


def test_unread_is_never_rendered_as_quiet() -> None:
    line = health.host_net_line(_hn(states=None, links=None, route_read=False), NOW)
    assert line == (
        "24h: NetworkManager journal UNREAD (no claim about the uplink)"
        " | link: kernel journal UNREAD | default route unread"
    )
    quiet = health.host_net_line(_hn(states=[], links=[], route_wifi=False), NOW)
    assert (
        quiet
        == "24h: 0 offline episode(s) | link: no link event | default route via wlp6s0 (wired)"
    )


def test_open_and_pre_window_episodes_are_printed_as_bounds() -> None:
    still = health.host_net_line(_hn(states=health.parse_nm_states(NM_LINES)[4:5]), NOW)
    assert "11-20 01:59:41Z.. STILL OFFLINE (15.3 min so far, CONNECTED_LOCAL)" in still
    before = health.host_net_line(_hn(states=health.parse_nm_states(NM_LINES)[-1:]), NOW)
    assert "..11-20 02:11:23Z (>= 1436.4 min, began before the window)" in before


def test_the_live_reader_never_raises_and_the_digest_prints_the_line(capsys, monkeypatch) -> None:
    real = health.read_hostnet(sys_net="/nonexistent")
    assert real.route_read  # /proc/net/route exists on every Linux box
    monkeypatch.setattr(health, "read_hostnet", lambda: _hn())
    monkeypatch.setattr(health, "read_kernel_oom_window", lambda: None)
    health.main()
    out = capsys.readouterr().out
    assert "HOSTNET    (host)" in out and "default route via wlp6s0 (WIFI)" in out


# --- roams (mistakes #221): the journal's own lines from 11-20 16:25-16:33Z.
ROAM_KERNEL = """\
2026-11-20T16:25:37+00:00 hyz kernel: wlp6s0: disconnect from AP a8:40:f8:6f:f5:9c for new auth to a8:40:f8:6f:f5:98
2026-11-20T16:25:37+00:00 hyz kernel: wlp6s0: authenticate with a8:40:f8:6f:f5:98 (local address=dc:56:7b:84:35:87)
2026-11-20T16:26:22+00:00 hyz kernel: wlp6s0: deauthenticating from a8:40:f8:6f:f5:98 by local choice (Reason: 3=DEAUTH_LEAVING)
2026-11-20T16:31:42+00:00 hyz kernel: wlp6s0: disconnect from AP a8:40:f8:6f:f5:98 for new auth to a8:40:f8:6f:f5:9c
2026-11-20T16:32:26+00:00 hyz kernel: wlp6s0: disconnect from AP a8:40:f8:6f:f5:9c for new auth to a8:40:f8:6f:f5:98
"""
ROAM_NM = """\
2026-11-20T16:26:22+00:00 hyz NetworkManager[699]: <info>  [1795191982.1] manager: NetworkManager state is now CONNECTED_LOCAL
2026-11-20T16:26:37+00:00 hyz NetworkManager[699]: <info>  [1795191997.0] manager: NetworkManager state is now CONNECTED_GLOBAL
"""
ROAM_NOW = _ts("2026-11-20T16:40:00")


def _roam_hn(**kw) -> health.HostNet:
    base = dict(
        states=health.parse_nm_states(ROAM_NM),
        links=[],
        roams=health.parse_roam_events(ROAM_KERNEL),
    )
    base.update(kw)
    return _hn(**base)


def test_roam_lines_are_parsed_and_the_local_deauth_is_not_one() -> None:
    roams = health.parse_roam_events(ROAM_KERNEL)
    assert [(r.iface, r.dst[-2:]) for r in roams] == [
        ("wlp6s0", "98"),
        ("wlp6s0", "9c"),
        ("wlp6s0", "98"),
    ]
    assert roams[0].ts == _ts("2026-11-20T16:25:37")
    assert health.parse_roam_events("-- No entries --\n") == []


def test_an_episode_is_charged_from_the_roam_that_led_it() -> None:
    line = health.host_net_line(_roam_hn(), ROAM_NOW)
    # NM saw 15 s; the path had no lease from the roam 45 s before that.
    assert "no path from a roam 45 s earlier = 1.0 min" in line
    assert "0.2 min by NetworkManager's state, 1.0 min from the roams" in line
    assert (
        "3 wifi roam(s), 1 followed by an offline episode "
        "(1 of 2 onto a8:40:f8:6f:f5:98, 0 of 1 onto a8:40:f8:6f:f5:9c)"
    ) in line


def test_a_roam_outside_the_lead_or_after_the_start_charges_nothing() -> None:
    start = _ts("2026-11-20T16:26:22")
    mk = lambda dt: [health.RoamEvent(start + dt, "wlp6s0", "a", "b")]  # noqa: E731
    assert health.roam_before(mk(-health.ROAM_LEAD_S - 1), start) is None
    assert health.roam_before(mk(1), start) is None
    assert health.roam_before(mk(-health.ROAM_LEAD_S), start) is not None
    quiet = health.host_net_line(_roam_hn(roams=mk(-600)), ROAM_NOW)
    assert "no path from a roam" not in quiet and "from the roams" not in quiet
    assert "1 wifi roam(s), 0 followed by an offline episode (0 of 1 onto b)" in quiet


def test_no_roam_leaves_the_line_as_it_was() -> None:
    assert "roam" not in health.host_net_line(_hn(), NOW)
    assert "roam" not in health.host_net_line(_hn(roams=[]), NOW)


def test_the_no_path_spans_open_at_the_roam_and_close_at_the_new_lease() -> None:
    spans = health.net_dead_spans(_roam_hn(), ROAM_NOW)
    assert spans == [(_ts("2026-11-20T16:25:37"), _ts("2026-11-20T16:26:37"))]
    # Without the roam the span is NetworkManager's own.
    assert health.net_dead_spans(_roam_hn(roams=[]), ROAM_NOW) == [
        (_ts("2026-11-20T16:26:22"), _ts("2026-11-20T16:26:37"))
    ]


def test_an_unread_manager_journal_is_no_cross_reading() -> None:
    assert health._flow_net(_hn(states=None), NOW) is None
    assert health._flow_net(_hn(), NOW) == health.net_dead_spans(_hn(), NOW)


# --- probe episodes (2026-11-25): NM's own lines from the wired route, where
# seven CONNECTED_SITE spans in 36 h sat inside periods the stream received
# straight through (`rx_gap` 0.28-0.81 s).
PROBE_NM = """\
2026-11-24T17:22:08+00:00 hyz NetworkManager[699]: <info>  [1795540928.1] manager: NetworkManager state is now CONNECTED_SITE
2026-11-24T17:22:59+00:00 hyz NetworkManager[699]: <info>  [1795540979.1] manager: NetworkManager state is now CONNECTED_GLOBAL
2026-11-24T23:53:45+00:00 hyz NetworkManager[699]: <info>  [1795564425.1] manager: NetworkManager state is now CONNECTED_SITE
2026-11-24T23:54:12+00:00 hyz NetworkManager[699]: <info>  [1795564452.1] manager: NetworkManager state is now CONNECTED_GLOBAL
"""
PROBE_NOW = _ts("2026-11-25T02:15:00")
A1, B1 = _ts("2026-11-24T17:22:08"), _ts("2026-11-24T17:22:59")
A2, B2 = _ts("2026-11-24T23:53:45"), _ts("2026-11-24T23:54:12")
# The second episode straddles a stats line (23:53:59Z), as it did.
PROBE_RX = (
    (_ts("2026-11-24T17:18:47"), _ts("2026-11-24T17:23:58"), 0.30),
    (_ts("2026-11-24T23:48:46"), _ts("2026-11-24T23:53:59"), 0.38),
    (_ts("2026-11-24T23:53:59"), _ts("2026-11-24T23:59:12"), 0.81),
)


def _probe_hn(**kw) -> health.HostNet:
    base = dict(
        states=health.parse_nm_states(PROBE_NM), links=[], route_iface="enp7s0", route_wifi=False
    )
    base.update(kw)
    return _hn(**base)


def test_an_episode_the_stream_received_through_is_the_probe_not_the_path() -> None:
    line = health.host_net_line(_probe_hn(), PROBE_NOW, rx_periods=PROBE_RX)
    assert line.startswith(
        "24h: 2 offline episode(s), 1.3 min -- 2 of them (1.3 min) with the stream receiving "
        "throughout: NetworkManager's connectivity probe, not the path (longest silence "
        "0.81 s in the one at 11-24 23:53:45Z, newest 11-24 23:53:45Z) | link: "
    )
    assert health.net_dead_spans(_probe_hn(), PROBE_NOW, rx_periods=PROBE_RX) == []
    assert health._flow_net(_probe_hn(), PROBE_NOW, PROBE_RX) == []


def test_probe_episodes_are_counted_and_only_the_rest_are_listed() -> None:
    # 2026-11-26 02:15Z: fifteen probe episodes printed in full, 2.4k characters
    # of non-outages. Only the first episode is covered by the stream's series
    # here, so the second is the one the row must still spell out.
    line = health.host_net_line(_probe_hn(), PROBE_NOW, rx_periods=PROBE_RX[:1])
    assert line.startswith(
        "24h: 2 offline episode(s), 1.3 min -- 1 of them (0.8 min) with the stream receiving "
        "throughout: NetworkManager's connectivity probe, not the path (longest silence "
        "0.30 s in the one at 11-24 17:22:08Z, newest 11-24 17:22:08Z) -- the rest: "
        "11-24 23:53:45Z..11-24 23:54:12Z (0.5 min, CONNECTED_SITE) | link: "
    )
    assert "17:22:59Z" not in line


def test_without_the_streams_series_the_line_and_the_spans_are_networkmanagers() -> None:
    for rx in (None, ()):
        line = health.host_net_line(_probe_hn(), PROBE_NOW, rx_periods=rx)
        assert "stream receiv" not in line and "2 offline episode(s), 1.3 min: " in line
        assert health.net_dead_spans(_probe_hn(), PROBE_NOW, rx_periods=rx) == [(A1, B1), (A2, B2)]


def test_a_silence_at_the_bar_or_as_long_as_the_episode_proves_nothing() -> None:
    gap = health.episode_alive_gap
    per = lambda g: ((A1 - 200, B1 + 60, g),)  # noqa: E731
    assert gap(per(1.99), A1, B1) == 1.99
    assert gap(per(health.HOSTNET_ALIVE_GAP_S), A1, B1) is None
    assert gap(per(11.08), A1, B1) is None  # the 19:52Z gateway blink's reading
    # A 1.5 s episode beside a 1.5 s silence may be the same 1.5 s.
    assert gap(per(1.5), A1, A1 + 1.5) is None and gap(per(1.4), A1, A1 + 1.5) == 1.4


def test_a_span_not_wholly_inside_measured_periods_proves_nothing() -> None:
    gap = health.episode_alive_gap
    assert gap(((A1 + 1, B1 + 60, 0.3),), A1, B1) is None  # opens after the start
    assert gap(((A1 - 200, B1 - 1, 0.3),), A1, B1) is None  # closes before the end
    hole = ((A2 - 200, A2 + 5, 0.3), (A2 + 6, B2 + 60, 0.3))
    assert gap(hole, A2, B2) is None  # a restart between two periods
    assert gap(((A2 - 200, A2 + 5, 0.3), (A2 + 5, B2 + 60, 0.3)), A2, B2) == 0.3
    assert gap(None, A1, B1) is None and gap((), A1, B1) is None


def test_a_roam_led_episode_is_read_from_the_roam_and_a_reboot_never_alive() -> None:
    # The stream was silent from the roam: a period covering only NM's 15 s
    # cannot clear it, and one covering the roam carries the silence.
    a, b = _ts("2026-11-20T16:26:22"), _ts("2026-11-20T16:26:37")
    short = ((a - 5, b + 60, 0.3),)
    assert "stream receiv" not in health.host_net_line(_roam_hn(), ROAM_NOW, rx_periods=short)
    assert health.net_dead_spans(_roam_hn(), ROAM_NOW, rx_periods=short) == [(a - 45, b)]
    wide = ((a - 200, b + 60, 0.3),)
    assert "stream receiv" in health.host_net_line(_roam_hn(), ROAM_NOW, rx_periods=wide)
    reboot = ((_ts("2026-11-18T03:50:00"), _ts("2026-11-18T03:56:00"), 0.3),)
    line = health.host_net_line(_hn(), NOW, window_h=72, rx_periods=reboot)
    assert "across a REBOOT" in line and "stream receiv" not in line


def test_an_open_episode_is_never_called_alive() -> None:
    hn = _probe_hn(states=health.parse_nm_states(PROBE_NM)[:1])
    rx = ((A1 - 200, PROBE_NOW + 1, 0.3),)
    line = health.host_net_line(hn, PROBE_NOW, rx_periods=rx)
    assert "STILL OFFLINE" in line and "stream receiv" not in line
    assert health.net_dead_spans(hn, PROBE_NOW, rx_periods=rx) == [(A1, PROBE_NOW)]


def test_the_digest_hands_one_stream_reading_to_hostnet_streamflow_and_streamrx() -> None:
    import inspect

    src = inspect.getsource(health.main)
    assert src.count("read_stream_rx()") == 1
    call = src[src.index("host_net_line(") : src.index("HOSTNET")]
    assert "hostnet," in call and "rx_periods=rx_periods," in call
    # ... and one timeout reading and one `net=` series to HOSTNET and to the
    # rows that own them (STREAMPING, HOSTTCP): two reads would be two windows.
    assert "whole_minutes=whole_minutes," in call and "net_samples=net_samples," in call
    assert src.count("read_stream_ping(") == 1 and src.count("read_net_series(") == 1
    assert "stream_ping_line(stream_ping)" in src and "host_tcp_line(net_samples)" in src
    assert "_flow_net(hostnet, now.timestamp(), rx_periods)" in src
    assert health.rx_periods_of("unreadable") is None and health.rx_periods_of(None) is None


# --- association losses (2026-11-26): NetworkManager's own lines from 12:46Z,
# when the WiFi leg dropped off its access point while the default route was
# wired and every stream connection went silent for 18.7 s.
ASSOC_NM = """\
2026-11-26T12:46:15+00:00 hyz NetworkManager[703]: <info>  [1795697175.1193] dhcp4 (wlp6s0): state changed no lease
2026-11-26T12:46:15+00:00 hyz NetworkManager[703]: <info>  [1795697175.2256] device (wlp6s0): supplicant interface state: completed -> disconnected
2026-11-26T12:46:15+00:00 hyz NetworkManager[703]: <info>  [1795697175.2262] device (p2p-dev-wlp6s0): supplicant management interface state: completed -> disconnected
2026-11-26T12:46:15+00:00 hyz NetworkManager[703]: <info>  [1795697175.3187] device (wlp6s0): supplicant interface state: disconnected -> scanning
2026-11-26T12:46:21+00:00 hyz NetworkManager[703]: <info>  [1795697181.7696] device (wlp6s0): supplicant interface state: 4way_handshake -> completed
"""
ASSOC_NOW = _ts("2026-11-26T14:15:00")
ASSOC_TS = _ts("2026-11-26T12:46:15")
ASSOC_RX = (
    (_ts("2026-11-26T12:37:50"), _ts("2026-11-26T12:42:57"), 0.31),
    (_ts("2026-11-26T12:42:57"), _ts("2026-11-26T12:48:02"), 18.7),
    (_ts("2026-11-26T12:48:02"), _ts("2026-11-26T12:53:09"), 0.28),
)


def _assoc_hn(**kw) -> health.HostNet:
    base = dict(
        states=[],
        links=[],
        route_iface="enp7s0",
        route_wifi=False,
        assoc_losses=health.parse_assoc_losses(ASSOC_NM),
    )
    base.update(kw)
    return _hn(**base)


def test_an_association_loss_is_parsed_once_and_a_reassociation_is_not_one() -> None:
    assert health.parse_assoc_losses(ASSOC_NM) == [(ASSOC_TS, "wlp6s0")]
    assert health.parse_assoc_losses("-- No entries --\n") == []
    # A roam leaves `completed` for `authenticating`, never `disconnected`.
    roam = ASSOC_NM.replace("completed -> disconnected", "completed -> authenticating")
    assert health.parse_assoc_losses(roam) == []


def test_a_loss_beside_a_whole_path_silence_on_the_wired_route_is_named() -> None:
    line = health.host_net_line(_assoc_hn(), ASSOC_NOW, rx_periods=ASSOC_RX)
    assert (
        "1 wifi association loss(es) (not roams), 1 with every stream connection silent "
        "4 s or more in the same period (11-26 12:46:15Z 18.7 s)"
    ) in line
    assert "the default route is WIRED" in line and "not the WiFi leg" in line
    # On the WiFi route the loss IS the path: no shared-gear reading.
    wifi = health.host_net_line(_assoc_hn(route_wifi=True), ASSOC_NOW, rx_periods=ASSOC_RX)
    assert "18.7 s" in wifi and "WIRED" not in wifi


def test_a_loss_the_stream_received_through_charges_nothing() -> None:
    quiet = tuple((a, b, 0.4) for a, b, _ in ASSOC_RX)
    line = health.host_net_line(_assoc_hn(), ASSOC_NOW, rx_periods=quiet)
    assert "1 wifi association loss(es) (not roams), 0 beside a stream silence" in line
    assert "WIRED" not in line
    # The silence has to be NEAR the loss: the same 18.7 s an hour away is not it.
    far = tuple((a + 3600, b + 3600, g) for a, b, g in ASSOC_RX)
    assert "0 beside" in health.host_net_line(_assoc_hn(), ASSOC_NOW, rx_periods=far)
    # A silence in the period that ENDED just before the loss still counts
    # inside the margin, and stops counting past it.
    edge = ((ASSOC_TS - 300, ASSOC_TS - health.ASSOC_LOSS_NEAR_S, 9.0),)
    assert "9.0 s" in health.host_net_line(_assoc_hn(), ASSOC_NOW, rx_periods=edge)
    past = ((ASSOC_TS - 300, ASSOC_TS - health.ASSOC_LOSS_NEAR_S - 1, 9.0),)
    assert "0 beside" in health.host_net_line(_assoc_hn(), ASSOC_NOW, rx_periods=past)


def test_no_rx_series_counts_the_loss_and_claims_nothing() -> None:
    line = health.host_net_line(_assoc_hn(), ASSOC_NOW)
    assert "1 wifi association loss(es) (not roams), stream silences unread" in line
    assert "association" not in health.host_net_line(_assoc_hn(assoc_losses=[]), ASSOC_NOW)
    assert "association" not in health.host_net_line(_assoc_hn(assoc_losses=None), ASSOC_NOW)


# --- the leg that lost its address and the leg that lost its routes
# (2026-12-02): the journal's own lines from 12-01 17:45Z..22:05Z. `34:5A:..`
# is enp7s0 and `DC:56:..` is wlp6s0 -- the box's two interfaces answering
# NetworkManager's conflict probe for each other.
LEASE_NM = """\
2026-11-24T09:25:06+00:00 hyz NetworkManager[703]: <info>  [1795512306.5120] device (wlp6s0): conflict detected for IP address 192.168.254.202 with host 16:4A:95:2D:8F:9F
2026-12-01T17:45:40+00:00 hyz NetworkManager[699]: <info>  [1796147140.8675] device (wlp6s0): state change: activated -> failed (reason 'ip-config-unavailable', managed-type: 'full')
2026-12-01T17:45:47+00:00 hyz NetworkManager[699]: <info>  [1796147147.6909] device (wlp6s0): conflict detected for IP address 192.168.1.201 with host 34:5A:60:CE:BC:3A
2026-12-01T18:01:18+00:00 hyz NetworkManager[699]: <info>  [1796148078.7401] device (enp7s0): conflict detected for IP address 192.168.1.64 with host DC:56:7B:84:35:87
2026-12-01T18:01:31+00:00 hyz NetworkManager[699]: <info>  [1796148091.8855] policy: set 'Wired connection 2' (enp7s0) as default for IPv4 routing and DNS
2026-12-01T18:02:01+00:00 hyz NetworkManager[699]: <info>  [1796148121.8645] device (wlp6s0): state change: activated -> failed (reason 'ip-config-unavailable', managed-type: 'full')
2026-12-01T18:02:01+00:00 hyz NetworkManager[699]: <info>  [1796148121.9600] device (wlp6s0): state change: failed -> disconnected (reason 'none', managed-type: 'full')
2026-12-01T18:02:17+00:00 hyz NetworkManager[699]: <info>  [1796148137.1978] dhcp4 (wlp6s0): state changed new lease, address=192.168.1.201, acd pending
2026-12-01T22:05:14+00:00 hyz NetworkManager[699]: <info>  [1796162714.0055] device (enp7s0): conflict detected for IP address 192.168.1.64 with host DC:56:7B:84:35:87
"""
LEASE_NOW = _ts("2026-12-02T08:20:00")
OWN_MACS = {"34:5A:60:CE:BC:3A": "enp7s0", "DC:56:7B:84:35:87": "wlp6s0"}
#: The stream's whole-path timeout minute beside the 18:02:01Z loss (its 28
#: timeout lines landed 18:02:09-12Z); none beside the 17:45:40Z one, when
#: the stream's sockets were still on the wired address.
WHOLE_MINUTES = (_ts("2026-12-01T18:02:00"),)


def _lease_hn(**kw) -> health.HostNet:
    base = dict(
        states=[],
        links=[],
        lease_losses=health.parse_lease_losses(LEASE_NM),
        conflicts=health.parse_addr_conflicts(LEASE_NM),
        own_macs=OWN_MACS,
        wired_idle=(("enp7s0", False),),
    )
    base.update(kw)
    return _hn(**base)


def test_a_lost_lease_is_the_activated_to_failed_line_and_nothing_near_it() -> None:
    assert health.parse_lease_losses(LEASE_NM) == [
        (_ts("2026-12-01T17:45:40"), "wlp6s0"),
        (_ts("2026-12-01T18:02:01"), "wlp6s0"),
    ]
    assert health.parse_lease_losses("-- No entries --\n") == []


def test_a_conflict_line_gives_the_interface_and_the_answering_mac() -> None:
    got = health.parse_addr_conflicts(LEASE_NM.replace("DC:56:7B", "dc:56:7b"))
    assert [(iface, mac) for _, iface, mac in got] == [
        ("wlp6s0", "16:4A:95:2D:8F:9F"),
        ("wlp6s0", "34:5A:60:CE:BC:3A"),
        ("enp7s0", "DC:56:7B:84:35:87"),
        ("enp7s0", "DC:56:7B:84:35:87"),
    ]
    assert got[2][0] == _ts("2026-12-01T18:01:18")


def test_a_lost_lease_is_paired_with_the_streams_whole_path_minute() -> None:
    clause = health.lease_loss_clause(_lease_hn(), WHOLE_MINUTES)
    assert clause == (
        "; 2 lost DHCP lease(s) ended a connection (wlp6s0 x2), 1 within 30 s of a minute "
        "in which 10 or more stream connections timed out (those sockets were on the leg "
        "that lost its address)"
    )


def test_the_pairing_margin_is_measured_from_both_ends_of_the_minute() -> None:
    loss = _ts("2026-12-01T18:02:01")
    hn = _lease_hn(lease_losses=[(loss, "wlp6s0")])
    near = health.LEASE_LOSS_NEAR_S

    def hits(minute: float) -> bool:
        return ", 1 within" in health.lease_loss_clause(hn, (minute,))

    # A minute that ENDED `near` before the loss, or starts `near` after it.
    assert hits(loss - near - 60) and hits(loss + near)
    assert not hits(loss - near - 61) and not hits(loss + near + 1)


def test_no_timeout_series_counts_the_losses_and_claims_nothing() -> None:
    assert health.lease_loss_clause(_lease_hn()).endswith("(wlp6s0 x2), stream timeouts unread")
    none = health.lease_loss_clause(_lease_hn(), ())
    assert none.endswith(
        "0 within 30 s of a minute in which 10 or more stream connections timed out"
    )
    assert health.lease_loss_clause(_lease_hn(lease_losses=[]), WHOLE_MINUTES) == ""
    assert health.lease_loss_clause(_lease_hn(lease_losses=None), WHOLE_MINUTES) == ""


def test_a_conflict_answered_by_the_boxs_own_other_interface_is_said_so() -> None:
    assert health.conflict_clause(_lease_hn()) == (
        "; 4 address conflict(s) by NetworkManager's probe, 3 answered by this box's OWN "
        "other interface (enp7s0 x2, newest 12-01 22:05:14Z answered by wlp6s0, this box's "
        "own interface; wlp6s0 x2, newest 12-01 17:45:47Z answered by enp7s0, this box's "
        "own interface)"
    )


def test_a_foreign_mac_and_unread_interfaces_claim_no_ownership() -> None:
    foreign = _lease_hn(conflicts=health.parse_addr_conflicts(LEASE_NM)[:1])
    assert health.conflict_clause(foreign) == (
        "; 1 address conflict(s) by NetworkManager's probe, 0 answered by this box's OWN "
        "other interface (wlp6s0 x1, newest 11-24 09:25:06Z answered by 16:4A:95:2D:8F:9F)"
    )
    # "OTHER" is load-bearing: an interface's own MAC answering is not a
    # second leg of this box claiming the address.
    same = _lease_hn(conflicts=[(LEASE_NOW - 60, "enp7s0", "34:5A:60:CE:BC:3A")])
    assert ", 0 answered by this box's OWN other interface (" in health.conflict_clause(same)
    unread = health.conflict_clause(_lease_hn(own_macs=None))
    assert ", own interfaces unread (" in unread and "this box's own" not in unread
    assert health.conflict_clause(_lease_hn(conflicts=[])) == ""
    assert health.conflict_clause(_lease_hn(conflicts=None)) == ""


def _samples(*ifaces: str) -> list[tuple]:
    t0 = _ts("2026-12-01T17:50:39")
    return [(t0 + 300 * i, iface, 0, 0, 0, 0, 0, 0, 0) for i, iface in enumerate(ifaces)]


def test_the_routes_run_is_the_newest_unbroken_stretch_of_collector_samples() -> None:
    s = _samples("enp7s0", "enp7s0", "wlp6s0", "wlp6s0", "wlp6s0")
    assert health.route_run(s, "wlp6s0") == (_ts("2026-12-01T18:00:39"), 3, "enp7s0")
    # The whole read on one interface: nothing before it to name.
    assert health.route_run(s[2:], "wlp6s0") == (_ts("2026-12-01T18:00:39"), 3, None)
    # The newest sample on another interface: the route moved since, no claim.
    assert health.route_run(s, "enp7s0") is None
    assert health.route_run([], "wlp6s0") is None and health.route_run(None, "wlp6s0") is None
    assert health.route_run(s, None) is None


def test_the_standing_half_says_since_when_and_names_the_idle_wired_leg() -> None:
    s = _samples("enp7s0", "enp7s0", "wlp6s0", "wlp6s0", "wlp6s0")
    line = health.host_net_line(_lease_hn(), LEASE_NOW, net_samples=s)
    assert line.endswith(
        " | default route via wlp6s0 (WIFI) at each of the last 3 collector sample(s), since "
        "12-01 18:00Z (enp7s0 before it) while enp7s0 has a link up and NO IPv4 route at all"
    )
    routed = health.host_net_line(_lease_hn(wired_idle=(("enp7s0", True),)), LEASE_NOW)
    assert routed.endswith("(WIFI) while enp7s0 has a link up and does not carry it")
    whole = health.host_net_line(_lease_hn(wired_idle=()), LEASE_NOW, net_samples=s[2:])
    assert whole.endswith("since 12-01 18:00Z (the whole read)")
    # On the wired route an idle second wired NIC is not this finding.
    wired = health.host_net_line(_lease_hn(route_wifi=False), LEASE_NOW)
    assert wired.endswith("| default route via wlp6s0 (wired)")


def test_every_new_term_moves_the_line_and_none_of_them_touches_a_quiet_one() -> None:
    s = _samples("enp7s0", "wlp6s0", "wlp6s0")

    def line(hn: health.HostNet, whole=WHOLE_MINUTES, samples=s) -> str:
        return health.host_net_line(hn, LEASE_NOW, whole_minutes=whole, net_samples=samples)

    base = line(_lease_hn())
    variants = [
        line(_lease_hn(lease_losses=[])),
        line(_lease_hn(lease_losses=health.parse_lease_losses(LEASE_NM)[:1])),
        line(_lease_hn(), whole=None),
        line(_lease_hn(), whole=()),
        line(_lease_hn(conflicts=[])),
        line(_lease_hn(conflicts=health.parse_addr_conflicts(LEASE_NM)[:3])),
        line(_lease_hn(own_macs=None)),
        line(_lease_hn(own_macs={})),
        line(_lease_hn(wired_idle=())),
        line(_lease_hn(wired_idle=(("enp7s0", True),))),
        line(_lease_hn(), samples=None),
        line(_lease_hn(), samples=s[1:]),
        line(_lease_hn(), samples=s[2:]),
    ]
    assert base not in variants and len(set(variants)) == len(variants)
    # Unreadable sysfs names no idle leg; the route's `kind unread` says so.
    assert line(_lease_hn(wired_idle=None)) == line(_lease_hn(wired_idle=()))
    # A HostNet that carries none of the new readings prints the old line.
    assert health.host_net_line(_hn(states=[], links=[]), LEASE_NOW) == (
        "24h: 0 offline episode(s) | link: no link event | default route via wlp6s0 (WIFI)"
    )


def test_networkmanagers_policy_line_is_not_read_as_the_route() -> None:
    # `policy: set ... (enp7s0) as default` names NM's best DEVICE; on 12-02
    # the kernel's only default route stayed on wlp6s0 through 60 of them.
    with_policy = health.HostNet(
        states=health.parse_nm_states(LEASE_NM),
        links=[],
        route_iface="wlp6s0",
        route_read=True,
        route_wifi=True,
        lease_losses=health.parse_lease_losses(LEASE_NM),
        conflicts=health.parse_addr_conflicts(LEASE_NM),
    )
    stripped = "\n".join(ln for ln in LEASE_NM.splitlines() if "policy: set" not in ln)
    assert stripped != LEASE_NM.rstrip("\n")
    without = health.HostNet(
        states=health.parse_nm_states(stripped),
        links=[],
        route_iface="wlp6s0",
        route_read=True,
        route_wifi=True,
        lease_losses=health.parse_lease_losses(stripped),
        conflicts=health.parse_addr_conflicts(stripped),
    )
    assert health.host_net_line(with_policy, LEASE_NOW) == health.host_net_line(without, LEASE_NOW)
    assert "enp7s0 before" not in health.host_net_line(with_policy, LEASE_NOW)


def _sysfs(tmp_path, **ifaces: dict) -> str:
    for name, spec in ifaces.items():
        d = tmp_path / name
        d.mkdir()
        for key in ("device", "wireless"):
            if spec.get(key):
                (d / key).mkdir()
        if "carrier" in spec:
            (d / "carrier").write_text(f"{spec['carrier']}\n")
        if "address" in spec:
            (d / "address").write_text(f"{spec['address']}\n")
    return str(tmp_path)


def test_sysfs_gives_the_wired_legs_with_a_link_and_whether_each_is_routed(tmp_path) -> None:
    sys_net = _sysfs(
        tmp_path,
        enp7s0=dict(device=True, carrier=1, address="34:5a:60:ce:bc:3a"),
        enp9s0=dict(device=True, carrier=1),
        enp12s0f4u2u1=dict(device=True, carrier=0),
        wlp6s0=dict(device=True, wireless=True, carrier=1, address="dc:56:7b:84:35:87"),
        cilium_host=dict(carrier=1, address="5e:7f:36:55:c2:d2"),
        lo=dict(carrier=1, address="00:00:00:00:00:00"),
    )
    route = ROUTE.replace("enp7s0\t00000000", "enp9s0\t00000000")
    assert health.wired_with_carrier(sys_net, "wlp6s0", route) == (
        ("enp7s0", False),
        ("enp9s0", True),
    )
    # The default route's own interface is never its own idle leg.
    assert health.wired_with_carrier(sys_net, "enp9s0", route) == (("enp7s0", False),)
    assert health.wired_with_carrier(sys_net, "wlp6s0", None) is None
    assert health.wired_with_carrier(str(tmp_path / "absent"), "wlp6s0", route) is None
    assert health.read_own_macs(sys_net) == {
        "34:5A:60:CE:BC:3A": "enp7s0",
        "DC:56:7B:84:35:87": "wlp6s0",
        "5E:7F:36:55:C2:D2": "cilium_host",
    }
    assert health.read_own_macs(str(tmp_path / "absent")) is None


def test_the_live_reader_fills_the_new_terms_from_sysfs_and_the_journal(tmp_path) -> None:
    real = health.read_hostnet(sys_net=_sysfs(tmp_path, enp7s0=dict(device=True, carrier=1)))
    assert real.own_macs == {} and real.wired_idle is not None
    assert real.lease_losses is None or isinstance(real.lease_losses, list)
    assert (real.lease_losses is None) == (real.conflicts is None) == (real.states is None)
