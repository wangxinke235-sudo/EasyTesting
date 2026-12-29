# 通用知识库

跨项目复用的调试规范、通用寄存器/地址约定、标准排查流程放在这里。

## 与项目知识库的关系

- 通用层：仓库内置 `knowledge_common/`，随框架维护。
- 项目层：`workspace/projects/<project>/knowledge/`，未纳入 git。
- 合并规则：按名称覆盖（地址、寄存器、文档）；项目层优先，通用层补充。
- Web 工作台“知识库”页可切换 **通用知识库 / 项目知识库** 查看与编辑。

## 文档索引

- [RBOS（QuickBoot Firmware）](rbos/README.md)：定位、代码结构、最短使用链路、Hi1650 家族支持总览（Hi1650Lite 未适配）。
- [RBOS 构建、镜像与合并](rbos/build-and-artifacts.md)：构建脚本/make 目标、非安全与安全构建、产物与加载地址、merge 脚本及注意事项。
- [RBOS 启动流程与 Shell 使用](rbos/boot-and-shell.md)：boot 镜像链、v1/v2 shell 命令与符号调用、平台内存布局、`fpga_autotest` 集成与 helper。
- [RBOS 平台适配与 Hi1650Lite 现状](rbos/platform-porting.md)：新增平台文件清单、配置项、Hi1650 家族矩阵、Hi1650Lite 适配差距与 checklist。
- [问题定位总结](issue-localization/README.md)：通用定位原则与案例索引。
- [硬件板卡回归定位清单](issue-localization/hardware-regression-checklist.md)：总线健康、寄存器语义、固件命令、用例断言四层排查流程。
- [B500 PPU 温度通道与 CFGBUS 定位案例](issue-localization/b500-ppu-cfgbus.md)：温度 EMU 通道偏移、共享使能寄存器、CFGBUS 挂死恢复与用例方案。
