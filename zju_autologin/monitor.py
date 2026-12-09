"""后台网络监控：定时检测在线状态，掉线时自动重新认证。

基于 QObject + QThread：worker 移动到工作线程，内部 QTimer 驱动检测循环。
UI 与 worker 之间全部通过信号-槽（跨线程排队调用）交互，不阻塞界面。

另负责：
- GitHub Releases 更新检查（每 24 小时一次）
- 登录连续失败 / 设备数超限时的推送通知（notify.py）
- 每日定时主动重登（应对固定时刻强制过期的场景）
- 网络事件（状态切换）记录到 events.jsonl 供统计面板展示
"""

from __future__ import annotations

import ipaddress
import sys
import time
import urllib.request
from pathlib import Path

from PyQt6.QtCore import QMetaObject, QObject, QTimer, QThread, Qt, pyqtSignal, pyqtSlot

from . import updates
from . import __version__
from .config import Config, append_event, append_usage_snapshot
from .ddns import ddns_enabled, push_ddns
from .net import build_opener, probe_internet
from .power import on_battery
from .i18n import tr
from .notify import send_notification
from .srun import (SrunClient, SrunError, is_auth_rejected,
                   is_transient_portal_error)

# 状态含义（UI 据此着色）：
#   online              已认证，外网可用
#   authed_no_internet  已认证但外网不可用（校园网内部故障）
#   offline             门户可达但未认证（需要登录）
#   no_campus           门户不可达（不在校园网 / 网线没插 / 无线未连接）
#   need_config         未认证且尚未配置账号
#   auth_error          认证被拒（密码错误/设备数超限），不再自动重试
#   login_fail          自动登录失败（临时性错误，退避后重试）

# 这些错误码是"认证被拒"而非临时故障: 置入锁存(auth_error)后不再自动重试,
# 等用户改好密码(保存设置会清除锁存)再试。E2901(ZJU 报 ldap_bind error,
# 基本就是密码不对)必须入列 —— 拿着错误密码反复 bind, 门户侧的账号锁定
# 策略可能直接把账号锁死, 比暂时停止重试严重得多。
_UPDATE_INTERVAL = 24 * 3600
_UPDATE_RETRY_MS = 3600 * 1000  # 更新检查失败后的重试间隔
_HEARTBEAT_INTERVAL = 300  # 死信开关 ping 间隔（秒）
_CAMPUS_TICK_MS = 3000     # 校内直连自愈节拍: 只读注册表, 开销可忽略
_CAMPUS_LOG_GAP = 600      # 「已补回例外」日志的最小间隔(秒), Clash 反复重写时不刷屏
_CAMPUS_GUARD_HEALS = 5    # 10 分钟内被重写这么多次 → 判定 Clash 开了「系统代理守卫」


def _interface_signature() -> str:
    """网卡集合指纹(名称+状态+地址), 变化即网络拓扑变化。纯本地调用。

    注意: PyQt6 的枚举不能直接 int()(会 TypeError), 必须取 .value —— 早期
    实现写的是 int(iface.flags()), 结果是每次都在异常兜底里返回空串,
    网卡变化监听(2s 一次)形同虚设, 切 Wi-Fi 后要等一整个检测间隔才重登。
    """
    try:
        from PyQt6.QtNetwork import QNetworkInterface
    except ImportError:  # 无 QtNetwork: 退化为纯轮询
        return ""
    parts = []
    try:
        for iface in QNetworkInterface.allInterfaces():
            try:
                bits = int(iface.flags().value)
            except AttributeError:  # 非枚举实现
                bits = int(iface.flags())
            addrs = ",".join(e.ip().toString() for e in iface.addressEntries())
            parts.append(f"{iface.name()}:{bits}:{addrs}")
    except Exception:  # noqa: BLE001 - 枚举失败仍退化为纯轮询, 但不吞掉其它逻辑
        return ""
    return "|".join(sorted(parts))


def _duckdns_addresses(portal_ip: str) -> tuple[str, str]:
    """在门户返回的 IP 所属网卡上查找另一种协议的地址；只有单栈时保留门户地址。"""
    from PyQt6.QtNetwork import QNetworkAddressEntry, QNetworkInterface

    primary = ipaddress.ip_address(portal_ip)
    for iface in QNetworkInterface.allInterfaces():
        entries = iface.addressEntries()
        if not any(entry.ip().toString() == str(primary) for entry in entries):
            continue
        candidates = []
        for entry in entries:
            address = ipaddress.ip_address(entry.ip().toString().split("%")[0])
            if address.version == primary.version or address.is_link_local or address.is_loopback:
                continue
            if address.is_multicast or address.is_unspecified:
                continue
            if address.version == 6 and not address.is_global:
                continue
            if entry.isLifetimeKnown() and entry.preferredLifetime().hasExpired():
                continue
            # 同一网卡有多个候选地址时，优先使用操作系统标记为适合注册到 DNS 的地址。
            preferred = entry.dnsEligibility() == QNetworkAddressEntry.DnsEligibilityStatus.DnsEligible
            candidates.append((not preferred, int(address), str(address)))
        if candidates:
            other = min(candidates)[2]
            return (portal_ip, other) if primary.version == 4 else (other, portal_ip)
        break
    return portal_ip, ""


class MonitorWorker(QObject):
    statusChanged = pyqtSignal(dict)
    logLine = pyqtSignal(str)
    updateAvailable = pyqtSignal(str, str)  # 最新版本号, 下载页
    captchaRequired = pyqtSignal()          # 需要人工输入验证码(GUI 弹窗)
    campusState = pyqtSignal(str)           # 校内直连状态(campus.status 的取值)
    notifyTestResult = pyqtSignal(bool, str)  # 测试通知结果(成功?, 说明)

    def __init__(self, config: Config) -> None:
        super().__init__()
        self._config = config
        self._log_dir = Path(config.path).parent  # 服务模式下日志落在配置所在目录
        self._timer: QTimer | None = None
        self._update_timer: QTimer | None = None
        self._busy = False
        self._auth_error = ""
        self._auth_ecode = ""
        self._fail_count = 0
        self._fail_streak = 0
        self._notify_sent = False
        self._prev_state = ""
        self._opener = None
        self._opener_cache: tuple[tuple[str, str], object] | None = None
        self._last_login_attempt = 0.0
        self._last_proactive_date = ""
        self._if_sig = ""
        self._last_heartbeat = 0.0
        self._usage_date = ""
        self._battery_mode_on = False
        self._running = True
        self._captcha_pending = False
        self._hook_family = ""
        self._logged_family = ""
        self._ddns_last_update = None
        self._report_month = ""
        self._update_fail_logged = False
        self._update_retry_pending = False
        self._campus_timer: QTimer | None = None
        self._campus_state = ""
        self._campus_tun = False
        self._campus_last_log = 0.0
        self._campus_heals: list[float] = []
        self._campus_guard_hinted = False

    # ------------------------------------------------------------- 线程入口

    @pyqtSlot()
    def start(self) -> None:
        self._running = True  # stop 后再 start 必须复活, 否则检测被静默跳过
        if self._timer is not None:
            self._timer.start()
            return
        self._timer = QTimer()
        self._timer.setInterval(self._config.interval * 1000)
        self._timer.timeout.connect(self.check_once)
        self._timer.start()
        # 事件驱动网络响应: 2s 轻量监听网卡集合变化(本地系统调用, 零网络流量),
        # Wi-Fi 切换/插拔网线/VPN 起落 → 立即检测, 重登从分钟级降到秒级
        self._if_sig = _interface_signature()
        self._if_timer = QTimer()
        self._if_timer.setInterval(2000)
        self._if_timer.timeout.connect(self._on_interface_change)
        self._if_timer.start()
        self.log(tr("log.monitor_started", n=self._config.interval))
        self.check_once()  # 首次状态检测优先, 不被更新检查的网络等待拖慢
        if self._config.check_updates:
            # 排队执行而非同步调用: 保证 stop() 事件能尽快插入事件循环
            QTimer.singleShot(3000, self.check_updates)
        self._update_timer = QTimer()
        self._update_timer.setInterval(_UPDATE_INTERVAL * 1000)
        self._update_timer.timeout.connect(self.check_updates)
        self._update_timer.start()
        # 月报: 启动后择机看一眼(真正的触发条件在方法内部), 之后每个在线检测周期
        # 都会再看一次, 因此常驻数月的机器也能在每月 1 日发出月报
        QTimer.singleShot(5000, self._maybe_monthly_report)
        # 校内直连自愈: Clash 一开关系统代理就整段重写例外列表, 以前要等一整个
        # 检测间隔(默认 60s)才补回, 这段时间校内站点全打不开。改为 3 秒一拍。
        if sys.platform == "win32":
            self._campus_timer = QTimer()
            self._campus_timer.setInterval(_CAMPUS_TICK_MS)
            self._campus_timer.timeout.connect(self._campus_tick)
            self._campus_timer.start()

    @pyqtSlot()
    def stop(self) -> None:
        self._running = False
        for timer in (self._timer, self._update_timer, getattr(self, "_if_timer", None),
                      self._campus_timer):
            if timer is not None:
                timer.stop()

    # ------------------------------------------------------- UI 触发的槽

    @pyqtSlot()
    def check_once(self) -> None:
        self._do_check(manual=False)

    @pyqtSlot()
    def check_manual(self) -> None:
        self._do_check(manual=True)

    def _on_interface_change(self) -> None:
        """网卡集合变化(切 Wi-Fi/插拔网线/VPN 起落) → 立即检测。"""
        if self._busy or not self._running:
            return
        sig = _interface_signature()
        if sig and sig != self._if_sig:
            self._if_sig = sig
            self.log(tr("log.net_changed"))
            self._do_check(manual=False)

    @pyqtSlot(str, str)
    def login_captcha(self, captcha: str, cookie: str) -> None:
        # 用户已应答: 无论本次能否立刻执行都先解除待验证码锁存
        self._captcha_pending = False
        if self._busy:
            # 正有一次检测在飞: 直接丢弃会让用户输入的验证码石沉大海
            self.log(tr("log.captcha_busy"))
            self.captchaRequired.emit()
            return
        self._busy = True
        try:
            client = self._client()
            result = client.login_with_captcha(
                self._config.username, self._config.get_password(),
                captcha=captcha, cookie=cookie, domain=self._config.domain)
            self._last_login_attempt = time.time()
            if result.get("ok"):
                self._fail_count = 0
                self._auth_error = ""
                self.log(tr("log.login_ok"))
                try:
                    status = client.get_status()
                except SrunError:
                    status = {}
                self._emit("online",
                           username=status.get("username") or result["username"],
                           ip=status.get("ip") or result.get("ip") or "",
                           detail=tr("detail.just_logged"))
            else:
                self.log(tr("log.login_failed", msg=result["msg"]))
                # 码错可重弹
                if str(result.get("resp", {}).get("error", "")) in ("vcode_error", "E2801", "captcha_error"):
                    self._captcha_pending = True
                    self.captchaRequired.emit()
                self._emit("login_fail", username=result["username"], detail=result["msg"])
        except Exception as exc:  # noqa: BLE001 - 异常逸出 Qt slot 会让整个进程 abort
            self.log(tr("log.login_failed", msg=exc))
            self._emit("login_fail", detail=str(exc)[:120])
        finally:
            self._busy = False

    @pyqtSlot()
    def login_now(self) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            self._auth_error = ""
            self._fail_count = 0
            self._do_login()
        finally:
            self._busy = False

    @pyqtSlot(dict)
    def notify_test(self, overrides: dict | None = None) -> None:
        """发送测试通知。overrides 来自设置页当前输入(尚未保存也能测)。"""
        cfg = self._config
        if overrides:
            from types import SimpleNamespace
            data = {**cfg.data, **overrides}
            cfg = SimpleNamespace(**{k: data.get(k) for k in (
                "notify_provider", "notify_key", "smtp_host", "smtp_port",
                "smtp_user", "smtp_pass", "smtp_to")})
        opener = self._opener or build_opener(self._config.proxy_mode, self._config.proxy_url)
        ok, msg = send_notification(cfg, tr("app.name"), tr("notify.test_body"),
                                    opener=opener)
        self.log(tr("notify.test_done", msg=msg))
        self.notifyTestResult.emit(bool(ok), str(msg))

    @pyqtSlot(int)
    def apply_interval(self, seconds: int) -> None:
        seconds = max(10, min(600, int(seconds)))
        if self._timer is not None:
            self._timer.setInterval(seconds * 1000)
        self.log(tr("log.interval_changed", n=seconds))

    @pyqtSlot()
    def clear_auth_error(self) -> None:
        self._auth_error = ""
        self._auth_ecode = ""

    def _ping_heartbeat(self) -> None:
        """死信开关：在线时定期 ping 外部 URL，机器失联由外部服务报警。"""
        url = (self._config.heartbeat_url or "").strip()
        if not url:
            return
        now = time.time()
        if now - self._last_heartbeat < _HEARTBEAT_INTERVAL:
            return
        self._last_heartbeat = now
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ZJU-AutoLogin"})
            (self._opener or build_opener(self._config.proxy_mode, self._config.proxy_url)) \
                .open(req, timeout=6).close()
        except Exception as exc:  # noqa: BLE001 - 心跳失败仅记录
            self.log(tr("log.heartbeat_fail", msg=exc))

    def _adjust_interval_for_power(self) -> None:
        """笔记本电池供电时把检测间隔放慢一倍，插电恢复。"""
        if not self._config.battery_mode or self._timer is None:
            return
        base = self._config.interval
        want = base * 2 if on_battery() else base
        if want != self._timer.interval() // 1000:
            self._timer.setInterval(want * 1000)
        if want != base and not self._battery_mode_on:
            self.log(tr("log.battery_mode", n=want))
            self._battery_mode_on = True
        elif want == base and self._battery_mode_on:
            self.log(tr("log.plugged_mode", n=base))
            self._battery_mode_on = False

    @pyqtSlot()
    def check_updates(self) -> None:
        self._check_updates(manual=False)

    @pyqtSlot()
    def check_updates_manual(self) -> None:
        self._check_updates(manual=True)

    def _check_updates(self, manual: bool) -> None:
        """检查更新。自动: 启动 3s 后 + 每 24h; 手动: 托盘「检查更新」。

        失败(无网/限流)不再静默吞掉等 24h —— 那会让人一直收不到新版本:
        自动模式记一次日志并 1 小时后重试, 手动模式必定给出结果。
        """
        if not self._config.check_updates and not manual:
            return
        newer, version, url = updates.check_newer(
            opener=build_opener(self._config.proxy_mode, self._config.proxy_url))
        if newer:
            self.log(tr("log.update_found", version=version))
            self._update_fail_logged = False
            self.updateAvailable.emit(version, url)
            return
        err = updates.LAST_CHECK_ERROR
        if err:
            if manual or not self._update_fail_logged:
                self._update_fail_logged = True
                self.log(tr("log.update_check_fail", msg=err))
            # 1h 后重试, 但同一时刻只挂一个: 以前每次失败都新挂一个 singleShot,
            # 长期连不上 GitHub 的机器(校内机房)每天的定时检查都会再多出一条
            # "每小时重试"链, 跑一个月就是每小时 30 次请求
            if not self._update_retry_pending:
                self._update_retry_pending = True
                QTimer.singleShot(_UPDATE_RETRY_MS, self._retry_update_check)
        elif manual:
            self._update_fail_logged = False
            self.log(tr("log.update_latest", version=__version__))

    def _retry_update_check(self) -> None:
        self._update_retry_pending = False
        if self._running:
            self.check_updates()

    # --------------------------------------------------------------- 内部

    def _client(self) -> SrunClient:
        return SrunClient(base_url=self._config.base_url, ac_id=self._config.ac_id)

    def _get_opener(self):
        """按当前代理设置取 opener; 设置没变就复用同一份。

        build_opener("system") 每次调用都会重新读取 Windows 代理注册表并新建
        一整套 handler, 而保活每分钟跑一轮 —— 复用它既省掉每分钟一次的注册表
        往返, 也避免 handler 链里原生内存反复分配。
        """
        mode = self._config.proxy_mode
        url = self._config.proxy_url
        cached = self._opener_cache
        if cached is not None and cached[0] == (mode, url):
            return cached[1]
        opener = build_opener(mode, url)
        self._opener_cache = ((mode, url), opener)
        return opener

    def _maybe_push(self, title_key: str, body: str) -> None:
        if self._notify_sent:
            return
        if (self._config.data.get("notify_provider") or "none") == "none":
            return  # 用户没配通知渠道: 这是正常状态, 不该刷"推送失败: notify disabled"
        ok, msg = send_notification(self._config, tr(title_key), body, opener=self._opener)
        if ok:
            self._notify_sent = True
            self.log(tr("notify.sent"))
        else:
            self.log(tr("notify.failed", msg=msg))

    def _reset_notify(self) -> None:
        self._notify_sent = False
        self._fail_streak = 0

    def _should_proactive_relogin(self) -> bool:
        cfg = self._config
        if not cfg.proactive_relogin:
            return False
        try:
            hh, mm = str(cfg.proactive_time or "03:00").split(":")
            target = time.strptime(f"{int(hh):02d}:{int(mm):02d}", "%H:%M")
        except (ValueError, AttributeError):
            return False
        now = time.localtime()
        now_mark = f"{now.tm_year:04d}-{now.tm_mon:02d}-{now.tm_mday:02d}"
        if self._last_proactive_date == now_mark:
            return False
        now_secs = now.tm_hour * 3600 + now.tm_min * 60
        target_secs = target.tm_hour * 3600 + target.tm_min * 60
        return now_secs >= target_secs

    def _campus_tick(self) -> None:
        if self._running:
            self._ensure_campus_direct(detect_tun=False)

    def _ensure_campus_direct(self, detect_tun: bool = True) -> None:
        """校内直连(Clash 系统代理兼容): 保持 Windows 代理例外里有校内条目。

        Clash 每次开关系统代理都会整段重写例外列表, 因此周期性检查、缺了就补
        (3 秒节拍 + 每轮检测); 日志按状态变化/时间间隔节流, 不刷屏。
        detect_tun=False 时沿用上次 TUN 判定(枚举网卡比读注册表重, 只随检测周期做)。
        """
        from . import campus
        cfg = self._config
        before = list(cfg.data.get("campus_bypass_applied") or [])
        try:
            event = campus.ensure(cfg, detect_tun=detect_tun)
            if detect_tun:
                # 不能由 ensure 的返回值推断 TUN: 写入例外成功时它会先返回
                # "applied", 于是刚检测到的 TUN 会被清掉, 界面永远显示"已生效"。
                self._campus_tun = campus.tun_mode()
            state = campus.status(cfg, tun=self._campus_tun)
        except Exception:  # noqa: BLE001 - 注册表/权限异常不影响保活主流程
            return
        if list(cfg.data.get("campus_bypass_applied") or []) != before:
            cfg.save()  # 记账落盘(撤销时只删自己的条目); 未变化不写盘
        now = time.time()
        if event == "applied":
            self._campus_heals = [t for t in self._campus_heals if now - t < 600] + [now]
            if now - self._campus_last_log >= _CAMPUS_LOG_GAP:
                self._campus_last_log = now
                entries = ", ".join(campus.desired_entries(cfg))
                self.log(tr("log.campus_bypass_applied", entries=entries))
            if (len(self._campus_heals) >= _CAMPUS_GUARD_HEALS
                    and not self._campus_guard_hinted):
                self._campus_guard_hinted = True
                self.log(tr("log.campus_guard_hint",
                            entries=";".join(campus.desired_entries(cfg))))
        elif event == "removed":
            self._campus_last_log = now
            self.log(tr("log.campus_bypass_removed"))
        elif event == "remove_failed":
            # 条目没删掉(权限/杀软拦截): 节流提示一次, 不要每 3 秒刷屏
            if now - self._campus_last_log >= _CAMPUS_LOG_GAP:
                self._campus_last_log = now
                self.log(tr("log.campus_bypass_remove_failed"))
        if state != self._campus_state:
            self._campus_state = state
            if state == "pac":
                self.log(tr("log.campus_pac_hint"))
            elif state == "tun":
                self.log(tr("log.campus_tun_hint"))
            self.campusState.emit(state)

    def campus_state(self) -> str:
        return self._campus_state

    def _do_check(self, manual: bool) -> None:
        if self._busy or not self._running:
            return
        self._busy = True
        try:
            self._adjust_interval_for_power()
            self._ensure_campus_direct()
            self._opener = self._get_opener()
            client = self._client()
            try:
                status = client.get_status()
            except (SrunError, OSError) as first_exc:
                # 非 gaierror 的 DNS OSError、VPN 切换线路等瞬断: 1.5s 后快速
                # 重试一次, 仍失败才判定无校园网。只捕 SrunError 会让状态机
                # 静默停更(UI 停在上一帧的"在线"), 比误报更糟。
                self.log(tr("log.portal_retry"))
                time.sleep(1.5)
                try:
                    status = client.get_status()
                except (SrunError, OSError):
                    self._emit("no_campus", detail=str(first_exc))
                    return

            if not status["online"] and status.get("unknown"):
                # 门户没给出在线状态(典型: speed_limit_error —— 本机在线但被限速)。
                # 外网通就按在线处理: 以前当离线会每分钟拿真实账号重登一次,
                # 既刷爆 events.jsonl, 又有触发门户锁号的风险。
                if probe_internet(opener=self._opener):
                    self._fail_count = 0
                    self._auth_error = ""
                    self._auth_ecode = ""
                    self._emit("online", detail=tr("detail.portal_unknown"))
                    return
                # 外网也不通: 回到常规登录路径(带指数退避), 这是恢复通道
            elif not status["online"]:
                if not self._config.username or not self._config.refresh_password():
                    self._emit("need_config", detail=tr("detail.need_config"))
                    return
                if not self._config.auto_login and not manual:
                    self._emit("offline", detail=tr("detail.offline_manual"))
                    return
                if self._auth_error and not manual:
                    self._emit("auth_error", detail=self._auth_error,
                               ecode=self._auth_ecode)
                    return
                if manual:
                    # 用户主动"立即检测/登录"= 要求重试: 清掉旧锁存, 否则一次
                    # 临时失败后下一轮又会拿旧的密码错状态盖回去。
                    self._auth_error = ""
                    self._auth_ecode = ""
                # 连续失败后指数退避（60s 起步，封顶 10 分钟）
                backoff = min(60 * (2 ** min(self._fail_count, 4)), 600)
                if not manual and time.time() - self._last_login_attempt < backoff:
                    self._emit("offline", detail=tr("detail.wait_retry"))
                    return
                self._last_login_attempt = time.time()
                self._emit("checking", detail=tr("detail.logging_in"))
                self._do_login(client=client)
                return

            # 已认证：校验外网连通性（按代理设置路由）
            if probe_internet(opener=self._opener):
                self._fail_count = 0
                self._auth_error = ""
                self._auth_ecode = ""
                self._ping_heartbeat()
                self._push_ddns_if_changed(status.get("ip", ""))
                self._run_hooks("online")
                self._boot_notify(status)
                all_bytes = int(status.get("all_bytes") or 0)
                if all_bytes > 0:
                    today = time.strftime("%Y-%m-%d")
                    if today != self._usage_date:
                        self._usage_date = today
                        append_usage_snapshot(all_bytes, self._log_dir)
                if self._notify_sent and self._config.notify_recovery:
                    self._maybe_push_recovery(status.get("ip") or "")
                self._reset_notify()
                self._maybe_monthly_report()
                # 每日定时主动重登（成功后走登录路径刷新状态）
                if self._should_proactive_relogin() and not self._auth_error:
                    self.log(tr("log.proactive"))
                    # 每天只主动试一次: 以前"成功才记日期", 失败就每轮重试,
                    # 配合每轮清零的通知去重会变成一分钟一条失败+恢复推送
                    self._last_proactive_date = time.strftime("%Y-%m-%d")
                    if self._do_login(client=client):
                        return
                self._check_traffic_limit(int(status.get("all_bytes") or 0))
                latency_ms = status.get("latency_ms")
                detail_online = tr("detail.online_ok")
                if latency_ms is not None:
                    detail_online += f" · {latency_ms}ms"
                self._emit(
                    "online",
                    username=status["username"],
                    ip=status["ip"],
                    login_time=status.get("login_time", ""),
                    detail=detail_online,
                    billing=status.get("billing", ""),
                    all_bytes=status.get("all_bytes", 0),
                )
            else:
                self._emit(
                    "authed_no_internet",
                    username=status["username"],
                    ip=status["ip"],
                    detail=tr("detail.authed_no_internet"),
                )
        except Exception as exc:  # noqa: BLE001 - 兜底: 异常逸出 Qt slot 会终止 worker 线程
            self.log(f"{tr('err.unknown')}: {exc}")
        finally:
            self._busy = False

    def _maybe_push_recovery(self, ip: str) -> None:
        ok, msg = send_notification(
            self._config,
            tr("notify.recovery_title"),
            tr("notify.recovery_body", ip=ip or "-"),
            opener=self._opener,
        )
        self.log(tr("notify.recovery_sent") if ok else tr("notify.failed", msg=msg))

    def _auto_kick_and_retry(self, client: SrunClient, current_ip: str) -> bool:
        """设备超限时自动踢掉最旧的其他在线设备并重登一次。

        本机设备永不踢; 每轮最多踢一台, 避免连环误伤。
        """
        try:
            devices = client.list_online_devices(
                self._config.username, self._config.get_password(), self._config.domain)
        except Exception:  # noqa: BLE001
            return False
        others = [d for d in devices
                  if d.get("ip") and d.get("ip") != current_ip]
        if not others:
            return False
        oldest = min(others, key=lambda d: d.get("add_time") or 0)
        ip = oldest.get("ip", "")
        ok, _detail = client.kick_device(self._config.username + self._config.domain, ip)
        if not ok:
            return False
        since = time.strftime("%m-%d %H:%M", time.localtime(oldest.get("add_time") or 0))
        self.log(tr("log.autokick", ip=ip, since=since))
        result = client.login(self._config.username, self._config.get_password(),
                              domain=self._config.domain)
        if result.get("ok"):
            self._fail_count = 0
            self._auth_error = ""
            self._auth_ecode = ""
            self.log(tr("log.login_ok"))
            self._emit("online", username=result.get("username") or self._config.username,
                       ip=result.get("ip") or current_ip,
                       detail=tr("detail.just_logged"))
            return True
        return False

    def _login_request(self, client: SrunClient) -> dict:
        """发一次登录请求, 异常也翻译成统一结果(防异常逸出 Qt slot)。"""
        try:
            return client.login(
                self._config.username,
                self._config.get_password(),
                domain=self._config.domain,
            )
        except SrunError as exc:
            return {"ok": False, "msg": str(exc), "username": "", "ip": "", "resp": {}}
        except Exception as exc:  # noqa: BLE001 - keyring/OSError 等兜底
            return {"ok": False, "msg": str(exc), "username": "", "ip": "", "resp": {}}

    def _do_login(self, client: SrunClient | None = None) -> bool:
        client = client or self._client()
        self.log(tr("log.logging_in", username=self._config.username + self._config.domain))
        result = self._login_request(client)
        # BAS 应答超时(BAS respond timeout)是门户侧临时故障: 隔两秒重试一次通常
        # 就恢复。落到 60s 起步的指数退避里, 一次偶发超时会让掉线恢复慢上一分钟。
        if not result.get("ok") and is_transient_portal_error(result.get("resp")):
            self.log(tr("log.portal_busy_retry"))
            time.sleep(2.0)
            result = self._login_request(client)
        if result.get("ip_adjusted") or result.get("adjusted"):
            # 记录门户实际识别的地址, 便于排查"本机 IP 探测错误/换楼换 AC"类问题
            self.log(tr("log.portal_identity",
                        ip=result.get("ip") or "-", ac_id=result.get("ac_id") or "-"))
        self._last_login_attempt = time.time()

        if result["ok"]:
            self._fail_count = 0
            self._auth_error = ""
            self.log(tr("log.login_ok"))
            try:
                status = client.get_status()
            except SrunError:
                status = {}
            # 回读会话 domain: 运营商用户首次登录后自动补全后缀(下次免填)。
            # 刚查到的 status 已带 domain, 以前这里又整轮重查一次门户, 白白多一次请求
            sess_domain = str(status.get("domain") or "") if status.get("online") else ""
            if sess_domain and not self._config.domain:
                self._config.domain = sess_domain
                self._config.save()
                self.log(tr("log.domain_backfilled", domain=sess_domain))
            self._emit(
                "online",
                username=status.get("username") or result["username"],
                ip=status.get("ip") or result.get("ip") or "",
                login_time=status.get("login_time", ""),
                detail=tr("detail.just_logged"),
                billing=status.get("billing", ""),
                all_bytes=status.get("all_bytes", 0),
            )
            return True

        resp = result.get("resp", {})
        err_code = str(resp.get("error", ""))
        msg = result["msg"]
        self.log(tr("log.login_failed", msg=msg))
        self._fail_streak += 1

        if err_code == "E2620":
            # 设备数超限: 自动踢号(可选)踢掉最旧的其他设备后重试一次
            if self._config.auto_kick and client is not None:
                if self._auto_kick_and_retry(client, result.get("ip", "")):
                    return True
            self._auth_error = msg
            self._auth_ecode = "E2620"
            self._fail_count = 0
            self._emit("auth_error", username=result["username"], detail=msg, ecode="E2620")
            self._maybe_push("notify.limit_title", tr("notify.limit_body", msg=msg))
            return False
        if err_code in ("vcode_error", "E2801", "captcha_error"):
            # 验证码: 需要人工输入图片码(GUI 弹窗)。只在上升沿发信号——
            # 每轮都发会让弹窗在用户还没输完时叠成一摞。
            self.log(tr("log.captcha_needed") if not self._captcha_pending
                     else tr("log.captcha_waiting"))
            if not self._captcha_pending:
                self._captcha_pending = True
                self.captchaRequired.emit()
            self._emit("login_fail", username=result["username"], detail=msg)
            return False
        if is_auth_rejected(resp, msg):
            self._auth_error = msg
            self._auth_ecode = err_code
            self._fail_count = 0
            self._emit("auth_error", username=result["username"], detail=msg)
            self._maybe_push("notify.fail_title", tr("notify.fail_body", msg=msg))
            return False

        self._fail_count += 1
        if self._fail_streak >= self._config.notify_threshold:
            self._maybe_push("notify.fail_title", tr("notify.fail_body", msg=msg))
        self._emit("login_fail", username=result["username"], detail=msg)
        return False

    # ------------------------------------------------- DDNS/钩子/月报

    def _push_ddns_if_changed(self, ip: str) -> None:
        """IP 变化或登录成功后更新 DDNS 解析(静默, 失败仅记日志)。"""
        if not ip or not ddns_enabled(self._config):
            return
        ipv6 = ""
        if self._config.ddns_provider == "duckdns":
            try:
                ip, ipv6 = _duckdns_addresses(ip)
            except ValueError:
                self.log("DDNS: invalid portal IP")
                return
        target = (self._config.ddns_provider, self._config.ddns_domain, ip, ipv6)
        if target == self._ddns_last_update:
            return  # IP 未变
        if ipv6:
            ok, detail = push_ddns(self._config, ip, opener=self._opener, ipv6=ipv6)
        else:
            ok, detail = push_ddns(self._config, ip, opener=self._opener)
        if self._config.ddns_provider == "duckdns":
            detail += " [" + ", ".join(addr for addr in (ip, ipv6) if addr) + "]"
        # 成功才记账: 失败还记下来的话, 换 IP 后第一次推送失败就再也不会重试,
        # 域名会一直指向旧地址(这个功能存在的意义就是防止这种情况)
        if ok:
            self._ddns_last_update = target
        self.log(tr("log.ddns_result", domain=self._config.ddns_domain, detail=detail))

    def _run_hooks(self, event: str) -> None:
        """状态变化钩子: 执行用户命令(超时 30s, 输出进日志)。"""
        cmd = (self._config.data.get(f"hook_on_{event}") or "").strip()
        if not cmd:
            return
        try:
            import subprocess
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                               timeout=30, encoding="utf-8", errors="replace")
            out = (r.stdout or r.stderr or "").strip()[:120]
            self.log(tr("log.hook_run", event=event, code=r.returncode) +
                      (f" | {out}" if out else ""))
        except Exception as exc:  # noqa: BLE001 - 钩子失败不影响主流程
            self.log(tr("log.hook_fail", event=event, err=str(exc)[:80]))

    def _boot_notify(self, status: dict) -> None:
        """重启后首次在线: 推送带 IP(远程用户知道何时/连哪)。"""
        if getattr(self, "_boot_notified", False):
            return
        self._boot_notified = True
        ip = status.get("ip", "")
        if self._config.notify_provider != "none" and not self._notify_sent:
            self._maybe_push("notify.boot_title", tr("notify.boot_body", ip=ip))

    def _maybe_monthly_report(self) -> None:
        """每月首日推送上月网络统计。

        以前只在启动后 5 秒跑一次: 常驻数月的机器(保活的主要用法)永远收不到
        月报, 而在 20 号重启一次就会补发。现在每个在线检测周期都看一眼,
        用 last_month_report 记住本月已发。
        """
        if not self._config.monthly_report:
            return
        now = time.localtime()
        if now.tm_mday != 1:
            return  # 只在每月 1 日发
        this_month = time.strftime("%Y-%m", now)
        if self._report_month == this_month or self._config.data.get("last_month_report") == this_month:
            return
        prev = time.localtime(time.mktime((now.tm_year, now.tm_mon, 1, 0, 0, 0, 0, 0, -1)) - 86400)
        prev_month = time.strftime("%Y-%m", prev)
        from .config import read_events
        events = read_events(5000, self._log_dir)
        month_events = [e for e in events
                        if time.strftime("%Y-%m", time.localtime(e.get("ts") or 0)) == prev_month]
        drops = sum(1 for e in month_events if e.get("event") in ("offline", "no_campus"))
        self._report_month = this_month
        self._config.data["last_month_report"] = this_month
        self._config.save()
        if not month_events:
            return  # 上月一条事件都没有 → 无需打扰
        self.log(tr("log.monthly", n=drops))
        if self._config.notify_provider != "none":
            self._maybe_push("notify.monthly_title", tr("notify.monthly_body", n=drops))

    def _check_traffic_limit(self, all_bytes: int) -> None:
        """月度流量上限提醒：超过用户设定值时每月推送一次。"""
        cfg = self._config
        limit_gb = float(cfg.traffic_limit_gb or 0)
        if limit_gb <= 0 or all_bytes <= 0:
            return
        used_gb = all_bytes / 1024 ** 3
        if used_gb < limit_gb:
            return
        month = time.strftime("%Y-%m")
        if cfg.last_traffic_alert == month:
            return
        cfg.last_traffic_alert = month
        cfg.save()
        used = f"{used_gb:.2f} GB"
        self.log(tr("log.traffic_alert", used=used, limit=f"{limit_gb:g} GB"))
        self._maybe_push("notify.traffic_title",
                         tr("notify.traffic_body", used=used, limit=f"{limit_gb:g} GB"))

    # 在线族 / 掉线族: 钩子触发与「掉线次数」统计只看族间跃迁,
    # checking 这类轮内中间态既不算在线也不算掉线
    _ONLINE_FAMILY = frozenset({"online", "authed_no_internet"})
    _DOWN_FAMILY = frozenset({"offline", "no_campus", "need_config",
                              "auth_error", "login_fail"})

    def _family(self, state: str) -> str:
        if state in self._ONLINE_FAMILY:
            return "online"
        if state in self._DOWN_FAMILY:
            return "down"
        return ""

    def _emit(self, state: str, username: str = "", ip: str = "",
              login_time: str = "", detail: str = "", ecode: str = "",
              billing: str = "", all_bytes: int = 0) -> None:
        if state != self._prev_state:
            # 只把「在线族 ↔ 掉线族」的真实跃迁落盘: checking/login_fail 是轮内
            # 中间态, 一次掉线会重试几十次, 逐态记录会让「掉线次数」虚高数十倍,
            # 也会把 events.jsonl 冲掉; 钩子同理, 只在族间跃迁时触发一次。
            family = self._family(state)
            if family and family != self._hook_family:
                self._hook_family = family
                self._run_hooks("online" if family == "online" else "offline")
            if family and family != self._logged_family:
                self._logged_family = family
                # login_fail 是"掉线族"的入口态(第一次失败时还来不及走到 offline),
                # 落盘时统一记成 offline: 统计面板与月报都按 offline/no_campus 计数
                append_event("offline" if state == "login_fail" else state,
                             detail, self._log_dir)
            self._prev_state = state
        self.statusChanged.emit({
            "state": state,
            "username": username or (self._config.username + self._config.domain),
            "ip": ip,
            "login_time": login_time,
            "detail": detail,
            "ecode": ecode,
            "billing": billing,
            "all_bytes": all_bytes,
            "ts": time.time(),
        })

    def log(self, message: str) -> None:
        self.logLine.emit(time.strftime("[%H:%M:%S] ") + message)


class Monitor(QObject):
    """对 UI 暴露的控制器：封装 worker 线程生命周期，全部走信号-槽。"""

    statusChanged = pyqtSignal(dict)
    logLine = pyqtSignal(str)
    updateAvailable = pyqtSignal(str, str)
    captchaRequired = pyqtSignal()
    campusState = pyqtSignal(str)
    notifyTestResult = pyqtSignal(bool, str)

    checkRequested = pyqtSignal()
    loginRequested = pyqtSignal()
    captchaLoginRequested = pyqtSignal(str, str)
    intervalChanged = pyqtSignal(int)
    credentialsChanged = pyqtSignal()
    notifyTestRequested = pyqtSignal(dict)
    updateCheckRequested = pyqtSignal()

    def __init__(self, config: Config, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._thread = QThread(self)
        self._worker = MonitorWorker(config)
        self._worker.moveToThread(self._thread)

        self._worker.statusChanged.connect(self.statusChanged)
        self._worker.logLine.connect(self.logLine)
        self._worker.updateAvailable.connect(self.updateAvailable)
        self._worker.captchaRequired.connect(self.captchaRequired)
        self._worker.campusState.connect(self._on_campus_state)
        self._worker.notifyTestResult.connect(self.notifyTestResult)
        self._campus_state = ""

        self.checkRequested.connect(self._worker.check_manual)
        self.loginRequested.connect(self._worker.login_now)
        self.captchaLoginRequested.connect(self._worker.login_captcha)
        self.intervalChanged.connect(self._worker.apply_interval)
        self.credentialsChanged.connect(self._worker.clear_auth_error)
        self.notifyTestRequested.connect(self._worker.notify_test)
        self.updateCheckRequested.connect(self._worker.check_updates_manual)
        self._thread.started.connect(self._worker.start)

    def start(self) -> None:
        self._thread.start()

    def _on_campus_state(self, state: str) -> None:
        self._campus_state = state  # 主线程缓存, 设置窗打开时直接读
        self.campusState.emit(state)

    def campus_state(self) -> str:
        return self._campus_state

    def stop(self) -> None:
        # 异步请求停止: 绝不在主线程同步等待工作线程的长网络操作
        # (否则托盘退出时界面冻结数秒到数十秒); 残留线程由 main.py 的
        # 进程级退出兜底, 所有数据均已即时落盘。
        QMetaObject.invokeMethod(self._worker, "stop", Qt.ConnectionType.QueuedConnection)
        self._thread.quit()
        # 不 terminate: TerminateThread 可能在持 GIL/写盘中途打断, 造成进程
        # 假死或文件损坏; 残留线程由 main.py 的 os._exit 进程级兜底
        self._thread.wait(300)

    # UI 调用的公开方法（发信号 → 排队到工作线程执行）

    def check_once(self) -> None:
        self.checkRequested.emit()

    def login_now(self) -> None:
        self.loginRequested.emit()

    def notify_test(self, overrides: dict | None = None) -> None:
        self.notifyTestRequested.emit(dict(overrides or {}))

    def check_updates_now(self) -> None:
        """手动检查更新(托盘菜单): 结果一定写进日志。"""
        self.updateCheckRequested.emit()

    def login_with_captcha(self, captcha: str, cookie: str) -> None:
        """GUI 验证码弹窗回调: 带码重登。"""
        self.captchaLoginRequested.emit(captcha, cookie)

    def config_updated(self) -> None:
        self.intervalChanged.emit(self._config.interval)
        self.credentialsChanged.emit()
