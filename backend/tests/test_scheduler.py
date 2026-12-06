"""
后台调度器与 RSI 官方每日刷新窗口调度算法单元测试模块。

验证常规长周期巡检、刷新窗口前精准唤醒、窗口内高频探测、跨午夜窗口兼容、
禁用窗口回退以及配置热变更即时唤醒重算等核心行为。
"""

import asyncio
from datetime import UTC, datetime

from cj.core.scheduler import (
    BackgroundScheduler,
    ScrapeScheduleConfig,
    compute_next_scrape_wait_seconds,
    parse_utc_hhmm,
)


def test_parse_utc_hhmm_normalizes_and_falls_back() -> None:
    """
    验证 HH:MM 时间字符串解析与非法格式回退行为。
    """
    assert parse_utc_hhmm("16:00") == (16, 0)
    assert parse_utc_hhmm("9:05") == (9, 5)
    assert parse_utc_hhmm("25:99", fallback="16:00") == (16, 0)
    assert parse_utc_hhmm("invalid") == (16, 0)


def test_compute_next_scrape_wait_wakes_for_official_window() -> None:
    """
    验证在窗口外且基础周期很长时，调度器不会错过即将到达的 16:00 UTC 刷新窗口；
    到达窗口内后自动切换为高频探测并在窗口末尾退出恢复长周期。
    """
    schedule = ScrapeScheduleConfig(
        base_interval_seconds=14400,
        window_enabled=True,
        window_utc_time="16:00",
        window_before_minutes=5,
        window_after_minutes=45,
        window_interval_seconds=300,
    )

    # 1. 14:00 UTC 刚跑完一轮：按 4 小时常规周期应为 18:00，
    #    但刷新窗口在 15:55 UTC 开始，应在 15:55 唤醒（1h55m = 6900s）
    t1 = datetime(2026, 12, 6, 14, 0, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t1, t1, schedule) == 6900.0

    # 2. 15:55 UTC 窗口开启后刚跑完一轮：等待窗口高频间隔 300s（16:00 UTC）
    t2 = datetime(2026, 12, 6, 15, 55, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t2, t2, schedule) == 300.0

    # 3. 16:43 UTC 窗口临近结束（16:45 结束）：next_burst=16:48 已超出窗口，
    #    按常规 4h 周期（14400s）休息
    t3 = datetime(2026, 12, 6, 16, 43, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t3, t3, schedule) == 14400.0

    # 4. 若基础周期设为 24h（86400s），16:43 UTC 退出窗口后会直接等待次日 15:55 UTC
    daily_schedule = ScrapeScheduleConfig(base_interval_seconds=86400)
    expected_next_day = (
        datetime(2026, 12, 7, 15, 55, 0, tzinfo=UTC) - t3
    ).total_seconds()
    assert compute_next_scrape_wait_seconds(t3, t3, daily_schedule) == expected_next_day


def test_compute_next_scrape_wait_handles_midnight_crossing_and_disabled() -> None:
    """
    验证跨 UTC 午夜窗口的匹配边界，以及关闭窗口开关时严格执行基础周期。
    """
    midnight_schedule = ScrapeScheduleConfig(
        base_interval_seconds=21600,
        window_enabled=True,
        window_utc_time="00:05",
        window_before_minutes=15,
        window_after_minutes=30,
        window_interval_seconds=300,
    )
    # 窗口为 23:50 .. 00:35 UTC，在 23:55 与 00:10 均处于高频窗口内
    t_before_mid = datetime(2026, 12, 6, 23, 55, 0, tzinfo=UTC)
    t_after_mid = datetime(2026, 12, 7, 0, 10, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t_before_mid, t_before_mid, midnight_schedule) == 300.0
    assert compute_next_scrape_wait_seconds(t_after_mid, t_after_mid, midnight_schedule) == 300.0

    # 关闭刷新窗口后严格按照基础间隔调度
    disabled = ScrapeScheduleConfig(base_interval_seconds=14400, window_enabled=False)
    t_pre_win = datetime(2026, 12, 6, 15, 50, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t_pre_win, t_pre_win, disabled) == 14400.0

    # 平时不巡检（base=0）且刷新窗口也关闭时返回 None，彻底暂停自动巡检
    paused = ScrapeScheduleConfig(base_interval_seconds=0, window_enabled=False)
    assert compute_next_scrape_wait_seconds(t_pre_win, t_pre_win, paused) is None


def test_compute_next_scrape_wait_window_only_default() -> None:
    """
    验证默认策略（base_interval_seconds=0，window_enabled=True）在平时不触发巡检，
    仅在每日刷新窗口（默认 15:55-16:45 UTC）内按 window_interval 探测后睡至次日窗口。
    """
    default_cfg = ScrapeScheduleConfig()
    assert default_cfg.base_interval_seconds == 0
    assert default_cfg.window_enabled is True

    # 10:00 UTC 直接休眠到当天 15:55 UTC（5h55m = 21300s），期间不触发任何平时巡检
    t_morning = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t_morning, t_morning, default_cfg) == 21300.0

    # 15:55 UTC 进入窗口按 300s 探测
    t_in_win = datetime(2026, 12, 6, 15, 55, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t_in_win, t_in_win, default_cfg) == 300.0

    # 16:43 UTC 退出窗口直接睡到次日 15:55 UTC（23h12m = 83520s）
    t_end_win = datetime(2026, 12, 6, 16, 43, 0, tzinfo=UTC)
    assert compute_next_scrape_wait_seconds(t_end_win, t_end_win, default_cfg) == 83520.0


async def test_scheduler_notify_wakes_and_reschedules() -> None:
    """
    验证 notify_schedule_changed 能够立即唤醒长睡眠中的抓取循环并用新周期重算等待时间。
    """
    scheduler = BackgroundScheduler()
    current_schedule = ScrapeScheduleConfig(base_interval_seconds=3600, window_enabled=False)
    first_run_done = asyncio.Event()
    reschedule_event = asyncio.Event()

    original_wait = scheduler._wait_interruptible

    async def _spied_wait(seconds: float, change_event: asyncio.Event | None = None) -> str:
        res = await original_wait(seconds, change_event)
        if res == "reschedule":
            reschedule_event.set()
        return res

    scheduler._wait_interruptible = _spied_wait  # type: ignore[method-assign]

    async def _idle_job() -> None:
        first_run_done.set()

    async def _schedule_provider() -> ScrapeScheduleConfig:
        return current_schedule

    async def _catalog_provider() -> int:
        return 86400

    scheduler.start(
        scrape_job=_idle_job,
        scrape_schedule_provider=_schedule_provider,
        catalog_and_i18n_job=_idle_job,
        catalog_interval_provider=_catalog_provider,
        cleanup_job=_idle_job,
    )
    try:
        # 等待首轮任务执行完毕并进入长睡眠后，再触发热变更唤醒
        await asyncio.wait_for(first_run_done.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        current_schedule = ScrapeScheduleConfig(base_interval_seconds=1800, window_enabled=False)
        scheduler.notify_schedule_changed()
        await asyncio.wait_for(reschedule_event.wait(), timeout=2.0)
    finally:
        await scheduler.stop(timeout=3.0)
