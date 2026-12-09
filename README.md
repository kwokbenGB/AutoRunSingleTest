# Linux XTS Single Test 自动化

`xts_single_test.py` 用于在 Linux 主机上自动执行以下流程：

1. 扫描配置目录中的 `.img` 文件。
2. 通过 ADB 获取设备 fingerprint，识别 `Ref2`、`Ref3` 或 `Ref5`。
3. 通过串口发送 `reboot`，持续发送回车，直到进入显示 `#` 的 MBOOT 模式。
4. 根据设备版本执行对应的刷机命令。
5. 等待 Android 启动并确认 ADB 可用。
6. 执行 CTS Single Test。
7. 执行 GTS Single Test。
8. 等待最新结果 ZIP 和 `test_result_failures_suite.html` 生成。
9. 读取 HTML 中的 `Tests Failed`，并发送 `l r` 获取 session id。
10. 如果失败，最多执行 5 次 retry，每次使用 retry 后返回的新 session id。
11. 如果最终仍然失败，只把对应的 image 名称写入失败记录文件，然后继续下一个 image。

## 日志

脚本使用项目中的 `log_util.py` 写日志。正常情况下，日志会保存到项目的
`logs/` 目录，并且同时显示在当前终端。日志包含串口命令及回显尾部、ADB
命令结果、Tradefed 提示符和命令输出、结果文件等待状态、`l r` session id、
retry 次数和异常堆栈。

如果当前目录缺少 `log_util.py` 依赖的 `utils` 包，脚本会自动退回到：

```text
logs/xts_single_test.log
```

不会因为日志模块不可用而丢失诊断信息。

注意：Linux 文件夹只用于提供 image 名称。`fatload usb <port> ...` 实际读取的是插在 TV 上的 U 盘，`<port>` 使用成功识别 U 盘的 `usb start` 端口号，所以 U 盘中必须存在相同名称的 `.img` 文件。

## Linux 安装环境

### 1. 安装系统工具

Ubuntu/Debian 示例：

```bash
sudo apt-get update
sudo apt-get install -y adb python3 python3-venv
```

### 2. 创建 Python 虚拟环境

进入脚本所在目录：

```bash
cd /path/to/AutoRunSingle
python3 -m venv .venv
source .venv/bin/activate
```

如果系统提示没有 `venv`，安装：

```bash
sudo apt-get install -y python3-venv
```

### 3. 安装 requirements-linux.txt

执行：

```bash
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements-linux.txt
```

这个文件会安装：

- `pexpect`：控制 CTS/GTS 的交互式 Tradefed 终端；
- `pyserial`：通过 Linux 串口控制 TV 和 MBOOT。

### 4. 配置串口权限

Linux 串口通常是 `/dev/ttyUSB0` 或 `/dev/ttyACM0`。将当前用户加入 `dialout` 组：

```bash
sudo usermod -aG dialout "$USER"
```

执行后退出当前 Linux 用户并重新登录，然后检查串口：

```bash
python3 -m serial.tools.list_ports
```

### 5. 检查 ADB

```bash
adb devices
```

必须能看到 TV 设备处于 `device` 状态。

## 配置文件

复制配置模板：

```bash
cp config.example.json config.json
```

然后修改 `config.json` 中的路径，至少包括：

- `serial.port`：TV 串口，例如 `/dev/ttyUSB0`；
- `images.directory`：Linux 主机上的 img 文件夹；
- `cts.directory`：CTS 套件目录；
- `gts.directory`：GTS 套件目录；
- `gts.ape_api_key`：GTS JSON 密钥文件路径；
- `gts.results_dir`：GTS results 路径；
- `cts.results_dir`：CTS results 路径；
- `run.max_retries`：最大 retry 次数，默认是 5。

刷机时脚本会按 `flash.usb_start_ports` 的顺序轮询 `usb start`，默认是：

```json
"usb_start_ports": [1, 2, 3]
```

默认只有回显出现 `1 Storage Device(s) found` 时，才认为 U 盘识别成功并继续执行 `fatload`。三个端口都没有出现该回显时，当前 image 会停止处理，不会继续刷写。如设备的实际回显格式不同，可修改 `flash.usb_detection_regex`。

运行前可以先执行 dry-run：

```bash
python3 xts_single_test.py --config config.json --dry-run
```

## 启动自动化

处理全部 img：

```bash
python3 xts_single_test.py --config config.json
```

只处理一个 img：

```bash
python3 xts_single_test.py --config config.json --image sample.img --verbose
```

返回值说明：

- `0`：所有 image 的最终 GTS 测试通过；
- `1`：至少一个 image 在 5 次 retry 后仍然失败；
- `2`：串口、ADB、刷机、Tradefed 启动或配置出现致命错误。

最终失败的 image 名称会记录到 `run.failed_images_file` 配置的文件中，默认是 `failed_images.txt`。
