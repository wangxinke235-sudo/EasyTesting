# 1650L_1920 用例表单示例

| id | module | title | preconditions | steps | commands | expected | tags | timeout |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: |
| DFS_FORM_001 | DFS | 单核调频回读 | 设备上电，进入 shell | 1. 核 0 调到 2000 2. 回读当前频率 | dfs acg3 0 2000 => PrvPpuFreqSet OK; cur_freq => core 0 freq is 2000 | 调频成功且频率回读一致 | dfs,dvfs | 60 |
| AMU_FORM_001 | AMU | AMU 控制与读取 | 设备上电 | 1. 读 PPU AMU 2. 全开控制 3. 再读 | amu read ppu => PPU_TOP(; amu ctrl all 1 =>; amu read ppu => PPU_TOP( | AMU 控制后可正常读取 | amu | 60 |
| DPM_FORM_001 | DPM | DPM 参数回读 | 设备上电 | 读取 DPM 缩放参数 | dpm scale read => | 返回不报错 | dpm | 60 |
| DOC_FORM_001 | 功耗 | 人工确认项 | 需示波器 | 测量待机电流 | | 电流 < 阈值（人工） | manual | 300 |
