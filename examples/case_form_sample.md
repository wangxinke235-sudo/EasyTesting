# 用例表单示例

| id | module | title | preconditions | steps | commands | expected | tags | timeout |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: |
| FIX_FORM_001 | CLK | 时钟分频回读 | 设备上电，进入 shell | 1. 通道 0 设为 2000 2. 回读当前频率 | clk div 0 2000 => OK; clk info => ch 0 freq is 2000 | 分频成功且频率回读一致 | clk | 60 |
| STAT_FORM_001 | STAT | 状态命令执行 | 设备上电 | 1. 读取状态 2. 开启控制 3. 再读 | stat show => OK; stat ctrl all 1 =>; stat show => OK | 控制后可正常读取 | stat | 60 |
| PARAM_FORM_001 | PARAM | 参数回读 | 设备上电 | 读取模块参数 | param read => | 返回不报错 | param | 60 |
| DOC_FORM_001 | 功耗 | 人工确认项 | 需示波器 | 测量待机电流 | | 电流 < 阈值（人工） | manual | 300 |
