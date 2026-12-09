# Linux 环境配置说明

## 一、系统环境要求

需要准备：

- Python 3.9 或更高版本；
- `adb` 命令，并且 TV 可以在 `adb devices` 中看到；
- CTS 套件目录，目录中包含 `cts-tradefed`；
- GTS 套件目录，目录中包含 `gts-tradefed`；
- Linux 串口设备，例如 `/dev/ttyUSB0` 或 `/dev/ttyACM0`；
- 插在 TV 上的 U 盘，U 盘中包含待刷入的 `.img` 文件。

Ubuntu/Debian 系统可以执行：

```bash
sudo apt-get update
sudo apt-get install -y adb python3 python3-venv
```

## 二、安装 Python 依赖

进入项目目录：

```bash
cd /path/to/AutoRunSingle
```

创建虚拟环境：

```bash
python3 -m venv .venv
source .venv/bin/activate
```

升级 pip 并安装 `requirements-linux.txt`：

```bash
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements-linux.txt
```

也可以直接使用绝对路径：

```bash
python3 -m pip install -r /path/to/AutoRunSingle/requirements-linux.txt
```

验证依赖是否安装成功：

```bash
python3 -c "import pexpect, serial; print('依赖安装成功')"
```

## 三、配置串口权限

查看当前 Linux 用户名：

```bash
whoami
```

将当前用户加入 `dialout` 组：

```bash
sudo usermod -aG dialout "$USER"
```

执行后需要退出当前用户并重新登录，或者重启 Linux。之后检查串口：

```bash
python3 -m serial.tools.list_ports
```

也可以直接查看设备文件：

```bash
ls -l /dev/ttyUSB* /dev/ttyACM*
```

## 四、检查 ADB

连接 TV 后执行：

```bash
adb devices
```

设备应显示为：

```text
设备序列号    device
```

如果显示 `unauthorized`，需要在 TV 上确认 USB 调试授权。

## 五、准备配置文件

复制模板：

```bash
cp config.example.json config.json
```

修改 `config.json` 中的以下内容：

```text
serial.port             TV 串口路径
images.directory        Linux 主机上的 img 文件夹
cts.directory           CTS 套件目录
cts.results_dir         CTS results 目录
gts.directory           GTS 套件目录
gts.ape_api_key         GTS JSON 密钥路径
gts.results_dir         GTS results 目录
run.max_retries         retry 最大次数
```

如果 Linux 文件夹中的文件不带 `.img` 后缀，可以将：

```json
"pattern": "*",
"command_suffix": ".img"
```

脚本会在发送 `fatload` 时自动补充 `.img`。

## 六、运行前检查

先执行 dry-run，只检查 img 文件，不连接设备：

```bash
python3 xts_single_test.py --config config.json --dry-run
```

单独测试一个 img：

```bash
python3 xts_single_test.py --config config.json --image sample.img --verbose
```

确认无误后运行全部 img：

```bash
python3 xts_single_test.py --config config.json
```

注意：Linux 主机上的 img 文件夹只用于获取文件名。MBOOT 的：

```text
fatload usb 0 ... <image_name>.img
```

读取的是插在 TV 上的 U 盘，因此 U 盘中必须存在同名文件。
