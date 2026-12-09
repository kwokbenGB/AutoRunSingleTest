import threading
from time import monotonic, sleep, time
from typing import Optional

import serial
import serial.tools.list_ports


_stop_event_local = threading.local()


def set_stop_event(event):
    _stop_event_local.event = event


def clear_stop_event():
    _stop_event_local.event = None


def _raise_if_stop_requested():
    event = getattr(_stop_event_local, "event", None)
    if event and event.is_set():
        raise serial.SerialException("串口操作已取消")


class SerialPort:
    """
    串口读写封装类
    """

    _active_ports = set()
    _active_ports_lock = threading.Lock()
    _port_locks = {}
    _port_locks_lock = threading.Lock()

    def __init__(
            self,
            port: str,
            baudrate: int = 115200,
            bytesize: int = 8,
            parity: str = serial.PARITY_NONE,
            stopbits: float = serial.STOPBITS_ONE,
            timeout: float = 10.0,
    ):
        """
        初始化串口参数（不立即打开）

        :param port:      串口号，如 'COM3'（Windows）或 '/dev/ttyUSB0'（Linux/Mac）
        :param baudrate:  波特率，默认 9600
        :param bytesize:  数据位，默认 8
        :param parity:    校验位，默认无校验 'N'
        :param stopbits:  停止位，默认 1
        :param timeout:   读取超时（秒），默认 10.0
        """
        self._port = port
        self._baudrate = baudrate
        self._bytesize = bytesize
        self._parity = parity
        self._stopbits = stopbits
        self._timeout = timeout

        self._serial: Optional[serial.Serial] = None
        self._listen_thread: Optional[threading.Thread] = None
        self._listening = False
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._port_lock = self._get_port_lock(port)
        self._port_lock_held = False

    @classmethod
    def _get_port_lock(cls, port):
        with cls._port_locks_lock:
            if port not in cls._port_locks:
                cls._port_locks[port] = threading.Lock()
            return cls._port_locks[port]

    def open(self) -> None:
        """打开串口"""
        if self.is_open:
            return
        _raise_if_stop_requested()
        while not self._port_lock.acquire(timeout=0.1):
            _raise_if_stop_requested()
        self._port_lock_held = True
        try:
            self._serial = serial.Serial(
                port=self._port,
                baudrate=self._baudrate,
                bytesize=self._bytesize,
                parity=self._parity,
                stopbits=self._stopbits,
                timeout=self._timeout,
            )
            with self._active_ports_lock:
                self._active_ports.add(self)
            _raise_if_stop_requested()
        except BaseException:
            if self._serial and self._serial.is_open:
                self._serial.close()
            self._serial = None
            with self._active_ports_lock:
                self._active_ports.discard(self)
            self._release_port_lock()
            raise

    def _ensure_open(self) -> None:
        _raise_if_stop_requested()
        if not self.is_open:
            raise serial.SerialException(f"串口 {self._port} 未打开，请先调用 open()")

    def close(self) -> None:
        """关闭串口并停止监听线程"""
        with self._close_lock:
            try:
                if self._serial and self._serial.is_open:
                    self._serial.close()
            finally:
                self._serial = None
                with self._active_ports_lock:
                    self._active_ports.discard(self)
                self._release_port_lock()

    def _release_port_lock(self):
        if self._port_lock_held:
            self._port_lock_held = False
            self._port_lock.release()

    @classmethod
    def close_all(cls):
        """关闭当前所有活动串口，用于停止测试。"""
        with cls._active_ports_lock:
            ports = list(cls._active_ports)
        for port in ports:
            port.close()

    @property
    def is_open(self) -> bool:
        return self._serial is not None and self._serial.is_open

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *_):
        self.close()

    def write_bytes(self, data: bytes) -> int:
        """
        写入原始字节数据

        :param data: bytes 类型数据
        :return:     实际写入字节数
        """
        self._ensure_open()
        with self._lock:
            n = self._serial.write(data)
        return n

    def write_str(self, text: str, encoding: str = "utf-8", newline: str = "\r\n") -> int:
        """
        写入字符串（自动追加换行符）

        :param text:     要发送的字符串
        :param encoding: 编码格式，默认 utf-8
        :param newline:  行尾符，默认 \\r\\n（AT 命令常用）
        :return:         实际写入字节数
        """
        return self.write_bytes((text + newline).encode(encoding))

    def flush(self) -> None:
        """清空串口缓存，通过重新请求串口锁"""
        if self.is_open:
            self._lock.acquire()
            self._cache = b''
            self._lock.release()

    def read_all(self, encoding: str = "utf-8") -> str:
        """
        读取缓冲区内所有可用字节
        :param encoding: 解码格式，默认 utf-8
        :return: str
        """
        self._ensure_open()
        with self._lock:
            n = self._serial.in_waiting
            return self._serial.read(n).decode(encoding, errors="replace") if n else ""

    def send_command_and_get_result(self, command: str, clear_cache: bool = True, encoding: str = "utf-8",
                                    timeout=10) -> str:
        """
        发送命令并等待响应
        :param timeout:
        :param command:  要发送的命令字符串
        :param clear_cache: 写入数据前清除串口缓存
        :param encoding: 编码格式
        :return:         响应字符串
        """
        if clear_cache:
            self.flush()
        start_marker = "cat: 111aaa: No such file or directory"
        end_marker = "cat: 222bbb: No such file or directory"
        self.write_str(
            f'cat 111aaa;{command};cat 222bbb',
            encoding=encoding,
        )
        read_result = ''
        saw_start = False
        deadline = time() + timeout
        while time() < deadline:
            _raise_if_stop_requested()
            read_result += self.read_all(encoding=encoding)
            start_idx = read_result.find(start_marker)
            end_idx = read_result.find(end_marker)
            if start_idx != -1:
                saw_start = True
            if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
                read_result = read_result[start_idx + len(start_marker):end_idx].strip()
                break
            sleep(0.5)
        else:
            if saw_start:
                read_result = read_result[read_result.find(start_marker) + len(start_marker):].strip()
            else:
                print(
                    f"Serial command markers were incomplete on {self._port} for {command!r}; no start marker found"
                )
        # logger.info(f'串口{self._port} 写入{command} \n 输出{read_result}')
        return read_result

    def send_command(self, command, encoding: str = "utf-8"):
        """仅往串口写入，不读取输出"""
        self.write_str(command, encoding=encoding)

    @staticmethod
    def list_ports() -> list[str]:
        """列出系统中所有可用串口"""
        ports = serial.tools.list_ports.comports()
        result = [p.device for p in ports]
        print("[SerialPort] 可用串口:", result or "（未找到）")
        return result


def send_command_get_result(com, command, clear_cache: bool = True):
    """
    往串口输入一行命令，并返回输出
    :param com: 串口号
    :param command: 命令
    :param clear_cache:执行前清空串口缓存，默认开
    :return: 返回命令输出内容
    """
    print(f"current com port is {com}")
    with SerialPort(com) as sp:
        response = sp.send_command_and_get_result(command, clear_cache)
        return response


def send_command(com, command):
    """
    往串口输入一行命令，不读取输出
    :param com: 串口号
    :param command: 命令
    """
    with SerialPort(com) as sp:
        sp.send_command(command)


def reboot_to_mboot(com, timeout=30, enter_interval=0.05):
    """重启设备并持续发送回车，检测到 ``#`` 后认为已进入 MBoot。"""
    deadline = monotonic() + timeout
    output = ""

    with SerialPort(com) as sp:
        sp.write_str("reboot")
        # logger.info(f"串口{com}已发送reboot，开始持续发送回车以进入MBoot")

        while monotonic() < deadline:
            _raise_if_stop_requested()
            sp.write_bytes(b"\r")
            output += sp.read_all()

            if "Authentication Fail!!" in output:
                # logger.info(f"串口{com}检测到MBoot标识#")
                return True

            sleep(enter_interval)

    # logger.warning(f"串口{com}在{timeout}s内未检测到MBoot标识")
    return False


def serial_available_check(com):
    """
    检测串口可用性
    :param com: 串口号
    :return: 可用状态
    """
    with SerialPort(com) as sp:
        sp.flush()
        sp.write_str('echo SerialIsAvailableNow')
        sleep(0.3)
        response = sp.read_all()
        if 'SerialIsAvailableNow' in response:
            # logger.info(f'{com} 串口可用')
            return True
        else:
            # logger.info(f'{com} 串口不可用')
            return False


def wait_for_package(com, package_name: list[str], timeout=180, poll_interval=5):
    """通过串口检测当前活动 package，等待目标 package 出现或超时"""
    command = "dumpsys window | grep mFocusedWindow="
    start_time = time()
    # logger.info(
    #     f"开始等待目标package出现: com={com}, target={package_name}, "
    #     f"timeout={timeout}s, poll_interval={poll_interval}s, start_ts={start_time:.3f}"
    # )
    with SerialPort(com) as sp:
        while True:
            elapsed = time() - start_time
            if elapsed >= timeout:
                # logger.info(
                #     f"等待package超时退出: com={com}, target={package_name}, "
                #     f"elapsed={elapsed:.1f}s, timeout={timeout}s"
                # )
                return False

            try:
                output = sp.send_command_and_get_result(command, clear_cache=True)
                # logger.info(f"wait for package serial output: {output}")
                for name in package_name:
                    if name in output:
                        # logger.info(
                        #     f"当前活动 package 为 {name}，退出等待: com={com}, "
                        #     f"elapsed={elapsed:.1f}s, timeout={timeout}s"
                        # )
                        return True
                # logger.info(f"当前 package 非如下 {package_name}，继续等待... ({int(elapsed)}s)")
            except Exception as e:
                print(e)
                # logger.error(
                #     f"读取串口异常: com={com}, target={package_name}, "
                #     f"elapsed={elapsed:.1f}s, timeout={timeout}s, error={e}"
                #  )

            event = getattr(_stop_event_local, "event", None)
            if event:
                if event.wait(poll_interval):
                    raise serial.SerialException("串口操作已取消")
            else:
                sleep(poll_interval)


if __name__ == '__main__':
    result = send_command_get_result("/dev/ttyUSB3", "getprop | grep fingerprint")
    print(result)
