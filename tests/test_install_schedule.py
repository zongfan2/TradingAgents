"""Install script + scheduling gate — specs/orchestrator.md acceptance 2.

America/Chicago host fixtures for BOTH sessions in both DST renderings.
Time is always frozen via injectable clocks and explicit ZoneInfo instants —
the host clock and host timezone never participate.
"""

import json
import plistlib
import re
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pipeline import install_schedule, orchestrator
from pipeline.config import PipelineConfig, SessionSchedule

CHICAGO = ZoneInfo("America/Chicago")
HOST_TZ = "America/Chicago"
YEAR = 2026


def make_config(tmp_path, **overrides):
    return PipelineConfig(state_dir=tmp_path / "state", **overrides)


def chicago(*args):
    return datetime(*args, tzinfo=CHICAGO)


# ---------------------------------------------------------------------------
# Fire-time enumeration (host-DST × market-DST)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cn_fire_times_on_chicago_host_cover_both_dst_renderings():
    # 08:30 Asia/Shanghai (no DST) is 18:30 CST / 19:30 CDT the previous
    # local day on an America/Chicago host.
    fire_times = install_schedule.session_fire_times("cn", "08:30", HOST_TZ, YEAR)
    assert fire_times == [(18, 30), (19, 30)]


@pytest.mark.unit
def test_us_fire_times_on_chicago_host_single_rendering():
    # Chicago and New York share DST transitions: 07:30 in both renderings.
    fire_times = install_schedule.session_fire_times("us", "08:30", HOST_TZ, YEAR)
    assert fire_times == [(7, 30)]


@pytest.mark.unit
def test_fire_times_respect_configured_slot_time():
    assert install_schedule.session_fire_times("us", "09:00", HOST_TZ, YEAR) == [(8, 0)]


# ---------------------------------------------------------------------------
# Plist generation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_generated_plists_cover_sessions_and_watchdog(tmp_path):
    config = make_config(tmp_path)
    plists = install_schedule.generate_plists(config, HOST_TZ, YEAR)
    assert sorted(plists) == [
        "com.tradingagents.pipeline.cn.plist",
        "com.tradingagents.pipeline.us.plist",
        "com.tradingagents.pipeline.watchdog.plist",
    ]

    cn = plists["com.tradingagents.pipeline.cn.plist"]
    assert cn["ProgramArguments"][1:] == ["-m", "pipeline.orchestrator", "slot",
                                          "--session", "cn"]
    assert cn["StartCalendarInterval"] == [
        {"Hour": 18, "Minute": 30},
        {"Hour": 19, "Minute": 30},
    ]
    assert cn["RunAtLoad"] is False

    us = plists["com.tradingagents.pipeline.us.plist"]
    assert us["StartCalendarInterval"] == [{"Hour": 7, "Minute": 30}]

    watchdog = plists["com.tradingagents.pipeline.watchdog.plist"]
    assert watchdog["StartInterval"] == 3600
    assert watchdog["ProgramArguments"][1:] == ["-m", "pipeline.orchestrator", "watchdog"]


@pytest.mark.unit
def test_install_writes_parseable_plists_and_never_runs_launchctl(
    tmp_path, monkeypatch, capsys
):
    state_dir = tmp_path / "state"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(state_dir))
    output_dir = tmp_path / "LaunchAgents"

    launchctl_calls = []
    import subprocess as subprocess_module

    def forbidden(*args, **kwargs):  # pragma: no cover - failure path
        launchctl_calls.append(args)
        raise AssertionError("installer must never spawn subprocesses")

    monkeypatch.setattr(subprocess_module, "run", forbidden)
    monkeypatch.setattr(subprocess_module, "Popen", forbidden)

    exit_code = install_schedule.main(
        ["--target", "launchd", "--output-dir", str(output_dir),
         "--host-tz", HOST_TZ, "--year", str(YEAR)]
    )
    assert exit_code == 0
    assert launchctl_calls == []

    written = sorted(p.name for p in output_dir.iterdir())
    assert written == [
        "com.tradingagents.pipeline.cn.plist",
        "com.tradingagents.pipeline.us.plist",
        "com.tradingagents.pipeline.watchdog.plist",
    ]
    with open(output_dir / "com.tradingagents.pipeline.cn.plist", "rb") as handle:
        cn = plistlib.load(handle)
    assert cn["StartCalendarInterval"] == [
        {"Hour": 18, "Minute": 30},
        {"Hour": 19, "Minute": 30},
    ]

    out = capsys.readouterr().out
    # Prints the load commands instead of running them, plus the re-run reminder.
    assert out.count("launchctl load") == 3
    assert "re-running this installer" in out


@pytest.mark.unit
def test_install_creates_state_dir_for_launchd_log_paths(tmp_path, monkeypatch, capsys):
    """launchd never creates StandardOut/ErrorPath directories: on a fresh
    machine the installer must create state_dir or job output is lost. Writes
    are atomic (temp + rename) — no truncated plists, no temp droppings."""
    state_dir = tmp_path / "fresh" / "state"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(state_dir))
    output_dir = tmp_path / "LaunchAgents"
    exit_code = install_schedule.main(
        ["--target", "launchd", "--output-dir", str(output_dir),
         "--host-tz", HOST_TZ, "--year", str(YEAR)]
    )
    assert exit_code == 0
    assert state_dir.is_dir()
    names = sorted(p.name for p in output_dir.iterdir())
    assert names == [  # exactly the three plists — no leftover temp files
        "com.tradingagents.pipeline.cn.plist",
        "com.tradingagents.pipeline.us.plist",
        "com.tradingagents.pipeline.watchdog.plist",
    ]
    with open(output_dir / "com.tradingagents.pipeline.us.plist", "rb") as handle:
        us = plistlib.load(handle)
    assert us["StandardOutPath"].startswith(str(state_dir))


@pytest.mark.unit
def test_print_schedule_matches_generated_plists(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    exit_code = install_schedule.main(
        ["--target", "launchd", "--print-schedule", "--host-tz", HOST_TZ, "--year", str(YEAR)]
    )
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "launchctl" not in out  # print-only mode installs nothing

    config = make_config(tmp_path)
    for session in ("cn", "us"):
        fire_times = install_schedule.session_fire_times(session, "08:30", HOST_TZ, YEAR)
        printed = re.search(rf"^  {session}: .* -> host (.+)$", out, re.MULTILINE).group(1)
        assert printed == ", ".join(f"{h:02d}:{m:02d}" for h, m in fire_times)
        plist = install_schedule.generate_plists(config, HOST_TZ, YEAR)[
            f"com.tradingagents.pipeline.{session}.plist"
        ]
        assert plist["StartCalendarInterval"] == [
            {"Hour": h, "Minute": m} for h, m in fire_times
        ]


# ---------------------------------------------------------------------------
# Wrapper acceptance window — session tz, both DST renderings
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("session", "now", "accepted"),
    [
        # cn winter (host CST): 18:35 Chicago = 08:35 Shanghai next day.
        ("cn", chicago(2026, 1, 5, 18, 35), True),
        # cn summer (host CDT): the 19:30 rendering is the valid one...
        ("cn", chicago(2026, 7, 6, 19, 35), True),
        # ...and the winter rendering now lands 07:35 Shanghai — rejected.
        ("cn", chicago(2026, 7, 6, 18, 35), False),
        # The summer rendering fired in winter lands 09:35 Shanghai — rejected.
        ("cn", chicago(2026, 1, 5, 19, 35), False),
        ("cn", chicago(2026, 1, 5, 12, 0), False),
        # us: 07:35 Chicago = 08:35 New York in BOTH DST renderings.
        ("us", chicago(2026, 1, 5, 7, 35), True),
        ("us", chicago(2026, 7, 6, 7, 35), True),
        ("us", chicago(2026, 1, 5, 8, 35), False),
        ("us", chicago(2026, 7, 6, 8, 35), False),
        # Window edges: ±15 minutes exactly.
        ("us", chicago(2026, 1, 5, 7, 45), True),
        ("us", chicago(2026, 1, 5, 7, 46), False),
        ("us", chicago(2026, 1, 5, 7, 15), True),
        ("us", chicago(2026, 1, 5, 7, 14), False),
    ],
)
def test_wrapper_window_evaluated_in_session_tz(session, now, accepted):
    assert orchestrator.within_slot_window(session, "08:30", now) is accepted


# ---------------------------------------------------------------------------
# Session-local slot identity + gates end to end (run_slot_if_due)
# ---------------------------------------------------------------------------


def placeholder_registry():
    """Placeholder-only registry: gate tests never touch a subprocess."""
    return (orchestrator.Component(0, "settle", None),)


def forbidden_runner(argv, timeout):  # pragma: no cover - failure path
    raise AssertionError("gate should not have spawned a component subprocess")


def read_status(config, session):
    return json.loads(
        orchestrator.status_file_path(config, session).read_text(encoding="utf-8")
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("now", "expected_date"),
    [
        # Sunday 18:30 CST Chicago IS Monday's Shanghai session (winter).
        (chicago(2026, 1, 4, 18, 30), "2026-01-05"),
        # Sunday 19:30 CDT Chicago IS Monday's Shanghai session (summer).
        (chicago(2026, 7, 5, 19, 30), "2026-07-06"),
    ],
)
def test_sunday_evening_chicago_fire_is_monday_cn_slot(tmp_path, now, expected_date):
    config = make_config(tmp_path)
    notifier = orchestrator.Notifier(enabled=False)
    exit_code = orchestrator.run_slot_if_due(
        config,
        "cn",
        clock=lambda: now,
        registry=placeholder_registry(),
        runner=forbidden_runner,
        notifier=notifier,
    )
    assert exit_code == 0
    status = read_status(config, "cn")
    assert status["slot"]["date"] == expected_date
    assert status["slot"]["session"] == "cn"
    # The lock was keyed on the session-local date too.
    assert not orchestrator.slot_lock_path(
        config, "cn", date.fromisoformat(expected_date)
    ).exists()


@pytest.mark.unit
def test_friday_evening_chicago_is_saturday_cn_slot_and_skipped(tmp_path):
    config = make_config(tmp_path)
    # Friday 18:30 CST Chicago = Saturday 08:30 Shanghai — weekend in the
    # session tz, so the weekday gate (evaluated session-side) skips it.
    now = chicago(2026, 1, 9, 18, 30)
    exit_code = orchestrator.run_slot_if_due(
        config,
        "cn",
        clock=lambda: now,
        registry=placeholder_registry(),
        runner=forbidden_runner,
        notifier=orchestrator.Notifier(enabled=False),
    )
    assert exit_code == 0
    assert not orchestrator.status_file_path(config, "cn").exists()


@pytest.mark.unit
def test_outside_window_fire_exits_zero_without_side_effects(tmp_path):
    config = make_config(tmp_path)
    # A DST-shifted extra fire: 19:35 Chicago in winter is 09:35 Shanghai.
    now = chicago(2026, 1, 5, 19, 35)
    exit_code = orchestrator.run_slot_if_due(
        config,
        "cn",
        clock=lambda: now,
        registry=placeholder_registry(),
        runner=forbidden_runner,
        notifier=orchestrator.Notifier(enabled=False),
    )
    assert exit_code == 0
    assert not orchestrator.status_file_path(config, "cn").exists()
    assert not (config.state_dir / "locks").exists()


@pytest.mark.unit
def test_double_fire_deduped_by_lockfile(tmp_path):
    config = make_config(tmp_path)
    now = chicago(2026, 1, 5, 18, 30)  # Monday cn slot (Shanghai 2026-01-06? no: Jan 6 08:30)
    slot_day = date(2026, 1, 6)  # 18:30 CST Monday = 08:30 Tuesday Shanghai
    lock = orchestrator.acquire_slot_lock(config, "cn", slot_day)
    assert lock.exists()
    exit_code = orchestrator.run_slot_if_due(
        config,
        "cn",
        clock=lambda: now,
        registry=placeholder_registry(),
        runner=forbidden_runner,
        notifier=orchestrator.Notifier(enabled=False),
    )
    # Second fire exits 0 and leaves no status file — deduped, not an error.
    assert exit_code == 0
    assert not orchestrator.status_file_path(config, "cn").exists()
    assert lock.exists()


@pytest.mark.unit
def test_us_slot_window_gate_end_to_end_both_dst(tmp_path):
    for now, slot_iso in (
        (chicago(2026, 1, 5, 7, 30), "2026-01-05"),
        (chicago(2026, 7, 6, 7, 30), "2026-07-06"),
    ):
        state = make_config(tmp_path / slot_iso)
        exit_code = orchestrator.run_slot_if_due(
            state,
            "us",
            clock=lambda now=now: now,
            registry=placeholder_registry(),
            runner=forbidden_runner,
            notifier=orchestrator.Notifier(enabled=False),
        )
        assert exit_code == 0
        assert read_status(state, "us")["slot"]["date"] == slot_iso


@pytest.mark.unit
def test_a_nyse_holiday_skips_the_us_slot_only(tmp_path):
    """Thanksgiving 2026-11-26 ran a whole us slot ($7.49), Christmas too."""
    config = make_config(tmp_path)
    for session, now in (("us", datetime(2026, 12, 25, 13, 30, tzinfo=timezone.utc)),   # 08:30 New York
                         ("cn", datetime(2026, 12, 25, 0, 30, tzinfo=timezone.utc))):  # 08:30 Shanghai
        assert orchestrator.run_slot_if_due(
            config, session, clock=lambda now=now: now, registry=placeholder_registry(),
            runner=forbidden_runner, notifier=orchestrator.Notifier(enabled=False)) == 0
    assert not orchestrator.status_file_path(config, "us").exists()
    assert read_status(config, "cn")["slot"]["date"] == "2026-12-25"
    # The next session runs again.
    monday = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)
    orchestrator.run_slot_if_due(config, "us", clock=lambda: monday, registry=placeholder_registry(),
                                 runner=forbidden_runner, notifier=orchestrator.Notifier(enabled=False))
    assert read_status(config, "us")["slot"]["date"] == "2026-12-28"


@pytest.mark.unit
def test_the_cn_slot_skips_only_a_holiday_of_both_its_exchanges(tmp_path):
    config = make_config(tmp_path)

    def fire(day):
        at = datetime(day.year, day.month, day.day, 0, 30, tzinfo=timezone.utc)  # 08:30 Shanghai
        assert orchestrator.run_slot_if_due(
            config, "cn", clock=lambda: at, registry=placeholder_registry(), runner=forbidden_runner,
            notifier=orchestrator.Notifier(enabled=False)) == 0

    fire(date(2027, 2, 8))  # Lunar New Year on both
    assert not orchestrator.status_file_path(config, "cn").exists()
    fire(date(2027, 2, 5))  # the mainland is closed, Hong Kong trades half the day
    assert read_status(config, "cn")["slot"]["date"] == "2027-02-05"


@pytest.mark.unit
def test_custom_slot_time_flows_from_config_to_gate_and_plists(tmp_path):
    sessions = {"cn": SessionSchedule("09:00"), "us": SessionSchedule("09:00")}
    config = make_config(tmp_path, sessions=sessions)
    # Gate accepts 09:05 New York (08:05 Chicago) under the custom slot_time.
    assert orchestrator.within_slot_window("us", "09:00", chicago(2026, 1, 5, 8, 5))
    plists = install_schedule.generate_plists(config, HOST_TZ, YEAR)
    assert plists["com.tradingagents.pipeline.us.plist"]["StartCalendarInterval"] == [
        {"Hour": 8, "Minute": 0}
    ]


@pytest.mark.unit
def test_host_timezone_name_requires_iana_link(monkeypatch):
    monkeypatch.setattr(
        install_schedule.os.path, "realpath", lambda _: "/var/db/timezone/zoneinfo/America/Chicago"
    )
    assert install_schedule.host_timezone_name() == "America/Chicago"
    monkeypatch.setattr(install_schedule.os.path, "realpath", lambda _: "/etc/localtime")
    with pytest.raises(RuntimeError, match="--host-tz"):
        install_schedule.host_timezone_name()


@pytest.mark.unit
def test_session_date_derivation_never_uses_host_clock():
    # Same UTC instant, both sessions: date differs — proving session-side
    # derivation (18:35 Chicago winter = 00:35 UTC next day).
    instant = chicago(2026, 1, 5, 18, 35).astimezone(timezone.utc)
    from pipeline.common import session_date

    assert session_date("cn", instant) == date(2026, 1, 6)
    assert session_date("us", instant) == date(2026, 1, 5)


@pytest.mark.unit
def test_plists_set_working_directory_to_repo_root(tmp_path):
    # Regression: launchd's default cwd is "/" where `python -m pipeline.*`
    # cannot resolve the package — two weeks of scheduled fires died on
    # ModuleNotFoundError before WorkingDirectory was emitted (2026-08-24).
    from pipeline import install_schedule as mod
    from pipeline.config import load_config
    cfg = load_config()
    repo_root = str(mod.REPO_ROOT)
    # A linked worktree legitimately has a different checkout-directory name;
    # the invariant is that launchd starts at this checkout's package root.
    assert Path(mod.__file__).resolve().parent.parent == mod.REPO_ROOT
    session_plist = mod.build_session_plist(cfg, "us", [(8, 30)])
    watchdog_plist = mod.build_watchdog_plist(cfg)
    assert session_plist["WorkingDirectory"] == repo_root
    assert watchdog_plist["WorkingDirectory"] == repo_root


@pytest.mark.unit
def test_plists_bake_backend_cli_dirs_into_path(monkeypatch, tmp_path):
    # Regression: launchd's minimal PATH lacks nvm/homebrew dirs — the
    # 2026-08-24 us slot lost its entire collection layer to
    # "codex not found on PATH". The installer resolves the CLIs at
    # generation time and bakes their dirs into EnvironmentVariables.
    from pipeline import install_schedule as mod
    from pipeline.config import load_config
    fake_bin = tmp_path / "nvm-bin"
    fake_bin.mkdir()
    # Mirror the real nvm layout: bin/ holds SYMLINKS into the package dir
    # where the entry file has a different name (codex.js) — the plist must
    # keep the symlink dir, not resolve through it.
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    for cli in ("codex", "claude"):
        real = pkg / f"{cli}.js"
        real.write_text("#!/bin/sh\n")
        real.chmod(0o755)
        (fake_bin / cli).symlink_to(real)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    cfg = load_config()
    for plist in (mod.build_session_plist(cfg, "us", [(8, 30)]), mod.build_watchdog_plist(cfg)):
        path = plist["EnvironmentVariables"]["PATH"]
        assert path.startswith(str(fake_bin))
        assert "/usr/bin" in path and "/bin" in path


@pytest.mark.unit
def test_job_path_requires_only_the_configured_backend_clis(monkeypatch, tmp_path, capsys):
    # D20: both roles default to claude, so a host without codex (the WSL
    # server) must not be warned about a CLI the pipeline never invokes.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    claude = fake_bin / "claude"
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    config = make_config(tmp_path)
    assert install_schedule.job_path(config).startswith(str(fake_bin))
    assert "codex" not in capsys.readouterr().err

    codex_config = make_config(tmp_path, collect_backend="codex")
    install_schedule.job_path(codex_config)
    assert "'codex' not found" in capsys.readouterr().err


@pytest.mark.unit
def test_job_path_keeps_installed_unconfigured_backends(monkeypatch, tmp_path):
    # Switching TRADINGAGENTS_*_BACKEND in .env later must not need a
    # re-install: an installed codex stays on PATH even while unconfigured.
    claude_bin, codex_bin = tmp_path / "claude-bin", tmp_path / "codex-bin"
    for directory, cli in ((claude_bin, "claude"), (codex_bin, "codex")):
        directory.mkdir()
        exe = directory / cli
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{codex_bin}:{claude_bin}:/usr/bin:/bin")
    dirs = install_schedule.job_path(make_config(tmp_path)).split(":")
    assert dirs[:2] == [str(claude_bin), str(codex_bin)]  # configured first


# ---------------------------------------------------------------------------
# Windows Task Scheduler target (WSL host)
# ---------------------------------------------------------------------------

TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
SHANGHAI_TZ = "Asia/Shanghai"
DISTRO = "Ubuntu-24.04"
WSL_USER = "zongfan"


def parse_task(xml_text):
    import xml.etree.ElementTree as ET

    return ET.fromstring(xml_text)


def task_arguments(root):
    return root.find("t:Actions/t:Exec/t:Arguments", TASK_NS).text


@pytest.mark.unit
def test_windows_tasks_cover_sessions_and_watchdog_on_shanghai_host(tmp_path):
    config = make_config(tmp_path)
    tasks = install_schedule.generate_windows_tasks(
        config, SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
    )
    assert sorted(tasks) == [
        "pipeline.cn.xml",
        "pipeline.us.xml",
        "pipeline.watchdog.xml",
    ]

    def trigger_times(name):
        root = parse_task(tasks[name])
        boundaries = [
            node.text
            for node in root.findall("t:Triggers/t:CalendarTrigger/t:StartBoundary", TASK_NS)
        ]
        return [b.split("T", 1)[1] for b in boundaries]

    # 08:30 Shanghai on a Shanghai host: one rendering.
    assert trigger_times("pipeline.cn.xml") == ["08:30:00"]
    # 08:30 New York = 20:30 (EDT) / 21:30 (EST) Shanghai; the wrapper gate
    # turns the wrong-season fire into a no-op.
    assert trigger_times("pipeline.us.xml") == ["20:30:00", "21:30:00"]

    watchdog = parse_task(tasks["pipeline.watchdog.xml"])
    interval = watchdog.find(
        "t:Triggers/t:CalendarTrigger/t:Repetition/t:Interval", TASK_NS
    ).text
    assert interval == "PT1H"
    assert "pipeline.orchestrator watchdog" in task_arguments(watchdog)


@pytest.mark.unit
def test_windows_task_runs_the_orchestrator_slot_inside_wsl(tmp_path):
    config = make_config(tmp_path)
    root = parse_task(
        install_schedule.generate_windows_tasks(
            config, SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
        )["pipeline.cn.xml"]
    )
    command = root.find("t:Actions/t:Exec/t:Command", TASK_NS).text
    # conhost --headless keeps a multi-hour slot from holding a console
    # window open on the desktop.
    assert command == r"C:\Windows\System32\conhost.exe"
    args = task_arguments(root)
    assert args.startswith(r'--headless "C:\Windows\System32\wsl.exe" ')
    assert f"-d {DISTRO} -u {WSL_USER} " in args
    assert f'--cd "{install_schedule.REPO_ROOT}" ' in args
    assert "--exec /bin/sh -c " in args
    assert "pipeline.orchestrator slot --session cn" in args
    assert str(config.python_executable) in args
    # The script is one double-quoted wsl argument: no other double quotes.
    script = args.split("--exec /bin/sh -c ", 1)[1]
    assert script.startswith('"') and script.endswith('"') and script.count('"') == 2
    # stdout/stderr land in state_dir (wsl.exe output would otherwise vanish).
    assert f"{config.state_dir}/scheduler.cn.out.log" in script
    assert f"{config.state_dir}/scheduler.cn.err.log" in script


@pytest.mark.unit
def test_windows_task_settings_never_overlap_and_allow_long_slots(tmp_path):
    config = make_config(tmp_path)
    tasks = install_schedule.generate_windows_tasks(
        config, SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
    )
    slot_limit = f"PT{sum(config.component_timeouts.values()) + 3600}S"
    for name, limit in (("pipeline.us.xml", slot_limit), ("pipeline.watchdog.xml", "PT15M")):
        settings = parse_task(tasks[name]).find("t:Settings", TASK_NS)
        assert settings.find("t:MultipleInstancesPolicy", TASK_NS).text == "IgnoreNew"
        assert settings.find("t:ExecutionTimeLimit", TASK_NS).text == limit
        assert settings.find("t:DisallowStartIfOnBatteries", TASK_NS).text == "false"


@pytest.mark.unit
def test_slot_task_time_limit_follows_configured_component_timeouts(tmp_path):
    # A raised TRADINGAGENTS_TIMEOUT_* must never let Task Scheduler kill a
    # slot still inside its own budgets (review of 2666854).
    timeouts = dict(make_config(tmp_path).component_timeouts, analysis_runner=30000)
    config = make_config(tmp_path, component_timeouts=timeouts)
    tasks = install_schedule.generate_windows_tasks(
        config, SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
    )
    for name in ("pipeline.cn.xml", "pipeline.us.xml"):
        limit = parse_task(tasks[name]).find("t:Settings/t:ExecutionTimeLimit", TASK_NS).text
        seconds = int(re.fullmatch(r"PT(\d+)S", limit).group(1))
        assert seconds > sum(timeouts.values())


@pytest.mark.unit
@pytest.mark.parametrize(
    ("distro", "user"),
    [
        ("Ubuntu 24.04", WSL_USER),
        (DISTRO, "zong fan"),
        (DISTRO, 'a"b'),
        ("", WSL_USER),
        (f"{DISTRO}\n", WSL_USER),
        (DISTRO, f"{WSL_USER}\n"),
    ],
)
def test_windows_task_rejects_unsafe_distro_or_user(tmp_path, distro, user):
    with pytest.raises(ValueError):
        install_schedule.generate_windows_tasks(
            make_config(tmp_path), SHANGHAI_TZ, YEAR, distro=distro, user=user
        )


@pytest.mark.unit
def test_windows_task_rejects_paths_that_break_the_quoted_script(tmp_path):
    config = make_config(tmp_path / 'we"ird')
    with pytest.raises(ValueError, match="double quote"):
        install_schedule.generate_windows_tasks(
            config, SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
        )


@pytest.mark.unit
def test_install_windows_tasks_writes_utf16_xml_and_never_spawns(
    tmp_path, monkeypatch, capsys
):
    state_dir = tmp_path / "state"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(state_dir))
    import subprocess as subprocess_module

    def forbidden(*args, **kwargs):  # pragma: no cover - failure path
        raise AssertionError("installer must never spawn subprocesses")

    monkeypatch.setattr(subprocess_module, "run", forbidden)
    monkeypatch.setattr(subprocess_module, "Popen", forbidden)

    output_dir = tmp_path / "tasks"
    exit_code = install_schedule.main(
        [
            "--target", "windows-tasks",
            "--output-dir", str(output_dir),
            "--host-tz", SHANGHAI_TZ,
            "--year", str(YEAR),
            "--wsl-distro", DISTRO,
            "--wsl-user", WSL_USER,
        ]
    )
    assert exit_code == 0
    assert state_dir.is_dir()
    names = sorted(p.name for p in output_dir.iterdir())
    assert names == ["pipeline.cn.xml", "pipeline.us.xml", "pipeline.watchdog.xml"]
    raw = (output_dir / "pipeline.cn.xml").read_bytes()
    # schtasks rejects UTF-8 task XML ("unable to switch the encoding").
    assert raw.startswith(b"\xff\xfe")
    text = raw.decode("utf-16")
    assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    parse_task(text.split("?>", 1)[1])

    out = capsys.readouterr().out
    assert out.count("schtasks.exe /Create") == 3
    assert r"\TradingAgents\pipeline.cn" in out
    assert "launchctl" not in out
    assert "re-running this installer" in out


@pytest.mark.unit
def test_install_windows_tasks_rejects_unsafe_distro_with_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    output_dir = tmp_path / "tasks"
    exit_code = install_schedule.main(
        [
            "--target", "windows-tasks",
            "--output-dir", str(output_dir),
            "--host-tz", SHANGHAI_TZ,
            "--year", str(YEAR),
            "--wsl-distro", "Ubuntu 24.04",
            "--wsl-user", WSL_USER,
        ]
    )
    assert exit_code == 2
    assert "unsafe WSL distro" in capsys.readouterr().err
    assert not output_dir.exists()


@pytest.mark.unit
def test_default_target_follows_the_host(monkeypatch):
    monkeypatch.setenv("WSL_DISTRO_NAME", DISTRO)
    assert install_schedule.default_target() == "windows-tasks"
    monkeypatch.delenv("WSL_DISTRO_NAME")
    assert install_schedule.default_target() == "launchd"


@pytest.mark.unit
def test_windows_webui_task_serves_loopback_only_and_restarts(tmp_path):
    config = make_config(tmp_path, webui_port=8321)
    tasks = install_schedule.generate_windows_tasks(
        config, SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
    )
    root = parse_task(tasks["pipeline.webui.xml"])
    args = task_arguments(root)
    assert "-m uvicorn webui.server:app --host 127.0.0.1 --port 8321" in args
    assert "0.0.0.0" not in args
    assert f"{config.state_dir}/scheduler.webui.err.log" in args
    interval = root.find("t:Triggers/t:CalendarTrigger/t:Repetition/t:Interval", TASK_NS).text
    assert interval == "PT10M"
    settings = root.find("t:Settings", TASK_NS)
    assert settings.find("t:MultipleInstancesPolicy", TASK_NS).text == "IgnoreNew"
    assert settings.find("t:ExecutionTimeLimit", TASK_NS).text == "PT0S"
    assert settings.find("t:StartWhenAvailable", TASK_NS).text == "true"
    # The slot tasks keep their no-catch-up rule.
    slot = parse_task(tasks["pipeline.us.xml"]).find("t:Settings", TASK_NS)
    assert slot.find("t:StartWhenAvailable", TASK_NS).text == "false"
    assert "webui: always on at 127.0.0.1:8321" in install_schedule.format_schedule(
        config, SHANGHAI_TZ, YEAR, "windows-tasks"
    )


@pytest.mark.unit
def test_webui_port_unset_or_invalid(tmp_path):
    from pipeline.config import load_config

    tasks = install_schedule.generate_windows_tasks(
        make_config(tmp_path), SHANGHAI_TZ, YEAR, distro=DISTRO, user=WSL_USER
    )
    assert "pipeline.webui.xml" not in tasks
    assert load_config({"TRADINGAGENTS_WEBUI_PORT": "8321"}).webui_port == 8321
    assert load_config({}).webui_port is None
    # Installer-only setting: junk disables just the webui task, never a job.
    for junk in ('"8321"', "abc", "80", "70000"):
        assert load_config({"TRADINGAGENTS_WEBUI_PORT": junk}).webui_port is None
    with pytest.raises(ValueError, match="webui_port"):
        make_config(tmp_path, webui_port=80)


@pytest.mark.unit
def test_watchdog_still_runs_with_a_bad_webui_port(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_SKIP_DOTENV", "1")
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRADINGAGENTS_NOTIFICATIONS_ENABLED", "false")
    monkeypatch.setenv("TRADINGAGENTS_WEBUI_PORT", '"8321"')
    assert orchestrator.main(["watchdog"]) == 0
