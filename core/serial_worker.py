"""SerialWorker：后台线程处理串口收发，通过 Qt Signal 上报主线程。

串口读取在 QThread.run() 中完成，数据进入队列，由 UI 按预算消费。
同一连接只有一个后台写线程，读线程在释放句柄前等待写线程退出。
异步打开线程只提交结果，UI 验证请求编号后启动读取。
"""
from __future__ import annotations

from collections import deque
from threading import Condition, Lock, RLock, Thread
import time
from typing import Optional

import serial
import serial.tools.list_ports
from PySide6.QtCore import QThread, Signal, Slot, Qt
import logging
from config.runtime import SERIAL_READ_TIMEOUT_MS, TX_QUEUE_MAX_BYTES, TX_QUEUE_MAX_ITEMS
from utils.diagnostics import event, recover


class SerialWorker(QThread):
    _open_completed = Signal(int)
    _state_report = Signal(int, bool, str)
    _tx_ready = Signal()
    received_ready = Signal()
    sent = Signal(int)
    echo_requested = Signal(bytes, bool)
    state_changed = Signal(bool, str)  # (is_open, message)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._serial: Optional[serial.Serial] = None
        self._running = False
        self._lifecycle_lock = RLock()
        self._io_lock = RLock()
        self._tx_condition = Condition(self._io_lock)
        self._tx_queue: deque[tuple[bytes, bool, bool]] = deque()
        self._tx_pending_bytes = 0
        self._tx_completed: list[tuple[int, bytes, bool]] = []
        self._tx_ready.connect(self._deliver_sent, Qt.ConnectionType.QueuedConnection)
        self._generation = 0
        self._opener = None
        self._pending_open = None
        self._open_completed.connect(self._finish_open, Qt.ConnectionType.QueuedConnection)
        self._state_report.connect(self._deliver_state, Qt.ConnectionType.QueuedConnection)
        self._seconds_per_byte = 0.0
        self._rx_lock = Lock()
        self._rx_chunks: deque[tuple[bytes, float, float]] = deque()
        self._rx_offset = 0  # 首块分批取走时保留偏移，避免反复复制尚未消费的尾部。
        self._rx_pending_bytes = 0
        self._rx_total_bytes = 0
        self._rx_notify_pending = False

    def _enqueue_received(self, data: bytes, ts_read: float, sec_per_byte: float) -> None:
        notify = False
        with self._rx_lock:
            self._rx_chunks.append((data, ts_read, sec_per_byte))
            self._rx_pending_bytes += len(data)
            self._rx_total_bytes += len(data)
            if not self._rx_notify_pending:
                self._rx_notify_pending = True
                notify = True
        if notify:
            self.received_ready.emit()

    def take_received(self, max_bytes: int, max_chunks: int | None = None) -> tuple[list[tuple[bytes, float, float]], bool]:
        chunks: list[tuple[bytes, float, float]] = []
        taken = 0
        max_bytes = max(1, max_bytes)
        if max_chunks is not None:
            max_chunks = max(1, max_chunks)
        with self._rx_lock:
            while self._rx_chunks and taken < max_bytes and (max_chunks is None or len(chunks) < max_chunks):
                data, ts_read, sec_per_byte = self._rx_chunks[0]
                start = self._rx_offset
                end = min(len(data), start + max_bytes - taken)
                if end == len(data):
                    self._rx_chunks.popleft()
                    self._rx_offset = 0
                else:
                    self._rx_offset = end
                    ts_read -= (len(data) - end) * sec_per_byte
                chunks.append((data[start:end], ts_read, sec_per_byte))
                taken += end - start
            self._rx_pending_bytes -= taken
            has_more = bool(self._rx_chunks)
            if not has_more:
                self._rx_notify_pending = False
        return chunks, has_more

    def pending_received_bytes(self) -> int:
        with self._rx_lock:
            return self._rx_pending_bytes

    def total_received_bytes(self) -> int:
        with self._rx_lock:
            return self._rx_total_bytes

    # ---------- 公共接口 ----------
    @staticmethod
    def list_ports() -> list[tuple[str, str]]:
        """返回可用串口列表 [(display_text, device_name), ...]，排除 COM1。"""
        ports = []
        for p in serial.tools.list_ports.comports():
            if p.device == "COM1":
                continue
            desc = p.description or ""
            display = f"{p.device} - {desc}" if desc else p.device
            ports.append((display, p.device))
        return ports

    def is_open(self) -> bool:
        with self._io_lock:
            return self._serial is not None and self._serial.is_open and self._running

    def is_busy(self) -> bool:
        with self._lifecycle_lock:
            return (self.isRunning() or self._pending_open is not None
                    or (self._opener is not None and self._opener.is_alive()))

    @Slot(int, bool, str)
    def _deliver_state(self, generation: int, connected: bool, message: str) -> None:
        if generation == self._generation:
            self._deliver_sent()
            self.state_changed.emit(connected, message)

    @staticmethod
    def _close_handle(ser) -> None:
        if ser is not None:
            try:
                ser.close()
            except Exception:
                event(logging.ERROR, "关闭串口句柄失败", key="serial.close", exc_info=True)

    def _stop_current_connection(self, timeout_ms: int = 2000) -> bool:
        deadline = time.monotonic() + timeout_ms / 1000
        with self._lifecycle_lock, self._tx_condition:
            self._generation += 1
            self._running = False
            self._tx_condition.notify()
            pending = self._pending_open
            self._pending_open = None
            opener = self._opener
        if pending is not None and pending[1] is not None:
            # 打开成功但 UI 尚未领取句柄，取消时同样不要在 UI 线程关闭驱动。
            previous_opener = opener

            def close_pending() -> None:
                previous_opener.join()
                self._close_handle(pending[1])

            opener = self._opener = Thread(target=close_pending, name="uart-serial-cancel-open", daemon=True)
            opener.start()
        if opener is not None:
            opener.join(max(0.0, deadline - time.monotonic()))
        stopped = not self.isRunning() or self.wait(max(0, int((deadline - time.monotonic()) * 1000)))
        stopped = stopped and (opener is None or not opener.is_alive())
        if stopped:
            recover("serial.stop_timeout")
        elif timeout_ms > 0:
            event(logging.ERROR, "等待串口线程停止超时", key="serial.stop_timeout")
        return stopped

    def close(self, timeout_ms: int = 2000) -> bool:
        was_active = self.is_busy() or self.is_open()
        stopped = self._stop_current_connection(timeout_ms)
        # 写完成通知可能仍在 Qt 事件队列中。先交付结果，再让界面结束日志会话。
        self._deliver_sent()
        self.state_changed.emit(False, "已断开")
        if was_active:
            event(logging.INFO, f"串口关闭，线程已停止={stopped}")
        return stopped

    def _prepare_open(self) -> int | None:
        # 所有连接入口在 UI 线程调用；未结束的请求不能被后一次重连覆盖。
        if self.is_busy():
            return None
        # 异常断开后有可能先发起新连接，再收到上一代排队中的完成通知。
        self._deliver_sent()
        self._generation += 1
        return self._generation

    def _create_connection(self, cfg: dict):
        return serial.Serial(**cfg, timeout=SERIAL_READ_TIMEOUT_MS / 1000)

    def _activate(self, generation: int, ser, cfg: dict) -> bool:
        if generation != self._generation:
            self._close_handle(ser)
            return False
        parity_bits = 0 if cfg["parity"] in ("N", "n") else 1
        bits = 1.0 + cfg["bytesize"] + cfg["stopbits"] + parity_bits
        with self._io_lock:
            self._serial = ser
            self._seconds_per_byte = bits / cfg["baudrate"] if cfg["baudrate"] > 0 else 0.0
            self._running = True
        self.start()
        recover("serial.open")
        recover("serial.read")
        recover("serial.send")
        event(logging.INFO, f"串口连接成功 {cfg}")
        self.state_changed.emit(True, f"{cfg['port']} @ {cfg['baudrate']} 已连接")
        return True

    def open(self, port: str, baudrate: int, bytesize: int = 8,
             stopbits: float = 1, parity: str = "N") -> bool:
        if self.is_open():
            return True
        generation = self._prepare_open()
        if generation is None:
            return False
        cfg = dict(port=port, baudrate=baudrate, bytesize=bytesize, stopbits=stopbits, parity=parity)
        try:
            ser = self._create_connection(cfg)
        except Exception as exc:
            event(logging.ERROR, f"打开串口失败 {cfg}", key="serial.open", exc_info=True)
            self.state_changed.emit(False, f"打开失败: {exc}")
            return False
        return self._activate(generation, ser, cfg)

    def open_async(self, port: str, baudrate: int, bytesize: int = 8,
                   stopbits: float = 1, parity: str = "N") -> bool:
        if self.is_open():
            return False
        generation = self._prepare_open()
        if generation is None:
            return False
        cfg = dict(port=port, baudrate=baudrate, bytesize=bytesize, stopbits=stopbits, parity=parity)

        def do_open() -> None:
            ser, error = None, ""
            try:
                ser = self._create_connection(cfg)
            except Exception as exc:
                error = str(exc)
                event(logging.ERROR, f"打开串口失败 {cfg}", key="serial.open", exc_info=True)
            with self._lifecycle_lock:
                cancelled = generation != self._generation
                if not cancelled:
                    self._pending_open = (generation, ser, cfg, error)
            if cancelled:
                self._close_handle(ser)
                return
            self._open_completed.emit(generation)

        self._opener = Thread(target=do_open, name="uart-serial-open", daemon=True)
        self._opener.start()
        return True

    @Slot(int)
    def _finish_open(self, generation: int) -> None:
        with self._lifecycle_lock:
            pending = self._pending_open
            if pending is None or generation != pending[0] or generation != self._generation:
                return
            self._pending_open = None
        _, ser, cfg, error = pending
        if error:
            self.state_changed.emit(False, f"打开失败: {error}")
        else:
            self._activate(generation, ser, cfg)

    def tx_idle(self) -> bool:
        with self._io_lock:
            return not self._tx_queue

    def send(self, data: bytes, *, echo: bool = False, force_hex: bool = False) -> int:
        """返回已入队字节数。实际写入完成后才在主线程上报计数和回显。"""
        with self._tx_condition:
            if not data or not self.is_open():
                return 0
            # 在写的数据保留在队首。空队列仍允许一条超过预算的大包。
            if self._tx_queue and (len(self._tx_queue) >= TX_QUEUE_MAX_ITEMS
                                   or self._tx_pending_bytes + len(data) > TX_QUEUE_MAX_BYTES):
                return 0
            self._tx_queue.append((bytes(data), echo, force_hex))
            self._tx_pending_bytes += len(data)
            self._tx_condition.notify()
            return len(data)

    @Slot()
    def _deliver_sent(self) -> None:
        with self._io_lock:
            completed, self._tx_completed = self._tx_completed, []
        for count, echoed, force_hex in completed:
            self.sent.emit(count)
            if echoed:
                self.echo_requested.emit(echoed, force_hex)

    def _io_failed(self, generation: int, key: str, message: str, exc: Exception) -> None:
        with self._tx_condition:
            if not self._running or generation != self._generation:
                return
            self._running = False
            self._tx_condition.notify()
        event(logging.ERROR, f"串口{message}", key=key, exc_info=True)
        self._state_report.emit(generation, False, f"{message}: {exc}")

    def _write_loop(self, ser, generation: int) -> None:
        while True:
            with self._tx_condition:
                self._tx_condition.wait_for(lambda: self._tx_queue or not self._running)
                if not self._running or generation != self._generation:
                    return
                data, echo, force_hex = self._tx_queue[0]
            try:
                # 驱动可能阻塞，不能占用 UI 查询状态、入队或关闭时所需的锁。
                written = 0
                while written < len(data) and self._running:
                    n = ser.write(data[written:])
                    if n <= 0:
                        raise serial.SerialTimeoutException("串口未写入数据")
                    written += n
            except Exception as exc:
                self._io_failed(generation, "serial.send", "发送失败", exc)
                return
            with self._tx_condition:
                if not self._running or generation != self._generation:
                    return
                self._tx_queue.popleft()
                self._tx_pending_bytes -= written
                notify = not self._tx_completed
                self._tx_completed.append((written, data if echo else b"", force_hex))
            if notify:
                self._tx_ready.emit()

    def _set_line(self, name: str, level: bool) -> None:
        with self._io_lock:
            if self.is_open():
                try:
                    setattr(self._serial, name, level)
                except Exception:
                    event(logging.WARNING, f"设置 {name} 失败", key=f"serial.{name}", exc_info=True)

    def set_dtr(self, level: bool) -> None:
        self._set_line("dtr", level)

    def set_rts(self, level: bool) -> None:
        self._set_line("rts", level)

    def run(self) -> None:
        ser = self._serial
        generation = self._generation
        writer = Thread(target=self._write_loop, args=(ser, generation), name="uart-serial-write", daemon=True)
        try:
            writer.start()
            previous_read = None
            while self._running:
                # 活动句柄由本线程在 finally 中关闭；等首字节时让发送线程继续使用串口。
                data = ser.read(ser.in_waiting or 1)
                if data:
                    ts_read = time.time()
                    step = self._seconds_per_byte
                    # 驱动可能连续交付已缓存的数据，整包按波特率回推会早于上次读取。
                    # 在分片前固定包内间隔，保证最后一个字节仍使用本次读取时刻。
                    if previous_read is not None and ts_read >= previous_read:
                        step = min(step, (ts_read - previous_read) / len(data))
                    previous_read = ts_read
                    self._enqueue_received(data, ts_read, step)
        except Exception as exc:
            self._io_failed(generation, "serial.read", "读取异常", exc)
        finally:
            with self._tx_condition:
                self._running = False
                self._tx_queue.clear()
                self._tx_pending_bytes = 0
                self._tx_condition.notify()
                self._serial = None
                self._seconds_per_byte = 0.0
            # 取消操作可能早于驱动真正进入 write。只在读线程重试，不让 UI 等待。
            cancel_write = getattr(ser, "cancel_write", None)
            while writer.is_alive():
                if cancel_write is not None:
                    try:
                        cancel_write()
                    except Exception:
                        event(logging.WARNING, "取消串口写入失败", key="serial.cancel_write", exc_info=True)
                writer.join(SERIAL_READ_TIMEOUT_MS / 1000)
            self._close_handle(ser)
