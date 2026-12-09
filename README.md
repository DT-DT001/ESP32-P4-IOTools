# ESP32-P4 外设工作台

通过 USB 转串口控制 ESP32-P4 的引脚与外设。固件基于 ESP-IDF 6.1，上位机使用 PySide6，调试协议是每行一个 JSON 对象。当前板型配置针对通过 CH343 连接的 ESP32-P4 v3.2、16 MB Flash。

## Windows 上位机

在项目根目录安装依赖并启动源码版：

```powershell
python -m pip install -r desktop/requirements.txt
python -m desktop.app
```

在 Windows 上生成可直接双击的单文件版：

```powershell
python -m pip install -r desktop/requirements.txt pyinstaller
./tools/build-desktop.ps1
```

双击生成在项目根目录的 `ESP32-P4-Workbench.exe`。首次启动会展开内置的运行库。 [运行库来源](desktop/THIRD_PARTY.md)

在上位机选择开发板串口并连接。控制链路固定为 **115200 / 8N1**。连接后，“资源总览”显示设备报告的 GPIO、已占用功能和保留引脚。总线及 UART 换线和切换主从前先释放当前控制器。关闭上位机或拔掉控制链路后，开发板保留已设置的输出。结束输出可先点“释放全部”。

### 多路 IO

- **数字 IO**显示全部 55 个引脚的点选图。可勾选多路并配置输入、推挽或开漏输出，读取一次或连续轮询。每行可以设置不同输出电平，“应用电平改动”只提交选中的改动项。
- **模拟采样**默认显示 14 路 ADC，也可展开全部 GPIO 查看占用或保护状态。勾选通道、逐路设置衰减后，可扫描一轮或自动重复扫描。单路 DMA 波形在“单路与波形”页。
- **PWM 输出**集中列出 8 路 LEDC 和 12 路 MCPWM，可设不同引脚、频率及占空比，批量应用、测量和释放。运行中的通道可直接更新占空比，需要修改引脚或频率时先释放该通道。

数字 IO 和 PWM 的“仅看勾选”可把分散的行放在一起。应用筛选后，批量操作只处理当前可见并勾选的行。双击一行可打开单路详情。

## 构建和烧录固件

安装 ESP-IDF 6.1 并设置 `IDF_PATH`，也可用脚本的 `-IdfPath` 指定安装目录。`COM23` 是示例，烧录时替换为开发板实际使用的串口。

```powershell
./tools/build-firmware.ps1 -Merge
./tools/build-firmware.ps1 -Port COM23
```

使用 `-Bare` 可构建裸板配置，开放墨水屏占用的 GPIO2–7、GPIO34/36 和 USB Serial/JTAG 使用的 GPIO24/25。UART0 的 GPIO37/38、连接自动下载电路的 GPIO35 及 ESP-IDF 启动时标记为系统专用的引脚始终保留。裸板配置适用于这些引脚未接载板外设的情况，实际可用引脚由载板布线决定。

`-Merge` 生成 `firmware/build/merged-binary.bin`，加上 `-Bare` 则生成 `firmware/build/bare/merged-binary.bin`。合并镜像从 Flash 偏移 `0x0` 烧录。

## 可用操作

| 外设 | 操作 |
| --- | --- |
| GPIO | 数字输入、内部上拉或下拉、推挽或开漏、驱动强度、批量读写和带去毛刺的硬件边沿计数 |
| ADC | ADC1/ADC2 的 14 个 GPIO。12 位单次、平均、最小值、最大值和标准差。有限长度 DMA 波形采集，校准可用时返回毫伏值 |
| LEDC / MCPWM | 8 路 LEDC、12 路 MCPWM。支持精确计数值和 0%/100% 输出。LEDC 上限 40 MHz（1 位、动态输出的占空比为 50%）。低频测量占空比和频率，高频用计数器测频 |
| I²C | 2 路高性能主/从控制器以及 1 路低功耗主机。支持 7/10 位地址、扫描、读写、重复起始、原始总线操作、队列和线路状态。高性能主机最高 400 kHz，低功耗主机在本工具中最高 100 kHz |
| I²S | 3 路 I²S 控制器，支持标准 I²S、TDM 和 PDM。可设置主从、方向、时钟和槽位，按帧读写样本 |
| SPI | SPI2 和 SPI3 主/从。模式 0–3、位序、位长、多个片选设备、三线、Dual/Quad，SPI2 主机另支持 Octal。支持独立命令/地址/空时钟、可配置收发 DMA 长度和从机队列 |
| UART | UART1–4 和 LP UART5。波特率、数据位、奇偶与停止位、CTS/RTS、XON/XOFF、独立信号反相、RX 缓冲状态和回环。UART0 供上位机使用 |

I²C 实际接线时共地，SDA 和 SCL 通过适合速率和总线电容的外部电阻上拉。外设引脚按板卡电平规格接线。波特率、GPIO 能力、PWM 频率和分辨率等组合须满足实际硬件约束，芯片驱动无法接受时上位机会显示错误。

### I²S 接线与样本

- 标准 I²S 和 TDM 使用 `BCLK`、`WS` 和数据线。从机的 `BCLK`、`WS` 由外部主机驱动。将本机 `DOUT` 接对端输入，或把对端输出接本机 `DIN`，并共地。仅在对端需要参考时钟时连接 `MCLK`。
- PDM 使用 `CLK` 和一根数据线。Raw PDM 传输打包后的位流，PCM 模式使用 I²S0 的硬件转换器。可用模式取决于控制器和收发方向。
- 数据面板按帧收发十六进制样本。每次字节数须是当前 `frame_bytes` 的整数倍。串口适用于联调时按块读写和短时采样，持续音频吞吐量受 115200 波特率控制链路限制。
- 用标准 I²S 的主机、全双工和内部回环可检查本机收发。示例选择 GPIO10 为 BCLK、GPIO12 为 WS、GPIO13 同时为 DIN 和 DOUT。运行前确认这些引脚空闲且外部电路没有同时驱动它们。

[ESP-IDF 的 ESP32-P4 I²S 参考](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/i2s.html)

## 串口协议

发送一行 UTF-8 JSON，以换行结束，字段 `id` 是正整数。例如：

```json
{"id":1,"cmd":"ping"}
{"id":2,"cmd":"gpio.config","pin":16,"mode":"out","level":0}
{"id":3,"cmd":"gpio.write","pin":16,"level":1}
{"id":4,"cmd":"gpio.read","pin":16}
{"id":5,"cmd":"release","owner":"gpio:16"}
```

回复保留请求 `id`，用 `ok` 表示成功或失败。失败附带 `code` 和 `error`。字节数据以连续十六进制表示。PWM 按万分比或定时器计数值输入。通过 `caps` 查询设备选项，`info` 查询运行状态和串口计数，`state` 查询 GPIO 当前归属和活动配置，`preflight` 检查候选引脚，`reset` 释放当前配置。请求正文上限为 16,383 字节，超过 1.5 秒未收齐的半帧会丢弃。

## 复测

```powershell
python tools/smoke.py --port COM23 --rounds 10 --report artifacts/hardware-smoke.json
python -m tools.ui_smoke --port COM23 --offscreen --rounds 10 --extended --multi-io
python -m tools.optimization_smoke --port COM23
python -m tools.i2s_smoke --port COM23 --rounds 10
```

固件冒烟脚本需要 `pyserial`，运行时串口由测试脚本独占。报告按用例列出通过数、线上的命令帧数和实际验证边界。

在测试夹具上将 GPIO10 与 GPIO12 相连作为 SDA，将 GPIO11 与 GPIO13 相连作为 SCL，两条线各自上拉到板卡规定的 I/O 电压。以下命令验证两路 I²C 分别作为主从机时的应答、双向数据、7/10 位寻址和重复 START：

```powershell
python -m tools.i2c_fixture --port COM23 --sda 10 12 --scl 11 13 --report artifacts/i2c-fixture.json
```

[优化项目与验证边界](OPTIMIZATIONS.md)
