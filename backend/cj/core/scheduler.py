"""
进程内轻量定时调度器模块。

支持基础长周期巡检与基于 RSI 官方每日刷新窗口（默认 16:00 UTC 前后）的高频突发巡检；
配置热更新时可立即唤醒休眠中的调度循环按最新策略重算下一次运行时间。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cj.core.logging import get_logger

logger = get_logger(__name__)

AsyncJob = Callable[[], Awaitable[None]]
InterruptibleJob = Callable[[Callable[[], bool]], Awaitable[None]]
IntervalProvider = Callable[[], Awaitable[int]]
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


@dataclass(frozen=True, slots=True)
class ScrapeScheduleConfig:
    """
    商店与 CCU 抓取得周期调度配置。

    @ivar base_interval_seconds: 平日常规抓取间隔（秒，0 表示平时不巡检，仅在刷新窗口内巡检）
    @ivar window_enabled: 是否启用官方每日刷新时间窗口高频巡检
    @ivar window_utc_time: 官方每日刷新基准 UTC 时间（HH:MM）
    @ivar window_before_minutes: 刷新窗口在基准时间前提前开始的分钟数
    @ivar window_after_minutes: 刷新窗口在基准时间后延后持续的分钟数
    @ivar window_interval_seconds: 刷新窗口内的高频抓取间隔（秒）
    """

    base_interval_seconds: int = 0
    window_enabled: bool = True
    window_utc_time: str = "16:00"
    window_before_minutes: int = 5
    window_after_minutes: int = 45
    window_interval_seconds: int = 300


ScrapeScheduleProvider = Callable[[], Awaitable[ScrapeScheduleConfig]]


def parse_utc_hhmm(raw: str | None, fallback: str = "16:00") -> tuple[int, int]:
    """
    解析并校验 HH:MM 格式的 UTC 时刻字符串，非法时安全回退至默认值。

    @param raw: 原始时间字符串（如 16:00）
    @param fallback: 回退标准时间字符串
    @return: (小时 0-23, 分钟 0-59) 二元组
    """
    for candidate in (raw or "", fallback, "16:00"):
        match = _HHMM_RE.match(candidate.strip())
        if not match:
            continue
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    return 16, 0


def _ensure_utc(dt: datetime) -> datetime:
    """
    将时间对象规范化为 UTC 时区感知 datetime。

    @param dt: 原始 datetime 对象
    @return: 带 UTC 时区的 datetime
    """
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def compute_next_scrape_wait_seconds(
    now: datetime,
    last_run_at: datetime,
    schedule: ScrapeScheduleConfig,
) -> float | None:
    """
    根据当前 UTC 时间、上次执行时间与调度策略，计算距离下一次抓取应等待的秒数。

    算法规则：
    1. 当 base_interval_seconds 为 0 且未启用每日刷新窗口时，返回 None（暂停自动巡检）。
    2. 未启用每日刷新窗口且 base_interval_seconds >= 30 时，严格按基础间隔调度。
    3. 启用每日刷新窗口时：若当前位于窗口内（兼容跨 UTC 午夜窗口），
       在窗口结束前按 window_interval_seconds 高频巡检；若已到达窗口末端或当前位于窗口外，
       在「仅窗口巡检」(base=0) 模式下直达下一窗口起点，否则取基础周期与下一窗口较早到达者。

    @param now: 当前时间
    @param last_run_at: 上一次任务完成时间
    @param schedule: 调度策略配置对象
    @return: 下次执行前需睡眠的秒数；暂停全部自动巡检时返回 None
    """
    now_utc = _ensure_utc(now)
    last_utc = _ensure_utc(last_run_at)
    raw_base = int(schedule.base_interval_seconds)
    base_interval = 0 if raw_base <= 0 else max(30, raw_base)

    if base_interval == 0 and not schedule.window_enabled:
        return None

    next_regular = (
        last_utc + timedelta(seconds=base_interval) if base_interval > 0 else None
    )

    if not schedule.window_enabled:
        assert next_regular is not None
        return max(0.0, (next_regular - now_utc).total_seconds())

    hour, minute = parse_utc_hhmm(schedule.window_utc_time)
    before_delta = timedelta(minutes=max(0, min(180, int(schedule.window_before_minutes))))
    after_delta = timedelta(minutes=max(5, min(360, int(schedule.window_after_minutes))))
    raw_win_interval = max(30, int(schedule.window_interval_seconds))
    window_interval = (
        min(base_interval, raw_win_interval) if base_interval > 0 else raw_win_interval
    )

    base_day = now_utc.date()
    windows: list[tuple[datetime, datetime]] = []
    for offset in (-1, 0, 1):
        day = base_day + timedelta(days=offset)
        anchor = datetime(day.year, day.month, day.day, hour, minute, 0, tzinfo=UTC)
        windows.append((anchor - before_delta, anchor + after_delta))

    # 1. 若当前处于任一每日刷新窗口内，在窗口结束前使用高频窗口间隔
    active_window = next(
        ((w_start, w_end) for w_start, w_end in windows if w_start <= now_utc <= w_end),
        None,
    )
    if active_window is not None:
        _, win_end = active_window
        next_burst = last_utc + timedelta(seconds=window_interval)
        if next_burst <= win_end:
            return max(0.0, (next_burst - now_utc).total_seconds())

    # 2. 当前不在窗口内（或已达窗口末轮）：若平时不巡检则直接睡至下一窗口起点
    future_starts = [w_start for w_start, _ in windows if w_start > now_utc]
    candidates: list[datetime] = [*future_starts]
    if next_regular is not None:
        candidates.append(next_regular)
    if not candidates:
        return None
    target = min(candidates)
    return max(0.0, (target - now_utc).total_seconds())


class BackgroundScheduler:
    """
    基于 asyncio 的轻量后台定时任务调度器。

    @ivar _tasks: 受托管的后台协程任务列表
    @ivar _stop_event: 用于优雅通知所有循环退出的事件信号
    @ivar _scrape_lock: 互斥锁，避免手动触发抓取与定时抓取并发冲突
    @ivar _scrape_schedule_changed: 通知抓取循环重新读取并计算等待时间的信号
    @ivar _catalog_schedule_changed: 通知目录同步循环重新计算等待时间的信号
    """

    def __init__(self) -> None:
        """
        初始化调度器停止信号、配置变更信号与任务容器。
        """
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()
        self._scrape_lock = asyncio.Lock()
        self._scrape_schedule_changed = asyncio.Event()
        self._catalog_schedule_changed = asyncio.Event()

    @property
    def scrape_lock(self) -> asyncio.Lock:
        """
        返回抓取任务互斥锁，供 API 手动触发接口共享防重入。

        @return: 异步互斥锁实例
        """
        return self._scrape_lock

    def is_stopping(self) -> bool:
        """
        判断调度器是否已收到优雅停机信号。

        @return: 停止中返回 True，正常运行返回 False
        """
        return self._stop_event.is_set()

    def notify_schedule_changed(self) -> None:
        """
        通知休眠中的抓取与目录同步循环配置已热更新，立即唤醒重算等待时间。
        """
        self._scrape_schedule_changed.set()
        self._catalog_schedule_changed.set()

    def start(
        self,
        scrape_job: AsyncJob,
        scrape_schedule_provider: ScrapeScheduleProvider,
        catalog_and_i18n_job: AsyncJob,
        catalog_interval_provider: IntervalProvider,
        cleanup_job: AsyncJob,
        plan_map_job: InterruptibleJob | None = None,
    ) -> None:
        """
        启动各核心周期性后台任务。

        @param scrape_job: CCU 与商店抓取 Diff 任务协程
        @param scrape_schedule_provider: 动态获取抓取调度策略的异步回调
        @param catalog_and_i18n_job: 舰船目录、Wiki/UEX/货舱富化与汉化词典同步任务协程
        @param catalog_interval_provider: 动态获取目录同步间隔秒数的异步回调
        @param cleanup_job: 过期日志与历史记录清理任务协程
        @param plan_map_job: 可选升级路线可达图后台刷新任务协程
        """
        self._stop_event.clear()
        self._scrape_schedule_changed.clear()
        self._catalog_schedule_changed.clear()
        self._tasks = [
            asyncio.create_task(
                self._run_scrape_loop(scrape_job, scrape_schedule_provider),
                name="scheduler-ccu-scrape",
            ),
            asyncio.create_task(
                self._run_catalog_loop(
                    catalog_and_i18n_job,
                    catalog_interval_provider,
                    cleanup_job,
                ),
                name="scheduler-catalog-i18n",
            ),
        ]
        if plan_map_job is not None:
            self._tasks.append(
                asyncio.create_task(
                    self._run_plan_map_loop(plan_map_job),
                    name="scheduler-upgrade-plan-map",
                )
            )
        logger.info("BackgroundScheduler started with %d periodic loop(s)", len(self._tasks))

    async def _run_catalog_loop(
        self,
        catalog_job: AsyncJob,
        interval_provider: IntervalProvider,
        cleanup_job: AsyncJob,
    ) -> None:
        """
        执行每日全量目录、第三方数据源富化、汉化同步及过期日志清理循环。

        外部 HTTP 拉取与富化不占用高频抓取互斥锁，避免长时间阻塞手动同步。

        @param catalog_job: 目录与富化同步任务
        @param interval_provider: 间隔秒数读取回调
        @param cleanup_job: 过期日志清理任务
        """
        # 延迟 10 秒让高频商店/CCU 与初始界面优先就绪后再拉取大型 Wiki/UEX 数据集
        if await self._wait_or_stop(10):
            return

        while not self._stop_event.is_set():
            try:
                await catalog_job()
                await cleanup_job()
            except Exception:
                logger.exception("Catalog/i18n/cleanup loop iteration failed")

            last_run_at = datetime.now(UTC)
            while not self._stop_event.is_set():
                interval = 86400
                try:
                    interval = max(300, await interval_provider())
                except Exception:
                    logger.warning("Failed to read catalog sync interval; using fallback 86400s")

                elapsed = (datetime.now(UTC) - last_run_at).total_seconds()
                remaining = max(0.0, float(interval) - elapsed)
                if remaining <= 0.0:
                    break
                outcome = await self._wait_interruptible(remaining, self._catalog_schedule_changed)
                if outcome == "stop":
                    return
                if outcome == "elapsed":
                    break

    async def _run_plan_map_loop(self, plan_map_job: InterruptibleJob) -> None:
        """
        周期性构建全船升级路线可达图（每 3 小时执行一轮，停机时随时优雅中断）。

        @param plan_map_job: 接收 is_stopping 判定回调的路线图采集任务
        """
        # 首次启动延迟 45 秒待主商店及 CCU 基础数据入库后运行
        if await self._wait_or_stop(45):
            return

        while not self._stop_event.is_set():
            try:
                await plan_map_job(self.is_stopping)
            except Exception:
                logger.exception("Upgrade plan map loop iteration failed")
            await self._wait_or_stop(3 * 3600)

    async def _run_scrape_loop(
        self,
        scrape_job: AsyncJob,
        schedule_provider: ScrapeScheduleProvider,
    ) -> None:
        """
        执行长周期 + 官方每日刷新窗口高频监控抓取循环（首次延迟 3 秒后按策略运行）。

        @param scrape_job: CCU 抓取与事件发布任务
        @param schedule_provider: 动态读取抓取调度配置的异步回调
        """
        if await self._wait_or_stop(3):
            return

        last_run_at: datetime | None = None
        while not self._stop_event.is_set():
            initial_schedule = ScrapeScheduleConfig()
            try:
                initial_schedule = await schedule_provider()
            except Exception:
                logger.warning("Failed to read initial scrape schedule; using defaults")

            if (
                last_run_at is None
                and initial_schedule.base_interval_seconds <= 0
                and not initial_schedule.window_enabled
            ):
                # 平时与刷新窗口均被禁用时暂停自动抓取，直到收到停机或配置热更新
                outcome = await self._wait_interruptible(None, self._scrape_schedule_changed)
                if outcome == "stop":
                    return
                continue

            try:
                async with self._scrape_lock:
                    await scrape_job()
            except Exception:
                logger.exception("CCU scrape loop iteration failed")

            last_run_at = datetime.now(UTC)
            while not self._stop_event.is_set():
                schedule = ScrapeScheduleConfig()
                try:
                    schedule = await schedule_provider()
                except Exception:
                    logger.warning("Failed to read scrape schedule; using defaults")

                wait_seconds = compute_next_scrape_wait_seconds(
                    datetime.now(UTC), last_run_at, schedule
                )
                if wait_seconds is not None and wait_seconds <= 0.0:
                    break
                outcome = await self._wait_interruptible(
                    wait_seconds, self._scrape_schedule_changed
                )
                if outcome == "stop":
                    return
                if outcome == "elapsed":
                    break

    async def _wait_interruptible(
        self,
        seconds: float | None,
        change_event: asyncio.Event | None = None,
    ) -> str:
        """
        可中断地等待指定秒数（None 表示无限等待直至事件唤醒），监听停机与配置变更信号。

        @param seconds: 计划睡眠秒数；传入 None 表示仅等待信号唤醒
        @param change_event: 可选配置热变更唤醒事件
        @return: 'stop'（收到停机信号）、'reschedule'（配置变更）或 'elapsed'（正常到期）
        """
        if change_event is None:
            stopped = await self._wait_or_stop(0.0 if seconds is None else seconds)
            return "stop" if stopped else "elapsed"

        stop_task = asyncio.create_task(self._stop_event.wait())
        change_task = asyncio.create_task(change_event.wait())
        timeout_val = None if seconds is None else max(0.0, float(seconds))
        try:
            done, pending = await asyncio.wait(
                {stop_task, change_task},
                timeout=timeout_val,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            if self._stop_event.is_set() or stop_task in done:
                return "stop"
            if change_task in done:
                change_event.clear()
                return "reschedule"
            return "elapsed"
        except asyncio.CancelledError:
            for task in (stop_task, change_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, change_task, return_exceptions=True)
            raise

    async def _wait_or_stop(self, seconds: float) -> bool:
        """
        在指定时长内可中断地睡眠，一旦收到停机信号立即返回 True。

        @param seconds: 计划等待的秒数
        @return: 若因停机信号被提前唤醒返回 True，正常到期返回 False
        """
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=float(seconds))
            return True
        except TimeoutError:
            return False

    async def stop(self, timeout: float = 20.0) -> None:
        """
        通知所有周期循环停止并等待进行中的抓取或清理任务安全退出。

        @param timeout: 等待进行中任务完成的最大秒数
        """
        self._stop_event.set()
        if not self._tasks:
            return
        logger.info("Stopping BackgroundScheduler (%d loop(s))", len(self._tasks))
        done, pending = await asyncio.wait(self._tasks, timeout=timeout)
        if pending:
            logger.warning("Cancelling %d timed-out scheduler loop(s)", len(pending))
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        logger.info("BackgroundScheduler stopped (%d completed cleanly)", len(done))
