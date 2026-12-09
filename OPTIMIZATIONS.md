# ESP32-P4 外设工作台 1.1 优化清单

本版本保留原来的 JSONL 命令，将新增功能放在设备能力响应里，便于上位机根据硬件和固件版本调整控件。

## 设备通信与资源管理

1. 请求正文上限提升到 16,383 字节，可承载更大的 SPI HEX 数据帧。
2. 接收中断后自动清掉未结束的半帧，串口重新打开时可以直接继续识别设备。
3. 请求验证覆盖嵌套 JSON 的重复字段和非有限数字，类型错误的布尔开关会返回明确错误。
4. 增加只查询不占用硬件的 `preflight`。可检查保留引脚、重复引脚和现有占用。
5. `state` 返回活动外设的角色、引脚及主要配置，用于重连时恢复界面。
6. 返回启动标识、构建标识、重启原因、板型以及堆内存水位，可区分断线和开发板重启。
7. 设备诊断返回串口已收、成功、拒绝及错误帧数和双向字节数。

## GPIO、采样和波形

8. GPIO 开漏输出支持拉低和释放。
9. 输出支持选择四档驱动强度。
10. 增加批量 GPIO 读取，保留用户指定顺序。
11. 增加批量 GPIO 写入，先检查整批配置以免非法条目造成部分写入。
12. 用片上 PCNT 计上升沿、下降沿或双边沿，可设去毛刺时长并读后清零。
13. GPIO 回报区分输出锁存值和引脚实际电平，便于诊断开漏线路。
14. ADC 单次平均增加最小值、最大值和标准差。
15. 复用 ADC 校准句柄，减少反复读取时的校准初始化。
16. 增加有限长度的 ADC DMA 波形采集和回到单次采样的资源清理。
17. LEDC 最高配置频率从 5 MHz 提高到 40 MHz，频率与位宽组合由硬件分频范围约束。
18. LEDC 和 MCPWM 增加按定时器计数值设置占空比的入口。
19. PWM 返回由实际分频和计数周期得到的频率和量化占空比。
20. 高频 PWM 支持 PCNT 测频，补充低频可测频率与占空比的捕获模式。

## UART、I²C 和 SPI

21. UART 可分别反相 TX、RX、RTS、CTS。
22. UART 增加 XON/XOFF 软件流控和阈值。
23. UART RX 缓冲可配置，最大 16 KiB。
24. UART 可读实际波特率、已缓存字节数、发送空闲和流控状态。
25. UART1–4 和 LP UART5 可配置至 5 Mbaud，最低值随各自时钟和分频能力校验。
26. 增加第三路低功耗 I²C 主机，使用 GPIO0–15。
27. I²C 状态返回 SDA/SCL 电平和主机探测、事务与错误次数。
28. I²C 增加指定范围内的 10 位地址扫描。
29. 10 位地址读取的命令序列明确构造两字节写地址、重复 START 和读头。
30. I²C 从机可一次取多条收帧，并保留队列水位及丢失记录。
31. SPI 主机增加双线、四线及 SPI2 八线配置，并可选择命令和地址阶段的线宽。
32. SPI 主机支持同一个控制器下的多个片选设备，分别设置模式、频率和位序。
33. SPI 主机可选时钟源，配置回复显示实际分频后的频率。
34. SPI DMA 单事务从 512 字节扩展到 6,144 字节，可按接线场景设置分配大小。
35. SPI 从机的事务队列深度可配置。
36. SPI 可以只执行命令、地址和空周期，也可报告部分字节和事务时钟数。

## Windows 上位机

37. 打包为一个可直接双击的 EXE，包含 Qt 和串口运行库。
38. 记住上次选用的串口，连接后读取设备身份和活动资源配置。
39. 增加命令历史和往返耗时，可以复制或导出 JSONL。
40. GPIO 批量控制、片上计数和分档配置可在上位机完成。
41. ADC 新增 DMA 波形图和原始样本 CSV 导出。
42. 串口监视采用低优先级轮询，用户主动操作的请求优先处理。
43. 引脚释放时清除开漏状态，确保从 GPIO 或 I²C 切换为高速推挽 PWM 时能正常输出。

## 验收与复测

实板回归、专项测试、上位机联调和独立 EXE 启动的复测方法见 [README](README.md#复测)。测试输出保存到本地 `artifacts/`。

## 硬件覆盖与验证边界

- 本版保留两个 HP I²C 主/从端口，覆盖驱动文档给出的 400 kHz 主机上限，并增加受限的 LP I²C 主机。开发板当前 USB 转串口连接可以测扫描、无应答、主从配置及缓冲路径。ACK、实物收发和重复 START 的完整电气验收使用 [I²C 夹具脚本](tools/i2c_fixture.py)。 [ESP-IDF I²C](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/i2c.html)
- LEDC 的 40 MHz 与 1 位分辨率成对出现。MCPWM 提供 12 路常规 PWM，死区、同步和制动属于仍未开放的硬件能力。 [ESP-IDF LEDC](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/ledc.html) · [ESP-IDF MCPWM](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/mcpwm.html)
- SPI 已支持单线控制器双向片内回环。多线模式完成主机配置和发起事务检查，外部设备读回与高速信号完整性仍需夹具。6,144 字节是本版命令和缓冲上限。 [ESP-IDF SPI](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/spi_master.html)
- ADC 使用窗口采集，采集速率上限为 83,333 次/秒，每个窗口最多 512 个样本。校准由芯片参数换算，测量精度仍需外部电压基准。在每次请求中通过 115,200 波特率控制串口回传，持续回传吞吐量受链路限制。 [ESP-IDF ADC](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/adc/adc_continuous.html)
- UART0 的 GPIO37/38 用于上位机的 115,200 波特率控制链路，另有 UART1–4 与 LP UART5 可作外设使用。RS-485、IrDA 和独立的高速流式回传仍可进一步扩展。 [ESP-IDF UART](https://docs.espressif.com/projects/esp-idf/en/v6.1/esp32p4/api-reference/peripherals/uart.html)
